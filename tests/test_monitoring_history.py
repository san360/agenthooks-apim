"""Durable Monitoring history (Application Insights): filters, redaction, correlation and failure states.

The Application Insights API is replaced with an httpx MockTransport; nothing calls Azure.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app import azure_auth, monitoring_history as mh
from app.config import settings

ROOT = Path(__file__).resolve().parents[1]
OP = "0123456789abcdef0123456789abcdef"
REQ = "aaaaaaaaaaaaaaaa"


def now(minutes_ago: float = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def table(rows: list[dict], error: dict | None = None) -> dict:
    cols = list(rows[0]) if rows else ["timestamp"]
    body = {"tables": [{"name": "PrimaryResult", "columns": [{"name": c, "type": "string"} for c in cols],
                        "rows": [[r.get(c) for c in cols] for r in rows]}]}
    if error:
        body["error"] = error
    return body


def decision_row(**kw) -> dict:
    row = {"timestamp": now(), "operation_Id": OP, "point": "pre_tool_call", "decision": "deny",
           "reason": "tool_not_allowed", "tenant": "contoso-retail", "agent": "support-agent",
           "policy": "contoso-support-v2", "version": "2", "latency_ms": 41.26, "tool": "lookup_order",
           "api": "mcp", "request_id": "11111111-2222-3333-4444-555555555555", "req_id": REQ,
           "req_api": "mcp", "req_op": "mcp-post", "req_code": "200", "req_ms": 120.0, "trace_requests": 2}
    row.update(kw)
    return row


@pytest.fixture
def appi(monkeypatch):
    """Fake Application Insights API. Responses are chosen per query kind (rows / summary / trace)."""
    state = {"rows": table([decision_row()]),
             "summary": table([{"rec": "count", "point": "pre_tool_call", "decision": "deny", "n": 1, "linked": 1,
                                "newest": now(), "p50": None, "p95": None}]),
             "trace": table([]), "status": {}, "queries": [], "raise": None}

    async def token(scope):
        assert scope == mh.SCOPE
        return "appi-token"

    def kind(q: str) -> str:
        return "trace" if q.startswith("let op") else ("rows" if "| top " in q else "summary")

    def respond(request: httpx.Request):
        assert request.headers["authorization"] == "Bearer appi-token"
        assert request.url.host == "api.applicationinsights.io"
        q = json.loads(request.content)["query"]
        k = kind(q)
        state["queries"].append(q)
        if state["raise"]:
            raise state["raise"]
        status = state["status"].get(k, 200)
        return httpx.Response(status, json=state[k] if status == 200 else {"error": {"message": "x"}})

    original = httpx.AsyncClient
    monkeypatch.setattr(settings, "appinsights_app_id", "test-app")
    monkeypatch.setattr(settings, "agent_controls_endpoint", "https://acs.example.test/")
    monkeypatch.setattr(settings, "foundry_project_endpoint", "https://foundry.example.test/api/projects/p")
    monkeypatch.setattr(azure_auth, "token", token)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    return state


def run(coro):
    return asyncio.run(coro)


def filters(**kw):
    base = {"window": "24h", "tenant": None, "agent": None, "point": None, "decision": None, "limit": 200}
    base.update(kw)
    return mh.validate_filters(**base)


@pytest.mark.parametrize("kw", [
    {"window": "90d"}, {"tenant": 'x" or 1==1'}, {"agent": "a|take 1"}, {"tenant": "UPPER"},
    {"point": "anything"}, {"decision": "maybe"},
])
def test_filters_reject_values_outside_allowlist(kw):
    with pytest.raises(ValueError):
        filters(**kw)


def test_filters_clamp_limit_and_appear_only_as_literals():
    f = filters(tenant="contoso-retail", point="input", limit=99999)
    assert f["limit"] == mh.MAX_LIMIT
    q = mh.rows_kql(f)
    assert 'tenant == "contoso-retail"' in q and 'point == "input"' in q and f"top {mh.MAX_LIMIT + 1}" in q
    assert "message" not in q.split("| extend j = parse_json(message)")[1]  # message is parsed, never projected


def test_rows_are_reduced_to_allowlisted_metadata(appi):
    appi["rows"] = table([decision_row(
        reason="Customer said: my card 4111 1111 1111 1111 was stolen", message="raw content", client_IP="203.0.113.9",
        customDimensions={"Request-Body": "secret"}, tool="bad tool; drop", version="x")])
    res = run(mh.history(filters()))
    row = res["rows"][0]
    assert row["reason"] == "redacted" and row["tool"] is None and row["version"] is None
    dumped = json.dumps(res)
    for leaked in ("raw content", "203.0.113.9", "4111", "secret", "Customer said"):
        assert leaked not in dumped
    assert set(row) == {"time", "tenant", "agent", "api", "point", "tool", "decision", "reason", "policy", "version",
                        "latency_ms", "request_id", "operation_id", "correlation", "gateway_request",
                        "gateway_requests_in_trace"}


def test_correlation_is_exact_only_with_an_observed_parent_request(appi):
    appi["rows"] = table([decision_row(), decision_row(req_id=None, req_api=None, req_op=None, req_code=None,
                                                       req_ms=None, trace_requests=0)])
    rows = run(mh.history(filters()))["rows"]
    assert rows[0]["correlation"] == "exact" and rows[0]["gateway_request"]["result_code"] == 200
    assert rows[1]["correlation"] == "unlinked" and rows[1]["gateway_request"] is None


def test_status_ok_empty_stale_and_truncated(appi):
    assert run(mh.history(filters()))["status"] == "ok"
    appi["rows"], appi["summary"] = table([]), table([])
    res = run(mh.history(filters()))
    assert res["status"] == "empty" and res["rows"] == [] and not res["stale"]
    old = now(minutes_ago=120)
    appi["rows"] = table([decision_row(timestamp=old)] * 3)
    appi["summary"] = table([{"rec": "count", "point": "input", "decision": "allow", "n": 3, "linked": 3,
                              "newest": old, "p50": None, "p95": None}])
    res = run(mh.history(filters(limit=2)))
    assert res["stale"] and res["truncated"] and len(res["rows"]) == 2 and res["summary"]["total"] == 3


def test_partial_when_one_query_fails_or_results_are_incomplete(appi):
    appi["status"] = {"summary": 429}
    res = run(mh.history(filters()))
    assert res["status"] == "partial" and res["summary"] is None and res["rows"]
    assert res["errors"] == [{"part": "summary", **mh.HistoryError("throttled").to_dict()}]
    appi["status"] = {}
    appi["rows"] = table([decision_row()], error={"code": "PartialError", "message": "internal detail"})
    res = run(mh.history(filters()))
    assert res["status"] == "partial" and "internal detail" not in json.dumps(res)


@pytest.mark.parametrize("status,code", [(401, "forbidden"), (403, "forbidden"), (429, "throttled"),
                                         (400, "query_rejected"), (500, "unavailable")])
def test_http_failures_map_to_error_codes(appi, status, code):
    appi["status"] = {"rows": status, "summary": status}
    with pytest.raises(mh.HistoryError) as exc:
        run(mh.history(filters()))
    assert exc.value.code == code


def test_timeout_and_missing_configuration(appi, monkeypatch):
    appi["raise"] = httpx.ReadTimeout("slow")
    with pytest.raises(mh.HistoryError) as exc:
        run(mh.history(filters()))
    assert exc.value.code == "timeout"
    monkeypatch.setattr(settings, "appinsights_app_id", "")
    with pytest.raises(mh.HistoryError) as exc:
        run(mh.history(filters()))
    assert exc.value.code == "not_configured"


def test_trace_classifies_services_without_hosts_and_links_by_parent(appi):
    appi["trace"] = table([
        {"timestamp": now(3), "rec": "gateway_request", "id": REQ, "parent": "", "api": "agents",
         "operation": "invoke", "tenant": "contoso-retail", "result": "200", "duration_ms": 900.0, "target": None},
        {"timestamp": now(3), "rec": "gateway_call", "id": "b" * 16, "parent": REQ, "target": "acs.example.test",
         "result": "200", "duration_ms": 40.0},
        {"timestamp": now(3), "rec": "gateway_call", "id": "c" * 16, "parent": REQ,
         "target": "foundry.example.test:443", "result": "200", "duration_ms": 700.0},
        {"timestamp": now(3), "rec": "gateway_call", "id": "d" * 16, "parent": REQ,
         "target": "private-host.internal.example", "result": "200", "duration_ms": 5.0},
        {"timestamp": now(3), "rec": "gateway_call", "id": "e" * 16, "parent": REQ,
         "target": "https://foundry.example.test/api/projects/p", "result": "200", "duration_ms": 9.0},
        {"timestamp": now(3), "rec": "decision", "parent": REQ, "operation_Id": OP, "point": "input",
         "decision": "allow", "reason": "", "message": "user text", "latency_ms": 30.0},
        {"timestamp": now(3), "rec": "decision", "parent": "ffffffffffffffff", "operation_Id": OP, "point": "output",
         "decision": "allow", "reason": "ok", "latency_ms": 20.0},
    ])
    t = run(mh.trace(OP))
    assert [c["service"] for c in t["gateway_calls"]] == ["agent-controls", "foundry", "other", "foundry"]
    assert [d["correlation"] for d in t["decisions"]] == ["exact", "unlinked"]
    dumped = json.dumps(t)
    assert "example.test" not in dumped and "private-host" not in dumped and "user text" not in dumped


def test_apim_trace_and_diagnostic_are_metadata_only():
    xml = (ROOT / "infra/policies/moderate.xml").read_text()
    trace = re.search(r'<trace source="agent-controls".*?</trace>', xml, re.S).group(0)
    assert 'rec.Remove("message")' in trace and '"redacted"' in trace
    bicep = (ROOT / "infra/modules/apim.bicep").read_text()
    diag = bicep[bicep.index("resource diag"):]
    assert "logClientIp: false" in diag and "'subscription-key'" in diag and "bytes: 0" in diag
