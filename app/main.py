"""FastAPI app.

Control plane: author, validate, version, activate and publish Agent Controls policies
(ARM raiPolicies/raiRegos) and point the APIM gateway at each agent's active policy.
Data plane helpers: a Playground that calls agents *through APIM*, the MCP tool server
(only reachable through APIM) and the gateway decision feed for monitoring.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from azure.core.exceptions import AzureError
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry.propagate import inject
from pydantic import BaseModel, Field

from app.config import settings
from app.telemetry import setup_telemetry

setup_telemetry()

from app import gateway_feed, monitoring_history  # noqa: E402
from app.agent import foundry  # noqa: E402
from app.agent.tools import TOOL_SCHEMAS  # noqa: E402
from app.hooks.points import DESCRIPTIONS, ENFORCED_AT, NOT_COVERED, POINTS, TARGETS, validate_manifest  # noqa: E402
from app.mcp_server import build_app as build_mcp, server as mcp_server  # noqa: E402
from app.store import apim_sync, publisher  # noqa: E402
from app.store.store import list_templates, load_template, slug_ok, store  # noqa: E402

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("agenthooks")
STATIC = Path(__file__).resolve().parent / "static"
_mcp_inner, _mcp_guarded = build_mcp()
_last_reconcile: dict = {}


async def _reconcile_once() -> None:
    """One reconcile pass. Exported logs carry counts and exception types only: error and result
    strings may contain Azure response text, so they stay in the admin-protected routing view."""
    try:
        report = await apim_sync.reconcile(store)
        _last_reconcile.clear()
        _last_reconcile.update(report, at=time.time())
        counts = {k: len(report.get(k) or []) for k in ("foundry", "published", "apim", "errors")}
        if any(counts.values()):
            log.info("reconcile: foundry=%d published=%d apim=%d errors=%d", *counts.values())
    except Exception as exc:  # keep reconciling
        _last_reconcile.clear()
        _last_reconcile.update(foundry=[], published=[], apim=[], errors=[f"reconcile: {exc}"[:300]], at=time.time())
        log.warning("reconcile failed: %s", type(exc).__name__)


async def _reconcile_loop() -> None:
    while True:
        await _reconcile_once()
        await asyncio.sleep(max(30, settings.reconcile_seconds))


@asynccontextmanager
async def lifespan(_: FastAPI):
    await store.load()
    task = asyncio.create_task(_reconcile_loop()) if settings.bootstrap_on_startup else None
    async with mcp_server.session_manager.run():
        yield
    if task:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Agent Controls demo: control plane", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/mcp", _mcp_guarded, name="mcp")

try:  # server spans for every request when OTel is configured
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,static")
except Exception:  # pragma: no cover
    pass


def admin(x_admin_key: str | None = Header(default=None)) -> None:
    if settings.admin_key and not (x_admin_key and hmac.compare_digest(x_admin_key, settings.admin_key)):
        raise HTTPException(401, "admin key required (x-admin-key)")


def apim_only(x_apim_secret: str | None = Header(default=None)) -> None:
    if not settings.apim_shared_secret:
        raise HTTPException(503, "gateway channel is not configured")
    if not x_apim_secret or not hmac.compare_digest(x_apim_secret, settings.apim_shared_secret):
        raise HTTPException(401, "only API Management may call this endpoint")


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


class AgentBody(BaseModel):
    id: str
    name: str | None = None
    instructions: str | None = None
    tools: list[str] | None = None
    template: str | None = None


class ApimInvoke(BaseModel):
    tenant: str
    agent: str
    message: str = Field(min_length=1, max_length=8000)
    previous_response_id: str | None = None
    key_tenant: str | None = Field(default=None, description="demo: send this other tenant's key (isolation test)")
    key_override: str | None = Field(default=None, description="demo: send this literal key (invalid key test)")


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
        "foundry_configured": foundry.enabled(),
        "agent_controls_configured": bool(settings.agent_controls_endpoint and settings.agent_controls_resource_id),
        "apim_gateway_url": settings.apim_gateway_url,
        "apim_tenants": sorted(settings.apim_tenant_keys.keys()),
        "apim_sync": apim_sync.enabled(),
        "deployed": settings.bootstrap_on_startup,
        "appinsights": bool(settings.appinsights_connection_string),
        "appinsights_history": monitoring_history.enabled(),
        "admin_key_required": bool(settings.admin_key),
        "points": [{"id": p, "target": TARGETS[p][0], "kind": TARGETS[p][1], "description": DESCRIPTIONS[p],
                    "enforced_at": ENFORCED_AT[p]} for p in POINTS],
        "not_covered": NOT_COVERED,
        "tools": {k: v["description"] for k, v in TOOL_SCHEMAS.items()},
    }


# ---------------------------------------------------------------- tenants / agents
def _agent_summary(a: dict) -> dict:
    return {k: v for k, v in a.items() if k != "versions"} | {"versions": [
        {k: v for k, v in ver.items() if k not in ("manifest", "modules")} for ver in a["versions"]]}


@app.get("/api/tenants", dependencies=[Depends(admin)])
async def tenants():
    keys = settings.apim_tenant_keys
    return [{**{k: v for k, v in t.items() if k != "agents"}, "has_key": t["id"] in keys,
             "named_value": apim_sync.named_value(t["id"]), "routing": apim_sync.routing(t),
             "apim_status": apim_sync.status(t["id"]),
             "agents": [_agent_summary(a) for a in t["agents"]]} for t in store.tenants()]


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
    if body.template and body.template not in {t["name"] for t in list_templates()}:
        raise HTTPException(400, "unknown template")
    _404(lambda: store.tenant(tid))
    exists = any(a["id"] == aid for a in store.tenant(tid)["agents"])
    if not exists and not body.instructions:
        raise HTTPException(400, "instructions are required for a new agent")
    return await store.upsert_agent(tid, data, body.template)


@app.post("/api/tenants/{tid}/agents/{aid}/foundry-sync", dependencies=[Depends(admin)])
async def foundry_sync(tid: str, aid: str):
    a = _404(lambda: store.agent(tid, aid))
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
@app.get("/api/tenants/{tid}/agents/{aid}/hosted-policies", dependencies=[Depends(admin)])
async def hosted_policies(tid: str, aid: str):
    t, a = _404(lambda: (store.tenant(tid), store.agent(tid, aid)))
    try:
        return await publisher.list_hosted(t, a)
    except (publisher.PublishError, httpx.HTTPError, AzureError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/tenants/{tid}/agents/{aid}/hosted-policies/{name}", dependencies=[Depends(admin)])
async def fetch_hosted_policy(tid: str, aid: str, name: str):
    t, a = _404(lambda: (store.tenant(tid), store.agent(tid, aid)))
    try:
        result = await publisher.fetch_hosted(t, a, name)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (publisher.PublishError, httpx.HTTPError, AzureError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/tenants/{tid}/agents/{aid}/hosted-policies/{name}/raw", dependencies=[Depends(admin)])
async def fetch_hosted_policy_raw(tid: str, aid: str, name: str):
    t, a = _404(lambda: (store.tenant(tid), store.agent(tid, aid)))
    try:
        result = await publisher.fetch_hosted_raw(t, a, name)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (publisher.PublishError, httpx.HTTPError, AzureError) as exc:
        raise HTTPException(502, str(exc)) from exc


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


@app.post("/api/tenants/{tid}/agents/{aid}/versions", dependencies=[Depends(admin)])
async def add_version(tid: str, aid: str, body: PolicyBody):
    _404(lambda: store.agent(tid, aid))
    problems = validate_manifest(body.manifest, body.modules)
    if problems:
        raise HTTPException(400, {"problems": problems})
    return await store.add_version(tid, aid, body.manifest, body.modules, body.note)


async def _publish(t: dict, a: dict, v: dict) -> dict:
    try:
        v["hosted"] = await publisher.publish(t, a, v)
    except Exception as exc:
        v["hosted"] = {"error": str(exc)[:600], "attempted_at": time.time()}
        await store.update()
        raise HTTPException(502, v["hosted"]["error"]) from exc
    await store.update()
    return v["hosted"]


async def _push(t: dict) -> dict:
    try:
        return await apim_sync.push(t)
    except Exception as exc:
        return {"synced": False, "error": str(exc)[:400]}


@app.post("/api/tenants/{tid}/agents/{aid}/versions/{ver}/activate", dependencies=[Depends(admin)])
async def activate(tid: str, aid: str, ver: int):
    """Activate = this version goes live: publish it (if needed) and point APIM at it."""
    t, a, v = _404(lambda: (store.tenant(tid), store.agent(tid, aid), store.version(tid, aid, ver)))
    if not (v.get("hosted") or {}).get("policy_name"):
        await _publish(t, a, v)
    await store.activate(tid, aid, ver)
    return {"version": ver, "hosted": v["hosted"], "apim": await _push(t)}


@app.get("/api/tenants/{tid}/agents/{aid}/versions/{ver}", dependencies=[Depends(admin)])
async def get_version(tid: str, aid: str, ver: int):
    return _404(lambda: store.version(tid, aid, ver))


@app.get("/api/tenants/{tid}/agents/{aid}/versions/{ver}/arm-preview", dependencies=[Depends(admin)])
async def arm_preview(tid: str, aid: str, ver: int):
    t, a, v = _404(lambda: (store.tenant(tid), store.agent(tid, aid), store.version(tid, aid, ver)))
    return publisher.preview_payloads(t, a, v)


@app.post("/api/tenants/{tid}/agents/{aid}/versions/{ver}/publish", dependencies=[Depends(admin)])
async def publish(tid: str, aid: str, ver: int):
    """Publish to Agent Controls without going live (unless this is already the active version)."""
    t, a, v = _404(lambda: (store.tenant(tid), store.agent(tid, aid), store.version(tid, aid, ver)))
    hosted = await _publish(t, a, v)
    apim = await _push(t) if a.get("active_version") == ver else {"synced": False, "reason": "not the active version"}
    return {**hosted, "apim": apim}


@app.get("/api/coverage", dependencies=[Depends(admin)])
async def coverage():
    """Active policy per agent. `desired` comes from this app's store; `gateway` is what the APIM
    named value actually contains (read-only ARM GET), or `unknown` when it could not be read."""
    rows = []
    for t in store.tenants():
        route = apim_sync.routing(t)
        try:
            observed = await apim_sync.current(t["id"])
        except Exception:
            observed = None
        for a in t["agents"]:
            pol = store.active_policy(t["id"], a["id"])
            m = (pol or {}).get("manifest", {})
            ips = m.get("intervention_points") or {}
            rows.append({
                "tenant": t["id"], "agent": a["id"], "version": (pol or {}).get("version"),
                "policy": ((pol or {}).get("hosted") or {}).get("policy_name"),
                "desired": a["id"] in route,
                "gateway": apim_sync.gateway_state(a["id"], route, observed),
                "gateway_route": (observed or {}).get(a["id"]),
                "foundry": bool(a.get("foundry")),
                "points": {p: ({"bound": True, "annotators": list((ips[p].get("annotations") or {}).keys())}
                               if p in ips else {"bound": False}) for p in POINTS},
            })
    return rows


@app.get("/api/apim/routing", dependencies=[Depends(admin)])
async def apim_routing():
    """Desired routing (from the store) vs what the gateway uses now (APIM named values)."""
    out = []
    for t in store.tenants():
        try:
            live = await apim_sync.current(t["id"])
        except Exception:
            live = None
        out.append({"tenant": t["id"], "named_value": apim_sync.named_value(t["id"]),
                    "desired": apim_sync.routing(t), "gateway": live})
    return {"apim_sync": apim_sync.enabled(), "last_reconcile": _last_reconcile, "tenants": out}


@app.post("/api/reconcile", dependencies=[Depends(admin)])
async def reconcile_now():
    if not settings.bootstrap_on_startup:
        raise HTTPException(409, "reconcile runs in the deployed app only")
    return await apim_sync.reconcile(store)


# ---------------------------------------------------------------- durable monitoring (Application Insights)
def _history_error(exc: monitoring_history.HistoryError) -> JSONResponse:
    log.warning("monitoring history query failed: %s", exc.code)
    status = 503 if exc.code == "not_configured" else 502
    return JSONResponse({"status": "error", "source": "application_insights", "error": exc.to_dict()}, status)


@app.get("/api/monitoring/history", dependencies=[Depends(admin)])
async def monitoring_history_rows(window: str = "24h", tenant: str | None = None, agent: str | None = None,
                                  point: str | None = None, decision: str | None = None, limit: int = 200):
    """Gateway decisions from Application Insights. Never falls back to the in-memory feed."""
    try:
        f = monitoring_history.validate_filters(window, tenant, agent, point, decision, limit)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    try:
        return await monitoring_history.history(f)
    except monitoring_history.HistoryError as exc:
        return _history_error(exc)


@app.get("/api/monitoring/trace/{operation_id}", dependencies=[Depends(admin)])
async def monitoring_trace(operation_id: str):
    if not monitoring_history.valid_operation(operation_id):
        raise HTTPException(400, "operation_id must be a 32-character lowercase hex trace id")
    try:
        return await monitoring_history.trace(operation_id)
    except monitoring_history.HistoryError as exc:
        return _history_error(exc)


# ---------------------------------------------------------------- data plane (through APIM)
async def _feed(tenant: str | None, agent: str | None, since: float | None, limit: int) -> list[dict]:
    if settings.bootstrap_on_startup or not settings.deployed_app_url:
        return gateway_feed.query(tenant, agent, since, limit)
    params = {k: v for k, v in {"tenant": tenant, "agent": agent, "since": since, "limit": limit}.items() if v}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"{settings.deployed_app_url.rstrip('/')}/api/gateway/decisions", params=params,
                                 headers={"x-admin-key": settings.admin_key})
        return r.json() if r.status_code == 200 else []
    except Exception:
        return []


@app.post("/api/apim/invoke", dependencies=[Depends(admin)])
async def apim_invoke(body: ApimInvoke):
    """Playground: call the agent *through* the APIM gateway with the tenant's subscription key."""
    key = (body.key_override if body.key_override is not None
           else settings.apim_tenant_keys.get(body.key_tenant or body.tenant))
    if not settings.apim_gateway_url or key is None:
        raise HTTPException(400, "APIM gateway or tenant subscription key is not configured")
    headers = {"Ocp-Apim-Subscription-Key": key}
    inject(headers)
    started = time.time()
    payload = {"agent": body.agent, "message": body.message}
    if body.previous_response_id:
        payload["previous_response_id"] = body.previous_response_id
    async with httpx.AsyncClient(timeout=150) as client:
        r = await client.post(f"{settings.apim_gateway_url.rstrip('/')}/agents/invoke", headers=headers,
                              json=payload)
    elapsed = round((time.time() - started) * 1000)
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:1000]}
    await asyncio.sleep(1.5)  # tool decisions arrive via APIM's one-way feed
    tools = [d for d in await _feed(body.tenant, body.agent, started - 1, 100)
             if d.get("point") in ("pre_tool_call", "post_tool_call")]
    return JSONResponse({"gateway_status": r.status_code, "elapsed_ms": elapsed, "response": data,
                         "tool_decisions": list(reversed(tools))})


@app.post("/api/gateway/decisions", dependencies=[Depends(apim_only)])
async def gateway_decisions_in(request: Request):
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "JSON array expected") from exc
    return {"accepted": gateway_feed.add(body if isinstance(body, list) else [body])}


@app.get("/api/gateway/decisions", dependencies=[Depends(admin)])
async def gateway_decisions(tenant: str | None = None, agent: str | None = None, since: float | None = None,
                            limit: int = 200):
    return await _feed(tenant, agent, since, min(limit, 1000))


@app.get("/api/stats", dependencies=[Depends(admin)])
async def stats(tenant: str | None = None):
    return gateway_feed.stats(await _feed(tenant, None, None, 1000))


@app.exception_handler(KeyError)
async def key_error(_: Request, exc: KeyError):
    return JSONResponse({"detail": str(exc)}, status_code=404)


