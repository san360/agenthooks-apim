"""Tests for the control plane: policy validation, the MCP tool server guard, APIM routing and the
gateway decision feed. Hosted evaluation itself runs in Agent Controls and APIM (see scripts/smoke.py)."""

from __future__ import annotations

import json
import asyncio
import copy

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.hooks.points import POINTS, validate_manifest
from app.store import apim_sync, publisher
from app.store.store import list_templates, load_template

SECRET = "test-secret"
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    # The MCP session manager starts once per process, so the app runs once for the module.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "apim_shared_secret", SECRET)
        mp.setattr(settings, "admin_key", "admin")
        mp.setattr(settings, "bootstrap_on_startup", False)
        mp.setattr(settings, "deployed_app_url", "")
        mp.setattr(settings, "storage_account_url", "")
        mp.setattr(settings, "data_dir", tmp_path_factory.mktemp("data"))
        from app.main import app

        with TestClient(app) as c:
            yield c


@pytest.mark.parametrize("name", [t["name"] for t in list_templates()])
def test_templates_are_valid(name):
    t = load_template(name)
    assert validate_manifest(t["manifest"], t["modules"]) == []


def test_validator_rejects_points_the_gateway_cannot_enforce():
    t = load_template("support-guard")
    m = json.loads(json.dumps(t["manifest"]))
    m["intervention_points"]["pre_model_call"] = m["intervention_points"]["input"]
    m["intervention_points"]["input"]["policy_target"] = "$snap.output"
    problems = validate_manifest(m, t["modules"])
    assert any("pre_model_call" in p and "not enforced" in p for p in problems)
    assert any(p.startswith("input: policy_target") for p in problems)


def test_validator_rejects_query_without_module():
    t = load_template("support-guard")
    problems = validate_manifest(t["manifest"], {"x.rego": "package other.pkg\n"})
    assert any("does not match any module package" in p for p in problems)


def test_routing_only_includes_published_active_versions():
    tenant = {"id": "t1", "agents": [
        {"id": "a1", "active_version": 2, "versions": [{"version": 1, "hosted": {"policy_name": "old"}},
                                                       {"version": 2, "hosted": {"policy_name": "new"}}]},
        {"id": "a2", "active_version": 1, "versions": [{"version": 1}]},
    ]}
    route = apim_sync.routing(tenant)
    assert set(route) == {"a1"}
    assert route["a1"]["p"] == "new" and route["a1"]["v"] == 2
    assert apim_sync.decode(apim_sync.encode(route)) == route
    assert apim_sync.decode("e30=") == {}


def test_gateway_state_compares_desired_with_observed_named_value():
    desired = {"a1": {"p": "new", "v": 2, "f": "t1-a1"}}
    assert apim_sync.gateway_state("a1", desired, None) == "unknown"
    assert apim_sync.gateway_state("a1", desired, {}) == "not_routed"
    assert apim_sync.gateway_state("a1", desired, {"a1": {"p": "new", "v": 2, "f": "t1-a1"}}) == "routed"
    assert apim_sync.gateway_state("a1", desired, {"a1": {"p": "old", "v": 1, "f": "t1-a1"}}) == "differs"
    assert apim_sync.gateway_state("a2", desired, {"a2": {"p": "x", "v": 1, "f": "t1-a2"}}) == "differs"


def test_coverage_reports_unknown_when_apim_is_not_read(client, monkeypatch):
    monkeypatch.setattr(settings, "apim_resource_id", "")
    rows = client.get("/api/coverage", headers={"x-admin-key": "admin"}).json()
    assert rows and all(r["gateway"] == "unknown" and r["gateway_route"] is None for r in rows)
    assert all("live" not in r and isinstance(r["desired"], bool) for r in rows)


def _rpc(method, params=None):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def test_mcp_server_requires_apim_secret(client):
    r = client.post("/mcp/", headers=MCP_HEADERS, json=_rpc("tools/list"))
    assert r.status_code == 401
    r = client.post("/mcp/", headers={**MCP_HEADERS, "x-apim-secret": "wrong"}, json=_rpc("tools/list"))
    assert r.status_code == 401


def test_mcp_server_lists_and_calls_tools(client):
    h = {**MCP_HEADERS, "x-apim-secret": SECRET}
    r = client.post("/mcp/", headers=h, json=_rpc("tools/list"))
    assert r.status_code == 200
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert {"lookup_order", "refund_order", "send_email", "fetch_document", "transfer_funds"} <= names

    r = client.post("/mcp/", headers=h, json=_rpc("tools/call", {"name": "lookup_order",
                                                                 "arguments": {"order_id": "1001"}}))
    res = r.json()["result"]
    assert not res.get("isError")
    assert "1001" in res["content"][0]["text"]

    r = client.post("/mcp/", headers=h, json=_rpc("tools/call", {"name": "lookup_order",
                                                                 "arguments": {"order_id": "9999"}}))
    res = r.json()["result"]
    assert res["isError"] is True
    assert "9999" in res["content"][0]["text"] or "not found" in res["content"][0]["text"].lower()


def test_decision_feed_accepts_only_apim(client):
    rec = {"point": "input", "decision": "deny", "reason": "jailbreak", "tenant": "t1", "agent": "a1"}
    assert client.post("/api/gateway/decisions", json=[rec]).status_code == 401
    r = client.post("/api/gateway/decisions", headers={"x-apim-secret": SECRET}, json=[rec])
    assert r.status_code == 200 and r.json()["accepted"] == 1
    assert client.get("/api/gateway/decisions").status_code == 401
    rows = client.get("/api/gateway/decisions", headers={"x-admin-key": "admin"}, params={"tenant": "t1"}).json()
    assert rows and rows[0]["decision"] == "deny"


def test_config_lists_the_four_points(client):
    cfg = client.get("/api/config").json()
    assert [p["id"] for p in cfg["points"]] == POINTS
    assert set(cfg["not_covered"]) == {"agent_startup", "pre_model_call", "post_model_call", "agent_shutdown"}


@pytest.fixture
def hosted_arm(monkeypatch):
    from app import azure_auth
    from app.store.store import store

    account = "/subscriptions/test/resourceGroups/demo/providers/Microsoft.CognitiveServices/accounts/safety"
    monkeypatch.setattr(settings, "agent_controls_resource_id", account)
    tenant = store.tenant("contoso-retail")
    agent = store.agent(tenant["id"], "support-agent")
    version = agent["versions"][0]
    payloads = publisher.preview_payloads(tenant, agent, version)
    name = next(iter(payloads["raiPolicies"]))
    rname = next(iter(payloads["raiRegos"]))
    policy = {"name": name, "id": f"{account}/raiPolicies/{name}", **payloads["raiPolicies"][name]}
    rego = {"name": rname, "id": f"{account}/raiRegos/{rname}", **payloads["raiRegos"][rname]}
    data = {"policy": policy, "rego": rego, "requests": [], "foreign_page": False,
            "failure": False, "tenant": tenant, "agent": agent, "version": version}

    async def token():
        return "test-token"

    def respond(request):
        data["requests"].append(request)
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer test-token"
        if data["failure"]:
            return httpx.Response(403, text="Access denied")
        kind = request.url.path.rsplit("/", 1)[-1]
        if kind == "raiPolicies":
            return httpx.Response(200, json={"value": [
                data["policy"], {"name": "another-tenant-policy", "id": "foreign", "properties": {}}
            ]})
        if kind == "raiRegos":
            if request.url.params.get("$skiptoken"):
                return httpx.Response(200, json={"value": [data["rego"]]})
            link = ("https://untrusted.example/raiRegos" if data["foreign_page"] else
                    f"https://management.azure.com{account}/raiRegos?api-version={settings.arm_api_version}&$skiptoken=next")
            return httpx.Response(200, json={"value": [], "nextLink": link})
        if kind == name:
            response = httpx.Response(200, json=data["policy"])
            data["policy_body"] = response.text
            return response
        if kind == rname:
            if data.get("missing_rego"):
                return httpx.Response(404, text="Rego not found")
            response = httpx.Response(200, json=data["rego"])
            data["rego_body"] = response.text
            return response
        return httpx.Response(404, text="not found")

    original = httpx.AsyncClient
    monkeypatch.setattr(azure_auth, "arm_token", token)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    return data


def test_hosted_listing_scopes_to_agent_and_follows_rego_pages(client, hosted_arm):
    h = {"x-admin-key": "admin"}
    path = "/api/tenants/contoso-retail/agents/support-agent/hosted-policies"
    assert client.get(path).status_code == 401
    before = copy.deepcopy(hosted_arm["agent"])
    result = client.get(path, headers=h)
    assert result.status_code == 200
    policies = result.json()["policies"]
    assert [p["policy_name"] for p in policies] == [hosted_arm["policy"]["name"]]
    assert policies[0]["regos"] == [{"name": hosted_arm["rego"]["name"],
                                    "id": hosted_arm["rego"]["id"], "available": True, "associated": True}]
    assert len(hosted_arm["requests"]) == 3
    assert hosted_arm["agent"] == before
    assert client.get(path.replace("support-agent", "treasury-agent"), headers=h).status_code == 404


def test_hosted_import_returns_unsaved_artifacts_and_rejects_cross_agent(client, hosted_arm):
    from app.store.store import store

    h = {"x-admin-key": "admin"}
    path = "/api/tenants/contoso-retail/agents/support-agent/hosted-policies"
    name = hosted_arm["policy"]["name"]
    before = copy.deepcopy(store.state)
    assert client.get(f"{path}/{name}").status_code == 401
    response = client.get(f"{path}/{name}", headers=h)
    assert response.status_code == 200
    draft = response.json()
    assert draft["manifest"] == hosted_arm["version"]["manifest"]
    assert draft["modules"] == hosted_arm["version"]["modules"]
    assert response.headers["cache-control"] == "no-store"
    assert draft["raw"] == {"policy": hosted_arm["policy_body"],
                            "regos": [{"name": hosted_arm["rego"]["name"], "body": hosted_arm["rego_body"]}],
                            "warnings": []}
    assert draft["source"]["policy_id"] == hosted_arm["policy"]["id"]
    assert draft["source"]["rego_ids"] == [hosted_arm["rego"]["id"]]
    assert store.state == before
    assert client.get(f"{path}/another-tenant-policy", headers=h).status_code == 404
    other = f"/api/tenants/fabrikam-finance/agents/treasury-agent/hosted-policies/{name}"
    assert client.get(other, headers=h).status_code == 404
    assert len(hosted_arm["requests"]) == 2  # rejected before making any ARM requests


def test_hosted_raw_view_is_read_only_scoped_and_preserves_complete_responses(client, hosted_arm):
    from app.store.store import store

    hosted_arm["policy"]["systemData"] = {"createdBy": "synthetic", "createdAt": "2026-01-01T00:00:00Z",
                                          "largeCounter": 9007199254740993}
    hosted_arm["rego"]["etag"] = 'W/"synthetic"'
    name = hosted_arm["policy"]["name"]
    path = f"/api/tenants/contoso-retail/agents/support-agent/hosted-policies/{name}/raw"
    before = copy.deepcopy(store.state)
    assert client.get(path).status_code == 401
    response = client.get(path, headers={"x-admin-key": "admin"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"policy": hosted_arm["policy_body"],
                               "regos": [{"name": hosted_arm["rego"]["name"], "body": hosted_arm["rego_body"]}],
                               "warnings": []}
    assert json.loads(response.json()["policy"]) == hosted_arm["policy"]
    assert "9007199254740993" in response.json()["policy"]
    assert store.state == before
    other = f"/api/tenants/fabrikam-finance/agents/treasury-agent/hosted-policies/{name}/raw"
    assert client.get(other, headers={"x-admin-key": "admin"}).status_code == 404
    assert len(hosted_arm["requests"]) == 2


@pytest.mark.parametrize("change", ["foreign-rego", "encoding", "missing-rego", "non-acs",
                                   "invalid-references", "invalid-properties"])
def test_hosted_raw_view_preserves_policy_when_import_is_not_possible(client, hosted_arm, change):
    props = hosted_arm["policy"]["properties"]
    if change == "foreign-rego":
        props["acsRegos"] = [{"regoName": "another-agent-rego"}]
    elif change == "encoding":
        hosted_arm["rego"]["properties"]["encoding"] = "Base64"
    elif change == "missing-rego":
        hosted_arm["missing_rego"] = True
    elif change == "non-acs":
        props["format"] = "ContentFilters"
    elif change == "invalid-references":
        props["acsRegos"] = "not-a-list"
    else:
        hosted_arm["policy"]["properties"] = "not-an-object"
    name = hosted_arm["policy"]["name"]
    path = f"/api/tenants/contoso-retail/agents/support-agent/hosted-policies/{name}/raw"
    response = client.get(path, headers={"x-admin-key": "admin"})
    assert response.status_code == 200
    raw = response.json()
    assert raw["policy"] == hosted_arm["policy_body"]
    assert json.loads(raw["policy"]) == hosted_arm["policy"]
    if change in {"foreign-rego", "missing-rego", "invalid-references", "invalid-properties"}:
        assert raw["regos"] == []
        assert raw["warnings"]
    else:
        assert raw["regos"] == [{"name": hosted_arm["rego"]["name"], "body": hosted_arm["rego_body"]}]
        assert raw["warnings"] == []
    if change in {"foreign-rego", "invalid-references", "invalid-properties"}:
        assert len(hosted_arm["requests"]) == 1
    if change in {"invalid-references", "invalid-properties"}:
        listing = client.get(path.rsplit("/", 2)[0], headers={"x-admin-key": "admin"})
        assert listing.status_code == 200
        assert listing.json()["policies"][0]["reference_error"]


@pytest.mark.parametrize("change", ["foreign-rego", "encoding", "missing-rego", "non-acs",
                                   "invalid-properties", "arm-denied"])
def test_hosted_import_reports_unusable_resources(client, hosted_arm, change):
    props = hosted_arm["policy"]["properties"]
    if change == "foreign-rego":
        props["acsRegos"] = [{"regoName": "another-agent-rego"}]
    elif change == "encoding":
        hosted_arm["rego"]["properties"]["encoding"] = "Base64"
    elif change == "missing-rego":
        hosted_arm["missing_rego"] = True
    elif change == "non-acs":
        props["format"] = "ContentFilters"
    elif change == "invalid-properties":
        hosted_arm["policy"]["properties"] = "not-an-object"
    else:
        hosted_arm["failure"] = True
    path = f"/api/tenants/contoso-retail/agents/support-agent/hosted-policies/{hosted_arm['policy']['name']}"
    response = client.get(path, headers={"x-admin-key": "admin"})
    assert response.status_code == 502
    assert response.json()["detail"]
    if change == "foreign-rego":
        assert len(hosted_arm["requests"]) == 1


def test_hosted_list_rejects_untrusted_pagination(client, hosted_arm):
    hosted_arm["foreign_page"] = True
    with pytest.raises(publisher.PublishError, match="out-of-scope"):
        asyncio.run(publisher.list_hosted(hosted_arm["tenant"], hosted_arm["agent"]))
    assert len(hosted_arm["requests"]) == 2


def test_fetched_artifacts_save_as_draft_without_activation(client, hosted_arm):
    from app.store.store import store

    # Keep this mutation isolated from other tests and from the module fixture's persisted file.
    before = copy.deepcopy(store.state)
    path = "/api/tenants/contoso-retail/agents/support-agent"
    h = {"x-admin-key": "admin"}
    try:
        draft = client.get(f"{path}/hosted-policies/{hosted_arm['policy']['name']}", headers=h).json()
        response = client.post(f"{path}/versions", headers=h, json=draft)
        assert response.status_code == 200
        saved = response.json()
        assert saved["status"] == "draft" and saved["hosted"] is None
        assert saved["version"] > hosted_arm["version"]["version"]
        assert store.agent("contoso-retail", "support-agent")["active_version"] == before["tenants"][0]["agents"][0]["active_version"]
        assert len(hosted_arm["requests"]) == 2
    finally:
        store.state = before


def test_publish_receipt_and_draft_do_not_update_apim(client, monkeypatch):
    from app.store.store import store

    path = "/api/tenants/contoso-retail/agents/support-agent"
    h = {"x-admin-key": "admin"}
    before = copy.deepcopy(store.state)
    published = []

    async def publish(t, a, v):
        published.append(v["version"])
        return {"policy_name": "published-test", "policy_id": "/account/raiPolicies/published-test",
                "rego_ids": ["/account/raiRegos/test"], "version": v["version"]}

    async def no_push(t):
        pytest.fail("Publishing an inactive draft must not update APIM")

    monkeypatch.setattr(publisher, "publish", publish)
    monkeypatch.setattr(apim_sync, "push", no_push)
    try:
        draft = client.post(f"{path}/versions", headers=h, json=load_template("support-guard")).json()
        response = client.post(f"{path}/versions/{draft['version']}/publish", headers=h)
        assert response.status_code == 200
        receipt = response.json()
        assert receipt["version"] == draft["version"]
        assert receipt["policy_id"] and receipt["rego_ids"]
        assert receipt["apim"] == {"synced": False, "reason": "not the active version"}
        assert published == [draft["version"]]
        assert store.agent("contoso-retail", "support-agent")["active_version"] == before["tenants"][0]["agents"][0]["active_version"]
    finally:
        store.state = before


@pytest.mark.parametrize("apim_fails", [False, True])
def test_only_explicit_activation_updates_agent_mapping(client, monkeypatch, apim_fails):
    from app.store.store import store

    before = copy.deepcopy(store.state)
    h = {"x-admin-key": "admin"}
    path = "/api/tenants/contoso-retail/agents/support-agent"
    events = []

    async def publish(t, a, v):
        events.append("publish")
        return {"policy_name": "test-activation", "policy_id": "/account/raiPolicies/test-activation",
                "rego_ids": ["/account/raiRegos/test"], "version": v["version"]}

    async def push(t):
        events.append("apim")
        assert store.agent(t["id"], "support-agent")["active_version"] == draft["version"]
        if apim_fails:
            raise apim_sync.SyncError("test APIM unavailable")
        return {"synced": True, "changed": True, "named_value": apim_sync.named_value(t["id"])}

    monkeypatch.setattr(publisher, "publish", publish)
    monkeypatch.setattr(apim_sync, "push", push)
    try:
        draft = client.post(f"{path}/versions", headers=h, json=load_template("support-guard")).json()
        assert events == []
        response = client.post(f"{path}/versions/{draft['version']}/activate", headers=h)
        assert response.status_code == 200
        receipt = response.json()
        assert receipt["version"] == draft["version"]
        assert receipt["hosted"]["policy_id"] and receipt["hosted"]["rego_ids"]
        assert receipt["apim"]["synced"] is not apim_fails
        if apim_fails:
            assert receipt["apim"]["error"] == "test APIM unavailable"
        assert events == ["publish", "apim"]
    finally:
        store.state = before


def test_monitoring_history_requires_admin_and_valid_filters(client):
    assert client.get("/api/monitoring/history").status_code == 401
    h = {"x-admin-key": "admin"}
    assert client.get("/api/monitoring/history?window=90d", headers=h).status_code == 400
    assert client.get('/api/monitoring/history?tenant=x"or', headers=h).status_code == 400
    assert client.get("/api/monitoring/trace/not-a-trace-id", headers=h).status_code == 400


def test_monitoring_history_never_falls_back_to_memory_feed(client, monkeypatch):
    from app import gateway_feed

    monkeypatch.setattr(settings, "appinsights_app_id", "")
    gateway_feed.add([{"tenant": "contoso-retail", "agent": "support-agent", "point": "input", "decision": "allow"}])
    h = {"x-admin-key": "admin"}
    r = client.get("/api/monitoring/history", headers=h)
    assert r.status_code == 503
    assert r.json() == {"status": "error", "source": "application_insights",
                        "error": {"code": "not_configured", "message": r.json()["error"]["message"]}}
    assert client.get("/api/monitoring/trace/" + "0" * 32, headers=h).status_code == 503
    assert client.get("/api/config").json()["appinsights_history"] is False


@pytest.mark.parametrize("fails", [False, True])
def test_reconcile_logs_counts_not_free_text(client, monkeypatch, caplog, fails):
    from app import main

    canary = "sensitivecanary Azure said: secret-response-body"

    async def reconcile(_store):
        if fails:
            raise RuntimeError(canary)
        return {"foundry": [], "published": [], "apim": ["agent-policies-t1"], "errors": [f"apim t1: {canary}"]}

    monkeypatch.setattr(apim_sync, "reconcile", reconcile)
    with caplog.at_level("INFO", logger="agenthooks"):
        asyncio.run(main._reconcile_once())
    assert "sensitivecanary" not in caplog.text and "secret-response-body" not in caplog.text
    assert "reconcile" in caplog.text
    # The full error stays available to admins through /api/apim/routing (admin-protected).
    assert any("sensitivecanary" in e for e in main._last_reconcile["errors"])
