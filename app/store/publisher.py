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
from urllib.parse import quote, urlsplit

import httpx

from app.config import settings


class PublishError(Exception):
    pass


def _account(tenant: dict) -> str:
    account = tenant.get("agent_controls_resource_id") or settings.agent_controls_resource_id
    if not account:
        raise PublishError("AGENT_CONTROLS_RESOURCE_ID is not configured")
    return account.rstrip("/")


def _resources(tenant: dict, agent: dict) -> dict:
    """Only resources belonging to this agent's saved versions are eligible for fetch."""
    resources = {}
    account = _account(tenant)
    for version in agent["versions"]:
        payloads = preview_payloads(tenant, agent, version)
        name = next(iter(payloads["raiPolicies"]))
        regos = dict(zip(payloads["raiRegos"], version["modules"]))
        resources[name] = {"version": version["version"], "modules": regos}
        hosted = version.get("hosted") or {}
        # Older stores may record names produced by an earlier publisher.
        old = hosted.get("policy_name")
        if old and hosted.get("policy_id") == f"{account}/raiPolicies/{old}":
            names = hosted.get("rego_names") or []
            if len(names) == len(version["modules"]):
                resources[old] = {"version": version["version"],
                                  "modules": dict(zip(names, version["modules"]))}
    return resources


def _hosted_scope(tenant: dict, agent: dict, name: str) -> dict:
    resources = _resources(tenant, agent)
    if name not in resources:
        raise KeyError("hosted policy is not associated with this agent's saved versions")
    return resources[name]


async def _get_response(client: httpx.AsyncClient, url: str, token: str) -> tuple[dict, str]:
    response = await client.get(url, headers={"Authorization": f"Bearer {token}"})
    if response.status_code != 200:
        raise PublishError(f"Fetch from Agent Controls failed: HTTP {response.status_code}: {response.text[:400]}")
    try:
        data = response.json()
    except ValueError as exc:
        raise PublishError("Agent Controls returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise PublishError("Agent Controls returned an invalid resource")
    return data, response.text


async def _get(client: httpx.AsyncClient, url: str, token: str) -> dict:
    data, _ = await _get_response(client, url, token)
    return data


async def _list(client: httpx.AsyncClient, account: str, kind: str, token: str) -> list[dict]:
    base = f"https://management.azure.com{account}/{kind}"
    url = f"{base}?api-version={settings.arm_api_version}"
    out, seen = [], set()
    while url:
        parsed = urlsplit(url)
        expected = urlsplit(base)
        # ARM supplies nextLink, but never send a bearer token outside this account/collection.
        if (parsed.scheme, parsed.netloc, parsed.path) != (expected.scheme, expected.netloc, expected.path):
            raise PublishError("Agent Controls returned an out-of-scope pagination link")
        if url in seen:
            raise PublishError("Agent Controls returned a repeated pagination link")
        seen.add(url)
        data = await _get(client, url, token)
        if not isinstance(data.get("value"), list) or not all(isinstance(r, dict) for r in data["value"]):
            raise PublishError("Agent Controls returned an invalid resource list")
        out.extend(data["value"])
        url = data.get("nextLink")
        if url is not None and not isinstance(url, str):
            raise PublishError("Agent Controls returned an invalid pagination link")
    return out


async def list_hosted(tenant: dict, agent: dict) -> dict:
    """Read ARM inventory without changing the saved versions or the gateway."""
    from app.azure_auth import arm_token

    account, allowed = _account(tenant), _resources(tenant, agent)
    token = await arm_token()
    async with httpx.AsyncClient(timeout=60) as client:
        policies = await _list(client, account, "raiPolicies", token)
        regos = await _list(client, account, "raiRegos", token)
    rego_ids = {r.get("name"): r.get("id") for r in regos}
    items = []
    for policy in policies:
        name = policy.get("name")
        if name not in allowed:
            continue
        props = policy.get("properties")
        reference_error = None
        try:
            if not isinstance(props, dict):
                raise PublishError("Agent Controls returned invalid policy properties")
            refs = _rego_references(props)
        except PublishError as exc:
            reference_error = str(exc)
            props = props if isinstance(props, dict) else {}
            refs = []
        items.append({"policy_name": name, "policy_id": policy["id"],
                      "version": allowed[name]["version"], "format": props.get("format"),
                      "provisioning_state": props.get("provisioningState"),
                      "reference_error": reference_error,
                      "regos": [{"name": r, "id": rego_ids.get(r),
                                 "available": r in rego_ids,
                                 "associated": r in allowed[name]["modules"]} for r in refs]})
    return {"account_id": account, "api_version": settings.arm_api_version,
            "scope": "Resources associated with this agent's saved versions only; no cross-agent import.",
            "policies": sorted(items, key=lambda p: p["version"], reverse=True)}


def _rego_references(properties: dict) -> list[str]:
    refs = properties.get("acsRegos", [])
    if not isinstance(refs, list) or any(
        not isinstance(r, dict) or not isinstance(r.get("regoName"), str) for r in refs
    ):
        raise PublishError("Agent Controls returned invalid Rego references")
    return [r["regoName"] for r in refs]


async def fetch_hosted_raw(tenant: dict, agent: dict, name: str) -> dict:
    """Read the selected policy and associated Rego response bodies without importing them."""
    from app.azure_auth import arm_token

    allowed = _hosted_scope(tenant, agent, name)
    base = f"https://management.azure.com{_account(tenant)}"
    api = f"api-version={settings.arm_api_version}"
    token = await arm_token()
    warnings, regos, seen = [], [], set()
    async with httpx.AsyncClient(timeout=60) as client:
        policy, policy_body = await _get_response(client, f"{base}/raiPolicies/{quote(name, safe='')}?{api}", token)
        props = policy.get("properties")
        try:
            if not isinstance(props, dict):
                raise PublishError("Agent Controls returned invalid policy properties")
            refs = _rego_references(props)
        except PublishError as exc:
            warnings.append(str(exc))
            refs = []
        for rname in refs:
            if rname in seen:
                warnings.append(f"Duplicate Rego reference {rname}; fetched at most once")
                continue
            seen.add(rname)
            if rname not in allowed["modules"]:
                warnings.append(f"Rego {rname} is outside this saved version and was not fetched")
                continue
            try:
                _, rego_body = await _get_response(client, f"{base}/raiRegos/{quote(rname, safe='')}?{api}", token)
            except (PublishError, httpx.HTTPError) as exc:
                warnings.append(f"Rego {rname} could not be fetched: {type(exc).__name__}: {exc}")
                continue
            regos.append({"name": rname, "body": rego_body})
    return {"policy": policy_body, "regos": regos, "warnings": warnings}


async def fetch_hosted(tenant: dict, agent: dict, name: str) -> dict:
    """Fetch artifacts into an unsaved draft, preserving their original local module names."""
    from app.azure_auth import arm_token

    allowed = _hosted_scope(tenant, agent, name)
    account = _account(tenant)
    base = f"https://management.azure.com{account}"
    api = f"api-version={settings.arm_api_version}"
    token = await arm_token()
    async with httpx.AsyncClient(timeout=60) as client:
        policy, policy_body = await _get_response(client, f"{base}/raiPolicies/{quote(name, safe='')}?{api}", token)
        props = policy.get("properties")
        if not isinstance(props, dict) or props.get("format") != "ACS" or not isinstance(props.get("acs"), dict):
            raise PublishError("Only ACS policies can be imported into this editor")
        refs = _rego_references(props)
        if not refs:
            raise PublishError("The hosted policy has no Rego references")
        modules, rego_ids, raw_regos = {}, [], []
        for rname in refs:
            if rname not in allowed["modules"]:
                raise PublishError("The hosted policy references a Rego outside this saved version")
            rego, rego_body = await _get_response(client, f"{base}/raiRegos/{quote(rname, safe='')}?{api}", token)
            rp = rego.get("properties")
            if not isinstance(rp, dict) or rp.get("encoding") != "None" or not isinstance(rp.get("rego"), str):
                raise PublishError("Only unencoded Rego text can be imported into this editor")
            module = allowed["modules"][rname]
            if module in modules:
                raise PublishError("The hosted policy contains duplicate Rego references")
            modules[module] = rp["rego"]
            rego_ids.append(f"{account}/raiRegos/{rname}")
            raw_regos.append({"name": rname, "body": rego_body})
    return {"manifest": props["acs"], "modules": modules,
            "raw": {"policy": policy_body, "regos": raw_regos, "warnings": []},
            "source": {"policy_name": name, "policy_id": f"{account}/raiPolicies/{name}",
                       "version": allowed["version"], "rego_ids": rego_ids,
                       "fetched_at": time.time()}}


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

    account = _account(tenant)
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
    return {"policy_name": pname, "policy_id": arm_id, "rego_names": rego_names,
            "rego_ids": [f"{account}/raiRegos/{name}" for name in rego_names],
            "version": n, "etag": res.get("_etag"),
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
