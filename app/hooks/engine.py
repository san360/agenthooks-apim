"""Policy decision engines.

* LocalEngine  - evaluates the ACS manifest + Rego modules in-process with regopy
                 (the same artifacts that are published to Foundry Agent Controls).
* HostedEngine - calls the Agent Controls Unified Moderate API on a Content Safety
                 account where the policy was published through ARM.
* HybridEngine - runs both; the most restrictive decision wins (deny > transform > allow).
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import asdict, dataclass, field

import httpx

from app.config import settings
from app.hooks.annotators import annotate
from app.hooks.points import TARGETS, resolve_path

DECISIONS = {"allow", "deny", "transform"}


class EngineError(Exception):
    pass


@dataclass
class Evaluation:
    decision: str
    reason: str | None = None
    message: str | None = None
    warnings: list[str] = field(default_factory=list)
    approval: dict | None = None
    transform: dict | None = None
    target_after: object = None
    engine: str = "local"
    latency_ms: float = 0.0
    annotations: dict = field(default_factory=dict)
    policy_id: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def set_target_path(target, path: str, value):
    """Apply a `$target[.a.b]` transform to a copy of the target."""
    if path == "$target":
        return value
    if not path.startswith("$target."):
        raise EngineError(f"invalid transform path {path!r}")
    out = copy.deepcopy(target)
    parts = path[len("$target."):].split(".")
    cur = out
    for p in parts[:-1]:
        if not isinstance(cur, dict) or p not in cur:
            raise EngineError(f"transform path {path!r} does not exist in target")
        cur = cur[p]
    if not isinstance(cur, dict):
        raise EngineError(f"transform path {path!r} does not exist in target")
    cur[parts[-1]] = value
    return out


def validate_verdict(v) -> dict:
    if not isinstance(v, dict) or v.get("decision") not in DECISIONS:
        raise EngineError(f"policy returned an invalid verdict: {v!r}")
    if v["decision"] == "transform":
        t = v.get("transform")
        if not isinstance(t, dict) or not isinstance(t.get("path"), str) or "value" not in t:
            raise EngineError("transform verdict requires transform.path and transform.value")
    return v


def validate_manifest(manifest: dict, modules: dict[str, str]) -> list[str]:
    """Static checks + Rego compilation. Returns a list of problems (empty = valid)."""
    problems: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest must be a JSON object"]
    if not str(manifest.get("agent_control_specification_version", "")).startswith("0.4"):
        problems.append("agent_control_specification_version must be 0.4.x")
    policies = manifest.get("policies") or {}
    if not policies:
        problems.append("at least one policy is required")
    for pid, p in policies.items():
        if p.get("type") != "rego" or not str(p.get("query", "")).startswith("data."):
            problems.append(f"policy {pid}: type must be rego and query must start with data.")
    annotators = manifest.get("annotators") or {}
    for point, cfg in (manifest.get("intervention_points") or {}).items():
        if point not in TARGETS:
            problems.append(f"unknown intervention point {point!r}")
            continue
        path, kind = TARGETS[point]
        if cfg.get("policy_target") != path:
            problems.append(f"{point}: policy_target must be {path}")
        if cfg.get("policy_target_kind") != kind:
            problems.append(f"{point}: policy_target_kind must be {kind}")
        pid = (cfg.get("policy") or {}).get("id")
        if pid not in policies:
            problems.append(f"{point}: policy.id {pid!r} is not defined in policies")
        for name in (cfg.get("annotations") or {}):
            if name not in annotators:
                problems.append(f"{point}: annotation {name!r} has no annotator")
    if not modules:
        problems.append("at least one Rego module is required")
    try:
        from regopy import Interpreter

        it = Interpreter()
        for name, src in modules.items():
            it.add_module(name, src)
        it.set_input({})
        for pid, p in policies.items():
            it.query(p.get("query", "data"))
    except Exception as exc:  # regopy raises RegoError on compile errors
        problems.append(f"rego compile error: {exc}")
    return problems


def build_rego_input(manifest: dict, ctx: dict, annotations: dict) -> dict:
    point = ctx["interception_point"]
    cfg = manifest["intervention_points"][point]
    tool = None
    tool_from = cfg.get("tool_name_from")
    if tool_from:
        tname = resolve_path(ctx, tool_from)
        tool = {"name": tname, **((manifest.get("tools") or {}).get(tname) or {"type": "unknown"})}
    return {
        "intervention_point": point,
        "policy_target": {
            "path": cfg["policy_target"],
            "kind": cfg["policy_target_kind"],
            "value": resolve_path(ctx, cfg["policy_target"]),
        },
        "snapshot": {k: v for k, v in ctx.items() if k != "target"},
        "tool": tool,
        "annotations": annotations,
    }


class LocalEngine:
    name = "local"

    async def evaluate(self, manifest: dict, modules: dict[str, str], ctx: dict) -> Evaluation:
        from regopy import Interpreter

        t0 = time.perf_counter()
        point = ctx["interception_point"]
        cfg = (manifest.get("intervention_points") or {}).get(point)
        if not cfg:
            return Evaluation("allow", warnings=["no_policy_bound"], target_after=ctx["target"], engine=self.name)
        pid = (cfg.get("policy") or {}).get("id")
        policy = (manifest.get("policies") or {}).get(pid)
        if not policy:
            raise EngineError(f"point {point} references unknown policy {pid!r}")
        annotations = await annotate(manifest, cfg, ctx)
        rinput = build_rego_input(manifest, ctx, annotations)
        try:
            it = Interpreter()
            for name, src in modules.items():
                it.add_module(name, src)
            it.set_input(json.loads(json.dumps(rinput)))
            out = it.query(policy["query"])
            exprs = json.loads(str(out)).get("expressions") or []
        except Exception as exc:
            raise EngineError(f"rego evaluation failed: {exc}") from exc
        if not exprs:
            raise EngineError("policy query produced no verdict (is there a default?)")
        v = validate_verdict(exprs[0])
        target_after = ctx["target"]
        if v["decision"] == "transform":
            target_after = set_target_path(ctx["target"], v["transform"]["path"], v["transform"]["value"])
        return Evaluation(
            decision=v["decision"],
            reason=v.get("reason"),
            message=v.get("message"),
            warnings=list(v.get("warnings") or []),
            approval=v.get("approval"),
            transform=v.get("transform"),
            target_after=target_after,
            engine=self.name,
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            annotations=_summarize(annotations),
            policy_id=pid,
        )


def _summarize(annotations: dict) -> dict:
    """Keep only signal metadata (no entity text) for records."""
    out = {}
    for name, sig in annotations.items():
        if isinstance(sig, dict) and "schema" in sig:
            out[name] = {k: sig.get(k) for k in ("label", "score", "completed")}
        elif isinstance(sig, dict):
            out[name] = {
                cat: {"detected": s.get("detected"), "severity": s.get("numericSeverity"), "source": s.get("source")}
                for cat, s in sig.items()
                if isinstance(s, dict)
            }
    return out


def to_unified_request(ctx: dict, policy_id: str) -> dict:
    """Map a host context to a Unified Moderate request (mirrors the foundry-samples client)."""
    source = ctx["interception_point"]
    target = ctx["target"]
    if source in ("input", "output"):
        content = target["content"]
    elif source == "pre_model_call":
        content = json.dumps({"messages": ctx.get("messages"), **({"tools": ctx["tools"]} if ctx.get("tools") else {})})
    else:
        content = json.dumps(target)
    req: dict = {
        "policyId": policy_id,
        "source": source,
        "content": content,
        "context": {
            "agentId": ctx["agent"]["id"],
            "sessionId": ctx["session"]["id"],
            "sequence": ctx["sequence"],
            # Only agentId/sessionId/sequence are first-class; anything else rides in extensions.
            "extensions": json.dumps({**(ctx.get("extensions") or {}), "tenant_id": ctx["agent"].get("tenant"),
                                      "correlation_id": ctx.get("correlation_id")}),
        },
    }
    if source in ("pre_model_call", "post_model_call"):
        req["modelId"] = (ctx.get("model") or {}).get("id")
    if source in ("pre_tool_call", "post_tool_call"):
        req["toolName"] = ctx["tool_call"]["name"]
        req["toolCallId"] = ctx["tool_call"]["id"]
    if source == "post_tool_call":
        req["toolArguments"] = json.dumps(ctx["tool_call"]["args"])
        req["toolResultIsError"] = bool(ctx["tool_result"].get("is_error"))
        if ctx["tool_result"].get("duration_ms") is not None:
            req["toolDurationMs"] = int(ctx["tool_result"]["duration_ms"])
    return req


class HostedEngine:
    name = "hosted"

    def __init__(self, endpoint: str | None = None):
        self.endpoint = (endpoint or settings.agent_controls_endpoint).rstrip("/")

    async def evaluate(self, policy_id: str, ctx: dict) -> Evaluation:
        from app.azure_auth import cognitive_token

        if not self.endpoint:
            raise EngineError("hosted engine selected but AGENT_CONTROLS_ENDPOINT is not configured")
        if not policy_id:
            raise EngineError("policy version has not been published to Agent Controls")
        t0 = time.perf_counter()
        req = to_unified_request(ctx, policy_id)
        url = f"{self.endpoint}/contentsafety/content:unifiedModerate?api-version={settings.agent_controls_api_version}"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.post(url, json=req, headers={"Authorization": f"Bearer {await cognitive_token()}"})
        except httpx.HTTPError as exc:
            raise EngineError(f"unifiedModerate call failed: {exc}") from exc
        if r.status_code != 200:
            raise EngineError(f"unifiedModerate HTTP {r.status_code}: {r.text[:300]}")
        body = r.json()
        acs = body.get("acsVerdict") or {}
        decision = acs.get("decision")
        if body.get("verdict") not in ("allowed", "blocked") or decision not in DECISIONS:
            raise EngineError("invalid hosted verdict")
        if (body["verdict"] == "blocked") != (decision == "deny"):
            raise EngineError("hosted verdict and ACS decision disagree")
        target_after = ctx["target"]
        if decision == "transform":
            if req["source"] in ("input", "output"):
                target_after = {**ctx["target"], "content": body["content"]}
            elif req["source"] in ("pre_tool_call", "post_tool_call"):
                target_after = json.loads(body["content"])
            else:
                raise EngineError("model and lifecycle transforms are not supported")
        return Evaluation(
            decision=decision,
            reason=acs.get("reason") or body.get("reason"),
            message=acs.get("message"),
            warnings=list(acs.get("warnings") or []),
            approval=acs.get("approval"),
            transform=acs.get("transform"),
            target_after=target_after,
            engine=self.name,
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            policy_id=policy_id,
        )


RANK = {"allow": 0, "transform": 1, "deny": 2}


def most_restrictive(a: Evaluation, b: Evaluation) -> Evaluation:
    win = a if RANK[a.decision] >= RANK[b.decision] else b
    win.engine = "hybrid"
    win.warnings = sorted(set(a.warnings + b.warnings))
    win.annotations = a.annotations or b.annotations
    win.latency_ms = round(a.latency_ms + b.latency_ms, 2)
    return win
