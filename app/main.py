"""FastAPI app: policy management UI/API, agent invocation (app + APIM channels),
approvals, monitoring and coverage."""

from __future__ import annotations

import hmac
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry.propagate import inject
from pydantic import BaseModel, Field

from app.config import settings
from app.telemetry import setup_telemetry

setup_telemetry()

from app.agent import foundry  # noqa: E402
from app.agent.runner import run_agent  # noqa: E402
from app.agent.tools import TOOL_SCHEMAS, run_tool  # noqa: E402
from app.hooks.engine import EngineError, LocalEngine, validate_manifest  # noqa: E402
from app.hooks.host import HookHost  # noqa: E402
from app.hooks.identity import context_identity  # noqa: E402
from app.hooks.points import DESCRIPTIONS, HOSTED_DOCUMENTED, POINTS, TARGETS  # noqa: E402
from app.hooks.records import recorder  # noqa: E402
from app.store import publisher  # noqa: E402
from app.store.store import list_templates, load_template, slug_ok, store  # noqa: E402

logging.basicConfig(level=logging.INFO)
STATIC = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    await store.load()
    yield


app = FastAPI(title="Agent Hooks control plane", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

try:  # traces for every request (FastAPI server spans) when OTel is configured
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,static")
except Exception:  # pragma: no cover
    pass


def admin(x_admin_key: str | None = Header(default=None)) -> None:
    if settings.admin_key and not (x_admin_key and hmac.compare_digest(x_admin_key, settings.admin_key)):
        raise HTTPException(401, "admin key required (x-admin-key)")


def _404(fn):
    try:
        return fn()
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


# ---------------------------------------------------------------- models
class PolicyBody(BaseModel):
    manifest: dict
    modules: dict[str, str]
    note: str = ""


class TestBody(BaseModel):
    manifest: dict
    modules: dict[str, str]
    point: str
    target: object
    tool_name: str | None = None
    extra: dict = Field(default_factory=dict)


class AgentBody(BaseModel):
    id: str
    name: str | None = None
    instructions: str | None = None
    tools: list[str] | None = None
    run_mode: str | None = None
    engine: str | None = None
    on_error: str | None = None
    template: str | None = None


class TenantBody(BaseModel):
    id: str
    name: str
    description: str = ""
    agent_controls_endpoint: str = ""


class InvokeBody(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    session_id: str | None = None
    mode: str | None = None


class GatewayInvoke(BaseModel):
    agent: str
    message: str = Field(min_length=1, max_length=8000)
    session_id: str | None = None


class ApimInvoke(BaseModel):
    tenant: str
    agent: str
    message: str = Field(min_length=1, max_length=8000)


class ApproveBody(BaseModel):
    args: dict | None = None
    approver: str = "demo-approver"


# ---------------------------------------------------------------- pages / meta
@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/api/config")
async def config():
    return {
        "model": settings.model_deployment,
        "model_endpoint_configured": bool(settings.openai_endpoint),
        "content_safety_configured": bool(settings.content_safety_endpoint),
        "foundry_project_configured": bool(settings.foundry_project_endpoint),
        "agent_controls_configured": bool(settings.agent_controls_endpoint and settings.agent_controls_resource_id),
        "apim_gateway_url": settings.apim_gateway_url,
        "apim_tenants": sorted(settings.apim_tenant_keys.keys()),
        "appinsights": bool(settings.appinsights_connection_string),
        "admin_key_required": bool(settings.admin_key),
        "points": [{"id": p, "target": TARGETS[p][0], "kind": TARGETS[p][1], "description": DESCRIPTIONS[p],
                    "hosted_documented": p in HOSTED_DOCUMENTED} for p in POINTS],
        "tools": {k: v["description"] for k, v in TOOL_SCHEMAS.items()},
    }


# ---------------------------------------------------------------- tenants / agents
@app.get("/api/tenants", dependencies=[Depends(admin)])
async def tenants():
    return [{**{k: v for k, v in t.items() if k != "agents"},
             "agents": [{k: v for k, v in a.items() if k != "versions"} | {"versions": [
                 {k: v for k, v in ver.items() if k not in ("manifest", "modules")} for ver in a["versions"]]}
                 for a in t["agents"]]} for t in store.tenants()]


@app.post("/api/tenants", dependencies=[Depends(admin)])
async def add_tenant(body: TenantBody):
    if not slug_ok(body.id):
        raise HTTPException(400, "tenant id must be a lowercase slug")
    try:
        return await store.add_tenant(body.model_dump())
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/tenants/{tid}/agents/{aid}", dependencies=[Depends(admin)])
async def get_agent(tid: str, aid: str):
    return _404(lambda: store.agent(tid, aid))


@app.put("/api/tenants/{tid}/agents/{aid}", dependencies=[Depends(admin)])
async def put_agent(tid: str, aid: str, body: AgentBody):
    if not slug_ok(aid) or body.id != aid:
        raise HTTPException(400, "agent id must be a lowercase slug and match the path")
    data = {k: v for k, v in body.model_dump().items() if v is not None and k != "template"}
    if body.tools and set(body.tools) - set(TOOL_SCHEMAS):
        raise HTTPException(400, f"unknown tools: {set(body.tools) - set(TOOL_SCHEMAS)}")
    if body.run_mode and body.run_mode not in ("host-loop", "foundry-agent"):
        raise HTTPException(400, "run_mode must be host-loop or foundry-agent")
    if body.engine and body.engine not in ("local", "hosted", "hybrid"):
        raise HTTPException(400, "engine must be local, hosted or hybrid")
    if body.on_error and body.on_error not in ("deny", "continue"):
        raise HTTPException(400, "on_error must be deny or continue")
    _404(lambda: store.tenant(tid))
    exists = any(a["id"] == aid for a in store.tenant(tid)["agents"])
    if not exists and not body.instructions:
        raise HTTPException(400, "instructions are required for a new agent")
    return await store.upsert_agent(tid, data, body.template)


@app.post("/api/tenants/{tid}/agents/{aid}/foundry-sync", dependencies=[Depends(admin)])
async def foundry_sync(tid: str, aid: str):
    t, a = _404(lambda: (store.tenant(tid), store.agent(tid, aid)))
    try:
        info = await foundry.sync_agent(tid, a)
    except Exception as exc:
        raise HTTPException(502, f"Foundry sync failed: {exc}") from exc
    a["foundry"] = {**info, "synced_at": time.time()}
    await store.update()
    return a["foundry"]


@app.get("/api/foundry/agents", dependencies=[Depends(admin)])
async def foundry_agents():
    try:
        return await foundry.list_agents()
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc


# ---------------------------------------------------------------- policies
@app.get("/api/templates", dependencies=[Depends(admin)])
async def templates():
    return list_templates()


@app.get("/api/templates/{name}", dependencies=[Depends(admin)])
async def template(name: str):
    return _404(lambda: load_template(name))


@app.post("/api/policies/validate", dependencies=[Depends(admin)])
async def validate(body: PolicyBody):
    problems = validate_manifest(body.manifest, body.modules)
    return {"valid": not problems, "problems": problems}


@app.post("/api/policies/test", dependencies=[Depends(admin)])
async def test_policy(body: TestBody):
    """Evaluate one interception point against a sample target with the real annotators."""
    if body.point not in TARGETS:
        raise HTTPException(400, "unknown point")
    problems = validate_manifest(body.manifest, body.modules)
    if problems:
        return {"valid": False, "problems": problems}
    host = HookHost(tenant="policy-test", agent="draft", session="test", policy=None)
    ctx = host._base(body.point)
    ctx.update(body.extra)
    if body.point in ("pre_tool_call", "post_tool_call"):
        ctx.setdefault("tool_call", {"id": "call_test", "name": body.tool_name or "lookup_order", "args": {}})
        ctx["tool_call"]["name"] = body.tool_name or ctx["tool_call"]["name"]
        if body.point == "post_tool_call":
            ctx.setdefault("tool_result", {"is_error": False, "duration_ms": 1})
    path = TARGETS[body.point][0][len("$snap."):].split(".")
    holder = ctx
    for p in path[:-1]:
        holder = holder.setdefault(p, {})
    holder[path[-1]] = body.target
    ctx["target"] = body.target
    try:
        ev = await LocalEngine().evaluate(body.manifest, body.modules, ctx)
    except Exception as exc:
        return {"valid": True, "error": str(exc), "decision": "deny", "reason": "engine_error"}
    return {"valid": True, **ev.to_dict()}


@app.post("/api/tenants/{tid}/agents/{aid}/versions", dependencies=[Depends(admin)])
async def add_version(tid: str, aid: str, body: PolicyBody):
    _404(lambda: store.agent(tid, aid))
    problems = validate_manifest(body.manifest, body.modules)
    if problems:
        raise HTTPException(400, {"problems": problems})
    return await store.add_version(tid, aid, body.manifest, body.modules, body.note)


@app.post("/api/tenants/{tid}/agents/{aid}/versions/{ver}/activate", dependencies=[Depends(admin)])
async def activate(tid: str, aid: str, ver: int):
    _404(lambda: store.version(tid, aid, ver))
    return await store.activate(tid, aid, ver)


@app.get("/api/tenants/{tid}/agents/{aid}/versions/{ver}/arm-preview", dependencies=[Depends(admin)])
async def arm_preview(tid: str, aid: str, ver: int):
    t, a, v = _404(lambda: (store.tenant(tid), store.agent(tid, aid), store.version(tid, aid, ver)))
    return publisher.preview_payloads(t, a, v)


@app.post("/api/tenants/{tid}/agents/{aid}/versions/{ver}/publish", dependencies=[Depends(admin)])
async def publish(tid: str, aid: str, ver: int):
    t, a, v = _404(lambda: (store.tenant(tid), store.agent(tid, aid), store.version(tid, aid, ver)))
    try:
        v["hosted"] = await publisher.publish(t, a, v)
    except Exception as exc:
        v["hosted"] = {"error": str(exc)[:600], "attempted_at": time.time()}
        await store.update()
        raise HTTPException(502, v["hosted"]["error"]) from exc
    await store.update()
    return v["hosted"]


@app.get("/api/coverage", dependencies=[Depends(admin)])
async def coverage():
    rows = []
    for t in store.tenants():
        for a in t["agents"]:
            pol = store.active_policy(t["id"], a["id"])
            m = (pol or {}).get("manifest", {})
            ips = m.get("intervention_points") or {}
            rows.append({
                "tenant": t["id"], "agent": a["id"], "engine": a.get("engine"), "run_mode": a.get("run_mode"),
                "on_error": a.get("on_error"), "version": (pol or {}).get("version"),
                "hosted": bool(((pol or {}).get("hosted") or {}).get("policy_id")),
                "foundry": bool(a.get("foundry")),
                "points": {p: ({"bound": True, "annotators": list((ips[p].get("annotations") or {}).keys())}
                               if p in ips else {"bound": False}) for p in POINTS},
            })
    return rows


# ---------------------------------------------------------------- invocation
async def _invoke(tid: str, aid: str, message: str, channel: str, session_id=None, mode=None) -> dict:
    t, a = _404(lambda: (store.tenant(tid), store.agent(tid, aid)))
    if mode and mode not in ("host-loop", "foundry-agent"):
        raise HTTPException(400, "mode must be host-loop or foundry-agent")
    return await run_agent(t, a, store.active_policy(tid, aid), message, channel=channel,
                           session_id=session_id, mode=mode)


@app.post("/api/tenants/{tid}/agents/{aid}/invoke", dependencies=[Depends(admin)])
async def invoke(tid: str, aid: str, body: InvokeBody):
    return await _invoke(tid, aid, body.message, "app", body.session_id, body.mode)


def gateway_auth(x_apim_secret: str | None = Header(default=None),
                 x_tenant_id: str | None = Header(default=None)) -> str:
    if not settings.apim_shared_secret:
        raise HTTPException(503, "gateway channel is not configured")
    if not x_apim_secret or not hmac.compare_digest(x_apim_secret, settings.apim_shared_secret):
        raise HTTPException(401, "requests must come through API Management")
    if not x_tenant_id:
        raise HTTPException(400, "x-tenant-id missing (set by the APIM product policy)")
    return x_tenant_id


@app.get("/api/gateway/agents")
async def gateway_agents(tid: str = Depends(gateway_auth)):
    t = _404(lambda: store.tenant(tid))
    return [{"id": a["id"], "name": a["name"], "tools": a["tools"]} for a in t["agents"]]


@app.post("/api/gateway/invoke")
async def gateway_invoke(body: GatewayInvoke, tid: str = Depends(gateway_auth)):
    res = await _invoke(tid, body.agent, body.message, "apim", body.session_id)
    return res


@app.post("/api/apim/invoke", dependencies=[Depends(admin)])
async def apim_invoke(body: ApimInvoke):
    """Demo helper: the UI calls the agent *through* the APIM gateway with the tenant's key."""
    key = settings.apim_tenant_keys.get(body.tenant)
    if not settings.apim_gateway_url or not key:
        raise HTTPException(400, "APIM gateway or tenant subscription key is not configured")
    headers = {"Ocp-Apim-Subscription-Key": key}
    inject(headers)
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(f"{settings.apim_gateway_url.rstrip('/')}/agents/invoke", headers=headers,
                              json={"agent": body.agent, "message": body.message})
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:1000]}
    return JSONResponse({"gateway_status": r.status_code, "response": data}, status_code=200)


# ---------------------------------------------------------------- approvals
@app.get("/api/approvals", dependencies=[Depends(admin)])
async def approvals(tenant: str | None = None):
    return [a.public() for a in sorted(recorder.approvals.values(), key=lambda x: -x.created)
            if not tenant or a.tenant == tenant]


@app.post("/api/approvals/{apid}/approve", dependencies=[Depends(admin)])
async def approve(apid: str, body: ApproveBody):
    ap = recorder.approvals.get(apid)
    if not ap:
        raise HTTPException(404, "approval not found")
    if ap.status != "pending":
        raise HTTPException(409, f"approval is {ap.status}")
    ttl = int((ap.approval or {}).get("ttl_seconds", 3600))
    if time.time() - ap.created > ttl:
        ap.status = "expired"
        raise HTTPException(409, "approval expired")
    ctx = ap.ctx
    if body.args is not None:  # caller tries to execute with (possibly) different arguments
        mutated = {**ctx, "target": body.args, "tool_call": {**ctx["tool_call"], "args": body.args}}
        if context_identity(mutated) != ap.context_identity:
            ap.status = "refused"
            raise HTTPException(409, "arguments differ from the reviewed context; approval is bound to "
                                     f"{ap.context_identity}")
    if ap.point != "pre_tool_call" or not ap.tool:
        ap.status = "approved"
        return ap.public()
    args = ctx["tool_call"]["args"]
    value, is_error, dur = run_tool(ap.tool, args)
    t, a = store.tenant(ap.tenant), store.agent(ap.tenant, ap.agent)
    host = HookHost(tenant=ap.tenant, agent=ap.agent, session=ap.session, policy=store.active_policy(t["id"], a["id"]),
                    engine_mode=a.get("engine", "local"), on_error=a.get("on_error", "deny"),
                    model_id=settings.model_deployment, channel="approval", sequence=ctx.get("sequence", 0))
    o = await host.emit("post_tool_call", value, tool_call=dict(ctx["tool_call"]),
                        tool_result={"is_error": is_error, "duration_ms": dur})
    ap.status = "executed"
    ap.result = {"approver": body.approver, "post_tool_call": o.decision,
                 "value": o.target if not o.denied else "withheld by policy"}
    return ap.public()


@app.post("/api/approvals/{apid}/reject", dependencies=[Depends(admin)])
async def reject(apid: str):
    ap = recorder.approvals.get(apid)
    if not ap:
        raise HTTPException(404, "approval not found")
    if ap.status != "pending":
        raise HTTPException(409, f"approval is {ap.status}")
    ap.status = "rejected"
    return ap.public()


# ---------------------------------------------------------------- monitoring
@app.get("/api/records", dependencies=[Depends(admin)])
async def records(tenant: str | None = None, agent: str | None = None, session: str | None = None,
                  point: str | None = None, decision: str | None = None, limit: int = 200):
    return recorder.query(tenant, agent, session, point, decision, min(limit, 1000))


@app.get("/api/runs", dependencies=[Depends(admin)])
async def runs(tenant: str | None = None, limit: int = 100):
    items = [r for r in reversed(recorder.runs) if not tenant or r["tenant"] == tenant]
    return items[:limit]


@app.get("/api/stats", dependencies=[Depends(admin)])
async def stats(tenant: str | None = None):
    return recorder.stats(tenant)


@app.exception_handler(EngineError)
async def engine_error(_: Request, exc: EngineError):
    return JSONResponse({"detail": str(exc)}, status_code=500)
