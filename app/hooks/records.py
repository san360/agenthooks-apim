"""Payload-free InterceptionRecords, run history, approvals and aggregate stats (in memory).

Records are also emitted as OTel spans/metrics, so Application Insights is the durable
store in Azure; the in-memory ring buffer powers the live UI.
"""

from __future__ import annotations

import time
import uuid
from collections import Counter, deque
from dataclasses import asdict, dataclass, field


@dataclass
class InterceptionRecord:
    ts: float
    tenant: str
    agent: str
    session: str
    sequence: int
    point: str
    decision: str
    reason: str | None
    engine: str
    policy_version: int | None
    latency_ms: float
    identity_before: str
    identity_after: str
    trace_id: str | None
    channel: str
    tool: str | None = None
    warnings: list[str] = field(default_factory=list)
    annotations: dict = field(default_factory=dict)
    approval_id: str | None = None
    preview: str | None = None  # only populated when AGENT_HOOKS_CAPTURE_CONTENT=true


@dataclass
class Approval:
    id: str
    tenant: str
    agent: str
    session: str
    point: str
    tool: str | None
    context_identity: str
    reason: str | None
    approval: dict
    ctx: dict  # kept server-side so the exact reviewed action can be executed
    created: float
    status: str = "pending"  # pending|approved|rejected|executed|refused
    result: object = None

    def public(self) -> dict:
        d = asdict(self)
        d.pop("ctx")
        d["args"] = (self.ctx.get("tool_call") or {}).get("args")
        return d


class Recorder:
    def __init__(self, max_records: int = 5000, max_runs: int = 500):
        self.records: deque[InterceptionRecord] = deque(maxlen=max_records)
        self.runs: deque[dict] = deque(maxlen=max_runs)
        self.approvals: dict[str, Approval] = {}

    def add(self, rec: InterceptionRecord) -> None:
        self.records.append(rec)

    def add_run(self, run: dict) -> None:
        self.runs.append(run)

    def query(self, tenant: str | None = None, agent: str | None = None, session: str | None = None,
              point: str | None = None, decision: str | None = None, limit: int = 200) -> list[dict]:
        out = []
        for r in reversed(self.records):
            if tenant and r.tenant != tenant:
                continue
            if agent and r.agent != agent:
                continue
            if session and r.session != session:
                continue
            if point and r.point != point:
                continue
            if decision and r.decision != decision:
                continue
            out.append(asdict(r))
            if len(out) >= limit:
                break
        return out

    def stats(self, tenant: str | None = None, since_s: float = 3600 * 24) -> dict:
        cutoff = time.time() - since_s
        by_point: dict[str, Counter] = {}
        by_agent: dict[str, Counter] = {}
        by_tenant: dict[str, Counter] = {}
        reasons: Counter = Counter()
        lat: dict[str, list[float]] = {}
        errors = 0
        for r in self.records:
            if r.ts < cutoff or (tenant and r.tenant != tenant):
                continue
            by_point.setdefault(r.point, Counter())[r.decision] += 1
            by_agent.setdefault(f"{r.tenant}/{r.agent}", Counter())[r.decision] += 1
            by_tenant.setdefault(r.tenant, Counter())[r.decision] += 1
            if r.decision != "allow" and r.reason:
                reasons[r.reason] += 1
            if r.reason == "engine_error" or "engine_error_continue" in r.warnings:
                errors += 1
            lat.setdefault(r.point, []).append(r.latency_ms)

        def p(vals: list[float], q: float) -> float:
            if not vals:
                return 0.0
            s = sorted(vals)
            return round(s[min(len(s) - 1, int(q * len(s)))], 2)

        return {
            "by_point": {k: dict(v) for k, v in by_point.items()},
            "by_agent": {k: dict(v) for k, v in by_agent.items()},
            "by_tenant": {k: dict(v) for k, v in by_tenant.items()},
            "top_reasons": reasons.most_common(10),
            "latency": {k: {"p50": p(v, 0.5), "p95": p(v, 0.95), "n": len(v)} for k, v in lat.items()},
            "engine_errors": errors,
            "total": sum(sum(c.values()) for c in by_point.values()),
            "runs": len([x for x in self.runs if (not tenant or x.get("tenant") == tenant)]),
        }

    def new_approval(self, **kw) -> Approval:
        a = Approval(id=uuid.uuid4().hex[:12], created=time.time(), **kw)
        self.approvals[a.id] = a
        return a


recorder = Recorder()
