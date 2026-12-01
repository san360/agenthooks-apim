"""Publish a policy version to Foundry Agent Controls through ARM.

Each version becomes content-addressed resources on the Content Safety account.
Names include tenant, agent, version and an artifact digest so independent local
and deployed stores cannot silently reuse different artifacts under the same name.
Updating a policy publishes a new name rather than overwriting the active one, so a
rollback is just activating the previous version.
"""

from __future__ import annotations

import json
import hashlib
import re
import time

import httpx

from app.config import settings


class PublishError(Exception):
    pass


def _name(*parts: str) -> str:
    name = re.sub(r"[^a-z0-9-]", "-", "-".join(parts).lower()).strip("-")
    if len(name) <= 60:
        return name
    return f"{name[:43].rstrip('-')}-{hashlib.sha256(name.encode()).hexdigest()[:16]}"


def _fingerprint(version: dict) -> str:
    artifacts = {"manifest": version["manifest"], "modules": version["modules"]}
    return hashlib.sha256(json.dumps(artifacts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


async def _put(client: httpx.AsyncClient, url: str, body: dict, token: str) -> dict:
    r = await client.put(url, json=body, headers={"Authorization": f"Bearer {token}", "If-None-Match": "*"})
    if r.status_code == 412:  # already exists (idempotent re-publish of the same version)
        g = await client.get(url, headers={"Authorization": f"Bearer {token}"})
        if g.status_code == 200:
            return g.json() | {"_etag": g.headers.get("etag")}
    if r.status_code not in (200, 201, 202):
        raise PublishError(f"PUT {url.split('/providers/')[-1]} -> HTTP {r.status_code}: {r.text[:400]}")
    data = r.json() if r.content else {}
    return data | {"_etag": r.headers.get("etag")}


async def publish(tenant: dict, agent: dict, version: dict) -> dict:
    from app.azure_auth import arm_token

    account = tenant.get("agent_controls_resource_id") or settings.agent_controls_resource_id
    if not account:
        raise PublishError("AGENT_CONTROLS_RESOURCE_ID is not configured")
    base = f"https://management.azure.com{account}"
    api = f"api-version={settings.arm_api_version}"
    token = await arm_token()
    n = version["version"]
    digest = _fingerprint(version)
    rego_names = []
    async with httpx.AsyncClient(timeout=60) as client:
        for mod, src in version["modules"].items():
            rname = _name(tenant["id"], agent["id"], mod, f"v{n}", digest)
            await _put(client, f"{base}/raiRegos/{rname}?{api}", {"properties": {"encoding": "None", "rego": src}},
                       token)
            rego_names.append(rname)
        pname = _name(tenant["id"], agent["id"], f"v{n}", digest)
        res = await _put(client, f"{base}/raiPolicies/{pname}?{api}", {"properties": {
            "format": "ACS", "acs": version["manifest"], "acsRegos": [{"regoName": r} for r in rego_names]}}, token)
    arm_id = f"{account}/raiPolicies/{pname}"
    return {"policy_name": pname, "policy_id": arm_id, "rego_names": rego_names, "etag": res.get("_etag"),
            "arm_id": arm_id, "published_at": time.time(),
            "provisioning_state": (res.get("properties") or {}).get("provisioningState")}


def preview_payloads(tenant: dict, agent: dict, version: dict) -> dict:
    """The exact ARM bodies that publish() would send (shown in the UI)."""
    n = version["version"]
    digest = _fingerprint(version)
    regos = {_name(tenant["id"], agent["id"], m, f"v{n}", digest): {"properties": {"encoding": "None", "rego": s}}
             for m, s in version["modules"].items()}
    pol = {"properties": {"format": "ACS", "acs": version["manifest"],
                          "acsRegos": [{"regoName": r} for r in regos]}}
    return {"raiRegos": regos, "raiPolicies": {_name(tenant["id"], agent["id"], f"v{n}", digest): pol},
            "api_version": settings.arm_api_version, "json_bytes": len(json.dumps(pol))}
