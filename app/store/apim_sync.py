"""Point the APIM gateway at each agent's active published policy.

The gateway reads one named value per tenant, `agent-policies-<tenant>`, holding base64
JSON `{"<agent>": {"p": <policy name>, "v": <version>, "f": <foundry agent name>}}`.
The app writes it through ARM (API Management Service Contributor on the APIM resource).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time

import httpx

from app.agent import foundry
from app.config import settings

log = logging.getLogger(__name__)
_last: dict[str, dict] = {}


class SyncError(Exception):
    pass


def named_value(tenant_id: str) -> str:
    return f"agent-policies-{tenant_id}"


def routing(tenant: dict) -> dict:
    """Agents whose active version is published. Others are unknown to the gateway (404)."""
    out = {}
    for a in tenant["agents"]:
        ver = next((v for v in a["versions"] if v["version"] == a.get("active_version")), None)
        hosted = (ver or {}).get("hosted") or {}
        if hosted.get("policy_name"):
            out[a["id"]] = {"p": hosted["policy_name"], "v": ver["version"], "f": foundry.foundry_name(tenant["id"], a["id"])}
    return out


def gateway_state(agent_id: str, desired: dict, observed: dict | None) -> str:
    """Compare the app's desired route for one agent with the named value read from APIM.

    unknown: APIM was not read (local run, no permission, error); routed: APIM matches the
    desired entry; differs: APIM routes the agent to another policy/version; not_routed: absent.
    """
    if observed is None:
        return "unknown"
    if agent_id not in observed:
        return "not_routed"
    return "routed" if observed[agent_id] == desired.get(agent_id) else "differs"


def encode(route: dict) -> str:
    return base64.b64encode(json.dumps(route, separators=(",", ":"), sort_keys=True).encode()).decode()


def decode(value: str) -> dict:
    return json.loads(base64.b64decode(value or "e30=").decode() or "{}")


def enabled() -> bool:
    return bool(settings.apim_sync and settings.apim_resource_id)


def status(tenant_id: str) -> dict:
    return _last.get(tenant_id, {})


async def current(tenant_id: str) -> dict | None:
    """What the gateway uses right now (decoded named value), or None when unreadable."""
    if not settings.apim_resource_id:
        return None
    from app.azure_auth import arm_token

    url = (f"https://management.azure.com{settings.apim_resource_id}/namedValues/{named_value(tenant_id)}"
           f"?api-version={settings.apim_api_version}")
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(url, headers={"Authorization": f"Bearer {await arm_token()}"})
    if r.status_code != 200:
        return None
    try:
        return decode((r.json().get("properties") or {}).get("value", ""))
    except ValueError:
        return None


async def push(tenant: dict) -> dict:
    """Write the tenant's routing to APIM if it differs. Returns what the gateway now uses."""
    route = routing(tenant)
    if not enabled():
        return {"synced": False, "routing": route,
                "reason": "APIM sync is off here (local run). The deployed app writes APIM named values."}
    from app.azure_auth import arm_token

    name = named_value(tenant["id"])
    url = (f"https://management.azure.com{settings.apim_resource_id}/namedValues/{name}"
           f"?api-version={settings.apim_api_version}")
    value = encode(route)
    headers = {"Authorization": f"Bearer {await arm_token()}"}
    async with httpx.AsyncClient(timeout=60) as client:
        g = await client.get(url, headers=headers)
        current = ((g.json().get("properties") or {}).get("value") if g.status_code == 200 else None)
        changed = current != value
        if changed:
            r = await client.put(url, headers=headers, json={"properties": {
                "displayName": name, "value": value, "secret": False,
                "tags": ["agenthooks"]}})
            if r.status_code not in (200, 201, 202):
                raise SyncError(f"PUT named value {name} -> HTTP {r.status_code}: {r.text[:300]}")
            loc = r.headers.get("location") or r.headers.get("azure-asyncoperation")
            for _ in range(30 if r.status_code == 202 and loc else 0):
                await asyncio.sleep(2)
                p = await client.get(loc, headers=headers)
                if p.status_code == 200:
                    break
    res = {"synced": True, "changed": changed, "named_value": name, "routing": route, "at": time.time()}
    _last[tenant["id"]] = res
    log.info("APIM routing %s changed=%s agents=%s", name, changed, sorted(route))
    return res


async def reconcile(store) -> dict:
    """Deployed app: make Foundry agents, published policies and APIM routing match the store."""
    from app.store import publisher

    report = {"foundry": [], "published": [], "apim": [], "errors": []}
    dirty = False
    for t in store.tenants():
        for a in t["agents"]:
            if foundry.enabled() and (a.get("foundry") or {}).get("fingerprint") != foundry.fingerprint(t["id"], a):
                try:
                    a["foundry"] = {**await foundry.sync_agent(t["id"], a), "synced_at": time.time()}
                    report["foundry"].append(f"{t['id']}/{a['id']}")
                    dirty = True
                except Exception as exc:
                    report["errors"].append(f"foundry {t['id']}/{a['id']}: {exc}"[:300])
            ver = next((v for v in a["versions"] if v["version"] == a.get("active_version")), None)
            if ver and not (ver.get("hosted") or {}).get("policy_name") and settings.agent_controls_resource_id:
                try:
                    ver["hosted"] = await publisher.publish(t, a, ver)
                    report["published"].append(f"{t['id']}/{a['id']} v{ver['version']}")
                    dirty = True
                except Exception as exc:
                    report["errors"].append(f"publish {t['id']}/{a['id']}: {exc}"[:300])
    if dirty:
        await store.update()
    if enabled():
        for t in store.tenants():
            try:
                r = await push(t)
                if r.get("changed"):
                    report["apim"].append(r["named_value"])
            except Exception as exc:
                report["errors"].append(f"apim {t['id']}: {exc}"[:300])
    return report
