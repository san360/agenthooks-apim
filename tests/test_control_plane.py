"""Tests for the control plane: policy validation, the MCP tool server guard, APIM routing and the
gateway decision feed. Hosted evaluation itself runs in Agent Controls and APIM (see scripts/smoke.py)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.hooks.points import POINTS, validate_manifest
from app.store import apim_sync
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
