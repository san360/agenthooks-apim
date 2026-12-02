"""The four interception points that hosted Agent Controls evaluates, and where the
APIM gateway enforces each one. Also a structural validator for ACS policy documents."""

from __future__ import annotations

import re

POINTS: list[str] = ["input", "pre_tool_call", "post_tool_call", "output"]

# point -> (snapshot path, policy_target_kind) required by the ACS manifest
TARGETS: dict[str, tuple[str, str]] = {
    "input": ("$snap.input", "user_input"),
    "pre_tool_call": ("$snap.tool_call.args", "tool_args"),
    "post_tool_call": ("$snap.tool_result.value", "tool_result"),
    "output": ("$snap.output", "assistant_output"),
}

DESCRIPTIONS: dict[str, str] = {
    "input": "User message, checked before the agent runs. Deny returns 403 and Foundry is never called.",
    "pre_tool_call": "Tool name and arguments, checked before the MCP tool runs. Deny returns an MCP error "
                     "result and the tool never runs. Transform rewrites the arguments.",
    "post_tool_call": "Tool result, checked before it returns to the agent. Deny discards it. Transform rewrites "
                      "it (for example masked contact fields).",
    "output": "Final answer, checked before it reaches the caller. Deny returns 403. Transform rewrites the "
              "answer.",
}

ENFORCED_AT: dict[str, str] = {
    "input": "APIM inbound on POST /agents/invoke",
    "pre_tool_call": "APIM inbound on MCP tools/call (POST /mcp/{agent})",
    "post_tool_call": "APIM outbound on the MCP tools/call response",
    "output": "APIM outbound on the Foundry response",
}

NOT_COVERED: dict[str, str] = {
    "agent_startup": "Runs inside Foundry; the gateway sees no session start.",
    "pre_model_call": "Model calls happen inside Foundry Agent Service, behind the gateway.",
    "post_model_call": "Model calls happen inside Foundry Agent Service, behind the gateway.",
    "agent_shutdown": "Runs inside Foundry; the gateway sees no session end.",
}

_PACKAGE = re.compile(r"^\s*package\s+([A-Za-z_][\w.]*)\s*$", re.M)


def validate_manifest(manifest: dict, modules: dict[str, str]) -> list[str]:
    """Structural checks before saving or publishing. Agent Controls compiles the Rego on publish."""
    problems: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest must be a JSON object"]
    if not str(manifest.get("agent_control_specification_version", "")).startswith("0.4"):
        problems.append("agent_control_specification_version must be 0.4.x")
    policies = manifest.get("policies") or {}
    if not isinstance(policies, dict) or not policies:
        problems.append("at least one policy is required")
        policies = {}
    packages = {}
    if not isinstance(modules, dict) or not modules:
        problems.append("at least one Rego module is required")
        modules = {}
    for name, src in modules.items():
        m = _PACKAGE.search(src or "")
        if not m:
            problems.append(f"module {name}: missing a package declaration")
        else:
            packages[m.group(1)] = name
    for pid, p in policies.items():
        query = str((p or {}).get("query", ""))
        if (p or {}).get("type") != "rego" or not query.startswith("data."):
            problems.append(f"policy {pid}: type must be rego and query must start with data.")
            continue
        pkg = query[len("data."):].rsplit(".", 1)[0]
        if packages and pkg not in packages:
            problems.append(f"policy {pid}: query {query} does not match any module package "
                            f"({', '.join(sorted(packages))})")
    annotators = manifest.get("annotators") or {}
    points = manifest.get("intervention_points") or {}
    if not points:
        problems.append("bind at least one intervention point")
    tools = manifest.get("tools") or {}
    for point, cfg in points.items():
        if point not in TARGETS:
            hint = NOT_COVERED.get(point, "not a hosted Unified Moderate source")
            problems.append(f"intervention point {point!r} is not enforced by the gateway: {hint}")
            continue
        cfg = cfg or {}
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
        if point in ("pre_tool_call", "post_tool_call"):
            if cfg.get("tool_name_from") != "$snap.tool_call.name":
                problems.append(f"{point}: tool_name_from must be $snap.tool_call.name")
            if not tools:
                problems.append(f"{point}: a tools catalog is required (unknown tools fail evaluation)")
    return problems