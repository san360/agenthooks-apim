"""The Agent Hooks host: builds a context per interception point, asks the configured
engine for a verdict, enforces it fail-closed and records a payload-free record."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from opentelemetry.trace import Status, StatusCode

from app.config import settings
from app.hooks.engine import EngineError, Evaluation, HostedEngine, LocalEngine, most_restrictive
from app.hooks.identity import context_identity, identity
from app.hooks.points import HOSTED_DOCUMENTED, TARGETS
from app.hooks.records import InterceptionRecord, recorder
from app.telemetry import current_trace_id, decisions_counter, latency_hist, tracer


@dataclass
class Outcome:
    point: str
    decision: str
    target: object  # target after enforcement (transformed or original)
    evaluation: Evaluation
    record: InterceptionRecord
    approval_id: str | None = None

    @property
    def denied(self) -> bool:
        return self.decision == "deny"


@dataclass
class HookHost:
    tenant: str
    agent: str
    session: str
    policy: dict | None  # active policy version: {version, manifest, modules, hosted:{policy_id,...}}
    engine_mode: str = "local"  # local|hosted|hybrid
    on_error: str = "deny"  # deny|continue
    model_id: str = ""
    channel: str = "app"
    hosted_endpoint: str | None = None
    sequence: int = 0
    timeline: list[dict] = field(default_factory=list)

    def _base(self, point: str) -> dict:
        self.sequence += 1
        return {
            "interception_point": point,
            "agent": {"id": f"{self.tenant}/{self.agent}", "name": self.agent, "tenant": self.tenant},
            "session": {"id": self.session},
            "sequence": self.sequence,
            "model": {"id": self.model_id},
        }

    async def _evaluate(self, ctx: dict) -> Evaluation:
        point = ctx["interception_point"]
        if not self.policy:
            return Evaluation("allow", warnings=["no_policy_bound"], target_after=ctx["target"], engine="none")
        manifest, modules = self.policy["manifest"], self.policy["modules"]
        hosted_id = (self.policy.get("hosted") or {}).get("policy_id")
        local = LocalEngine()
        if self.engine_mode == "local":
            return await local.evaluate(manifest, modules, ctx)
        bound = point in (manifest.get("intervention_points") or {})
        if not bound:
            return Evaluation("allow", warnings=["no_policy_bound"], target_after=ctx["target"], engine=self.engine_mode)
        if point not in HOSTED_DOCUMENTED:
            result = await local.evaluate(manifest, modules, ctx)
            result.warnings.append("hosted_not_applicable")
            return result
        hosted = HostedEngine(self.hosted_endpoint)
        if self.engine_mode == "hosted":
            return await hosted.evaluate(hosted_id, ctx)
        # hybrid: local always; hosted for the documented sources, most restrictive wins
        lres = await local.evaluate(manifest, modules, ctx)
        try:
            hres = await hosted.evaluate(hosted_id, ctx)
        except EngineError as exc:
            lres.engine = "hybrid"
            lres.warnings.append("hosted_unavailable")
            lres.message = (lres.message or "") + f" [hosted: {str(exc)[:120]}]"
            return lres
        return most_restrictive(lres, hres)

    async def emit(self, point: str, target, **extra) -> Outcome:
        if point not in TARGETS:
            raise ValueError(point)
        ctx = self._base(point)
        ctx.update(extra)
        # place the target at its canonical snapshot location
        path = TARGETS[point][0][len("$snap."):].split(".")
        holder = ctx
        for p in path[:-1]:
            holder = holder.setdefault(p, {})
        holder[path[-1]] = target
        ctx["target"] = target

        tool = (ctx.get("tool_call") or {}).get("name")
        with tracer.start_as_current_span(f"agent_hooks.{point}") as span:
            span.set_attribute("agent_hooks.point", point)
            span.set_attribute("agent_hooks.tenant", self.tenant)
            span.set_attribute("gen_ai.agent.name", self.agent)
            span.set_attribute("gen_ai.conversation.id", self.session)
            span.set_attribute("agent_hooks.sequence", self.sequence)
            span.set_attribute("agent_hooks.engine_mode", self.engine_mode)
            if tool:
                span.set_attribute("gen_ai.tool.name", tool)
            t0 = time.perf_counter()
            try:
                ev = await self._evaluate(ctx)
            except Exception as exc:  # fail closed unless the agent opted into continue
                msg = str(exc)[:300]
                if self.on_error == "continue":
                    ev = Evaluation("allow", reason="engine_error", message=msg,
                                    warnings=["engine_error_continue"], target_after=target, engine=self.engine_mode)
                else:
                    ev = Evaluation("deny", reason="engine_error", message=msg, target_after=target,
                                    engine=self.engine_mode)
                span.record_exception(exc)
            ev.latency_ms = ev.latency_ms or round((time.perf_counter() - t0) * 1000, 2)

            approval_id = None
            if ev.decision == "deny" and ev.approval:
                ap = recorder.new_approval(
                    tenant=self.tenant, agent=self.agent, session=self.session, point=point, tool=tool,
                    context_identity=context_identity(ctx), reason=ev.reason, approval=ev.approval, ctx=ctx,
                )
                approval_id = ap.id

            rec = InterceptionRecord(
                ts=time.time(), tenant=self.tenant, agent=self.agent, session=self.session, sequence=self.sequence,
                point=point, decision=ev.decision, reason=ev.reason, engine=ev.engine,
                policy_version=(self.policy or {}).get("version"), latency_ms=ev.latency_ms,
                identity_before=identity(target), identity_after=identity(ev.target_after),
                trace_id=current_trace_id(), channel=self.channel, tool=tool, warnings=ev.warnings,
                annotations=ev.annotations, approval_id=approval_id,
                preview=(str(target)[:200] if settings.capture_content else None),
            )
            recorder.add(rec)
            span.set_attribute("agent_hooks.decision", ev.decision)
            span.set_attribute("agent_hooks.engine", ev.engine)
            span.set_attribute("agent_hooks.latency_ms", ev.latency_ms)
            span.set_attribute("agent_hooks.identity_before", rec.identity_before)
            span.set_attribute("agent_hooks.identity_after", rec.identity_after)
            if rec.policy_version is not None:
                span.set_attribute("agent_hooks.policy_version", rec.policy_version)
            if ev.reason:
                span.set_attribute("agent_hooks.reason", ev.reason)
            if ev.decision == "deny":
                span.set_status(Status(StatusCode.ERROR, ev.reason or "denied"))
            attrs = {"point": point, "decision": ev.decision, "tenant": self.tenant, "agent": self.agent,
                     "engine": ev.engine}
            decisions_counter.add(1, attrs)
            latency_hist.record(ev.latency_ms, {"point": point, "engine": ev.engine})

        self.timeline.append({
            "seq": self.sequence, "point": point, "decision": ev.decision, "reason": ev.reason,
            "message": ev.message, "tool": tool, "engine": ev.engine, "latency_ms": ev.latency_ms,
            "warnings": ev.warnings, "annotations": ev.annotations, "approval_id": approval_id,
            "transformed": rec.identity_before != rec.identity_after,
        })
        return Outcome(point, ev.decision, ev.target_after if ev.decision != "deny" else target, ev, rec, approval_id)
