"""Durable Monitoring history: gateway decisions read back from Application Insights.

The app queries the Application Insights API with its managed identity (Reader on the
component). Queries are fixed templates owned by the server; callers only choose validated
filters. Results are reduced to an allowlist of metadata fields: no message text, content,
host names, URLs or raw attributes leave this module, even when older records contain them.

Correlation is reported only for links observed in the telemetry itself: a decision is
"exact" when it shares the W3C operation id with an APIM request AND its parent span id is that
request's id; a trace groups the APIM requests that share one operation id. Nothing is inferred
across separate traces. There is no fallback to the in-memory decision feed: failures are returned
as errors.
"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from app import azure_auth
from app.config import settings

API = "https://api.applicationinsights.io/v1/apps/{app_id}/query"
SCOPE = "https://api.applicationinsights.io/.default"

WINDOWS = {"1h": ("1h", "PT1H"), "24h": ("24h", "P1D"), "7d": ("7d", "P7D"), "30d": ("30d", "P30D")}
POINTS = ("input", "output", "pre_tool_call", "post_tool_call")
DECISIONS = ("allow", "deny", "transform", "error")
MAX_LIMIT = 500
TRACE_LIMIT = 200
STALE_SECONDS = 15 * 60
TIMEOUT_SECONDS = 20

_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
_FILTER = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_OPERATION = re.compile(r"^[0-9a-f]{32}$")
_REQUEST_ID = re.compile(r"^[0-9a-fA-F-]{36}$")

ERRORS = {
    "not_configured": "Application Insights history is not configured (APPLICATIONINSIGHTS_APP_ID).",
    "auth_unavailable": "The app could not get a token for the Application Insights API.",
    "forbidden": "The app identity may not query Application Insights (Reader on the component is required).",
    "throttled": "Application Insights throttled the query; retry shortly.",
    "timeout": "The Application Insights query timed out.",
    "query_rejected": "Application Insights rejected the query.",
    "unavailable": "Application Insights is unavailable.",
    "invalid_response": "Application Insights returned an unexpected response.",
}


class HistoryError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code

    def to_dict(self) -> dict:
        return {"code": self.code, "message": ERRORS.get(self.code, ERRORS["unavailable"])}


def enabled() -> bool:
    return bool(settings.appinsights_app_id)


# ---------------------------------------------------------------- validation / sanitising
def validate_filters(window: str, tenant: str | None, agent: str | None, point: str | None,
                     decision: str | None, limit: int) -> dict:
    """Raise ValueError for anything outside the allowlist; values are then safe in KQL literals."""
    if window not in WINDOWS:
        raise ValueError(f"window must be one of {', '.join(WINDOWS)}")
    for name, value in (("tenant", tenant), ("agent", agent)):
        if value and not _FILTER.match(value):
            raise ValueError(f"{name} must be a lowercase slug")
    if point and point not in POINTS:
        raise ValueError(f"point must be one of {', '.join(POINTS)}")
    if decision and decision not in DECISIONS:
        raise ValueError(f"decision must be one of {', '.join(DECISIONS)}")
    return {"window": window, "tenant": tenant or None, "agent": agent or None, "point": point or None,
            "decision": decision or None, "limit": max(1, min(int(limit), MAX_LIMIT))}


def valid_operation(op: str) -> bool:
    return bool(_OPERATION.match(op or ""))


def _slug(v) -> str | None:
    return v if isinstance(v, str) and _SLUG.match(v) else None


# Closed sets: a caller-influenced value is shown only if it is a known code; a slug-shaped value is not
# enough (it could be a one-word secret). Keep in sync with the <trace> in infra/policies/moderate.xml.
REASON_CODES = frozenset({
    "contact_fields_masked", "content_not_cleared", "email_masked", "external_email_blocked",
    "external_transfer_blocked", "indirect_prompt_injection", "prompt_injection", "refund_over_limit",
    "tool_not_permitted", "transfer_over_limit", "unsafe_input", "unsafe_output",
    "agent_controls_unavailable", "invalid_verdict", "not_governed",
})
_HTTP_REASON = re.compile(r"^agent_controls_http_[1-5][0-9]{2}$")
TOOLS = frozenset({"lookup_order", "refund_order", "send_email", "fetch_document", "transfer_funds"})


def _reason(v) -> str | None:
    if v in (None, ""):
        return None
    return v if isinstance(v, str) and (v in REASON_CODES or _HTTP_REASON.match(v)) else "redacted"


def _tool(v) -> str | None:
    if v in (None, ""):
        return None
    return v if v in TOOLS else "other"


def _finite(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _num(v) -> float | None:
    f = _finite(v)
    return None if f is None else round(f, 1)


def _int(v) -> int | None:
    f = _finite(v)
    return None if f is None else int(f)


def _code(v) -> int | None:
    m = re.match(r"^\s*(\d{1,3})", str(v or ""))
    return int(m.group(1)) if m else None


def _ts(v) -> str | None:
    if not isinstance(v, str):
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def _hex(v, n: int) -> str | None:
    return v if isinstance(v, str) and re.fullmatch(rf"[0-9a-f]{{{n}}}", v) else None


def _decision_fields(r: dict) -> dict:
    return {
        "time": _ts(r.get("timestamp")),
        "tenant": _slug(r.get("tenant")),
        "agent": _slug(r.get("agent")),
        "api": _slug(r.get("api")),
        "point": r.get("point") if r.get("point") in POINTS else None,
        "tool": _tool(r.get("tool")),
        "decision": r.get("decision") if r.get("decision") in DECISIONS else None,
        "reason": _reason(r.get("reason")),
        "policy": _slug(r.get("policy")),
        "version": _int(r.get("version")),
        "latency_ms": _num(r.get("latency_ms")),
        "request_id": r.get("request_id") if _REQUEST_ID.match(str(r.get("request_id") or "")) else None,
        "operation_id": _hex(r.get("operation_Id"), 32),
    }


def sanitize_row(r: dict) -> dict:
    out = _decision_fields(r)
    # Exact only when the joined request shares BOTH the W3C operation id and the decision's parent span id.
    op = _hex(r.get("operation_Id"), 32)
    linked = bool(r.get("req_id")) and op is not None and r.get("req_op_id") == op
    out["correlation"] = "exact" if linked else "unlinked"
    out["gateway_request"] = {
        "api": _slug(r.get("req_api")),
        "operation": _slug(r.get("req_op")),
        "result_code": _code(r.get("req_code")),
        "duration_ms": _num(r.get("req_ms")),
    } if linked else None
    out["gateway_requests_in_trace"] = _int(r.get("trace_requests")) or 0
    return out


def classify_target(target) -> str:
    """Name the service an APIM dependency called without returning its host."""
    raw = str(target or "").strip().lower()
    host = (urlparse(raw).hostname or "") if "//" in raw else raw.split("|")[0].split(":")[0].split("/")[0]
    known = {urlparse(settings.agent_controls_endpoint).hostname: "agent-controls",
             urlparse(settings.foundry_project_endpoint).hostname: "foundry",
             (settings.app_hostname or None): "control-plane-app"}
    known.pop(None, None)
    if host and host in known:
        return known[host]
    return "other"


# ---------------------------------------------------------------- KQL (server-owned templates)
def _lit(v: str) -> str:
    return '"' + v + '"'  # only called with values that passed the allowlist checks


def _decisions_kql(f: dict) -> str:
    ago = WINDOWS[f["window"]][0]
    where = []
    for k in ("tenant", "agent", "point", "decision"):
        if f.get(k):
            where.append(f"{k} == {_lit(f[k])}")
    flt = f"| where {' and '.join(where)}" if where else ""
    return f"""let d = traces
| where timestamp > ago({ago}) and cloud_RoleName startswith "apim-" and message startswith "{{" and message has "latency_ms"
| extend j = parse_json(message)
| project timestamp, operation_Id, operation_ParentId, point = tostring(j.point), decision = tostring(j.decision),
    reason = tostring(j.reason), tenant = tostring(j.tenant), agent = tostring(j.agent), policy = tostring(j.policy),
    version = tostring(j.version), latency_ms = todouble(j.latency_ms), tool = tostring(j.tool), api = tostring(j.api),
    request_id = tostring(j.request_id)
| where point in ("input", "output", "pre_tool_call", "post_tool_call")
{flt};
let r = requests
| where timestamp > ago({ago}) - 1h and cloud_RoleName startswith "apim-"
| project req_id = id, req_op_id = operation_Id, req_api = tostring(customDimensions["API Name"]),
    req_op = tostring(customDimensions["Operation Name"]), req_code = resultCode, req_ms = duration;"""


def rows_kql(f: dict) -> str:
    return _decisions_kql(f) + f"""
d
| top {f["limit"] + 1} by timestamp desc
| join kind=leftouter (r) on $left.operation_Id == $right.req_op_id, $left.operation_ParentId == $right.req_id
| join kind=leftouter (r | summarize trace_requests = count() by operation_Id = req_op_id) on operation_Id
| project timestamp, operation_Id, point, decision, reason, tenant, agent, policy, version, latency_ms, tool, api,
    request_id, req_id, req_op_id, req_api, req_op, req_code, req_ms, trace_requests
| order by timestamp desc"""


def summary_kql(f: dict) -> str:
    return _decisions_kql(f) + """
let x = d | join kind=leftouter (r | project req_id, req_op_id)
    on $left.operation_Id == $right.req_op_id, $left.operation_ParentId == $right.req_id;
union
  (x | summarize n = count(), linked = countif(isnotempty(req_id)), newest = max(timestamp) by point, decision
     | extend rec = "count"),
  (x | summarize p50 = percentile(latency_ms, 50), p95 = percentile(latency_ms, 95) by point | extend rec = "latency")"""


def trace_kql(op: str) -> str:
    o = _lit(op)
    return f"""let op = {o};
union
  (requests | where timestamp > ago(30d) and operation_Id == op and cloud_RoleName startswith "apim-"
     | project timestamp, rec = "gateway_request", id, parent = operation_ParentId,
         api = tostring(customDimensions["API Name"]), operation = tostring(customDimensions["Operation Name"]),
         tenant = tostring(customDimensions["Product Name"]), result = resultCode, duration_ms = duration),
  (dependencies | where timestamp > ago(30d) and operation_Id == op and cloud_RoleName startswith "apim-"
     | project timestamp, rec = "gateway_call", id, parent = operation_ParentId, target, result = resultCode,
         duration_ms = duration),
  (traces | where timestamp > ago(30d) and operation_Id == op and cloud_RoleName startswith "apim-"
       and message startswith "{{" and message has "latency_ms"
     | extend j = parse_json(message)
     | project timestamp, rec = "decision", parent = operation_ParentId, operation_Id, point = tostring(j.point),
         decision = tostring(j.decision), reason = tostring(j.reason), tenant = tostring(j.tenant),
         agent = tostring(j.agent), policy = tostring(j.policy), version = tostring(j.version),
         latency_ms = todouble(j.latency_ms), tool = tostring(j.tool), api = tostring(j.api),
         request_id = tostring(j.request_id))
| top {TRACE_LIMIT + 1} by timestamp asc"""


# ---------------------------------------------------------------- query execution
async def run_query(kql: str, timespan: str) -> tuple[list[dict], str | None]:
    """Run one query. Returns (rows, partial_error_code); raises HistoryError on failure."""
    if not enabled():
        raise HistoryError("not_configured")
    try:
        token = await azure_auth.token(SCOPE)
    except Exception as exc:
        raise HistoryError("auth_unavailable") from exc
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            resp = await client.post(API.format(app_id=settings.appinsights_app_id),
                                     headers={"authorization": f"Bearer {token}"},
                                     json={"query": kql, "timespan": timespan})
    except httpx.TimeoutException as exc:
        raise HistoryError("timeout") from exc
    except httpx.HTTPError as exc:
        raise HistoryError("unavailable") from exc
    if resp.status_code in (401, 403):
        raise HistoryError("forbidden")
    if resp.status_code == 429:
        raise HistoryError("throttled")
    if resp.status_code == 400:
        raise HistoryError("query_rejected")
    if resp.status_code != 200:
        raise HistoryError("unavailable")
    try:
        body = resp.json()
        table = body["tables"][0]
        cols = [c["name"] for c in table["columns"]]
        rows = [dict(zip(cols, row)) for row in table["rows"]]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HistoryError("invalid_response") from exc
    return rows, ("partial_results" if body.get("error") else None)


async def history(f: dict) -> dict:
    timespan = WINDOWS[f["window"]][1]
    errors: list[dict] = []
    rows = summary = None
    try:
        raw, partial = await run_query(rows_kql(f), timespan)
        rows = [sanitize_row(r) for r in raw]
        if partial:
            errors.append({"part": "rows", "code": partial, "message": "Some rows may be missing."})
    except HistoryError as exc:
        if exc.code == "not_configured":
            raise
        errors.append({"part": "rows", **exc.to_dict()})
    try:
        raw, partial = await run_query(summary_kql(f), timespan)
        summary = _summary(raw)
        if partial:
            errors.append({"part": "summary", "code": partial, "message": "Totals may be incomplete."})
    except HistoryError as exc:
        errors.append({"part": "summary", **exc.to_dict()})
    if rows is None and summary is None:
        raise HistoryError(errors[0]["code"])

    truncated = rows is not None and len(rows) > f["limit"]
    if rows is not None:
        rows = rows[: f["limit"]]
    newest = (summary or {}).get("newest") or (rows[0]["time"] if rows else None)
    total = (summary or {}).get("total", len(rows or []))
    stale = False
    if newest:
        age = time.time() - datetime.fromisoformat(newest).timestamp()
        stale = age > STALE_SECONDS
    status = "partial" if errors else ("empty" if total == 0 and not rows else "ok")
    return {"status": status, "source": "application_insights", "filters": f,
            "queried_at": datetime.now(timezone.utc).isoformat(), "newest": newest, "stale": stale,
            "stale_after_seconds": STALE_SECONDS, "truncated": truncated, "summary": summary, "rows": rows,
            "errors": errors}


def _summary(raw: list[dict]) -> dict:
    by_point: dict[str, dict[str, int]] = {}
    latency: dict[str, dict] = {}
    total = linked = 0
    newest = None
    for r in raw:
        point = r.get("point") if r.get("point") in POINTS else None
        if not point:
            continue
        if r.get("rec") == "count":
            dec = r.get("decision") if r.get("decision") in DECISIONS else "unknown"
            n = _int(r.get("n")) or 0
            by_point.setdefault(point, {})[dec] = by_point.get(point, {}).get(dec, 0) + n
            total += n
            linked += _int(r.get("linked")) or 0
            ts = _ts(r.get("newest"))
            if ts and (newest is None or ts > newest):
                newest = ts
        elif r.get("rec") == "latency":
            latency[point] = {"p50": _num(r.get("p50")), "p95": _num(r.get("p95"))}
    return {"total": total, "linked": linked, "by_point": by_point, "latency_ms": latency, "newest": newest}


async def trace(op: str) -> dict:
    raw, partial = await run_query(trace_kql(op), "P30D")
    truncated = len(raw) > TRACE_LIMIT
    requests, calls, decisions = [], [], []
    # Link only to requests actually returned within the row limit.
    request_ids = {r.get("id") for r in raw[:TRACE_LIMIT] if r.get("rec") == "gateway_request" and r.get("id")}
    for r in raw[:TRACE_LIMIT]:
        kind = r.get("rec")
        if kind == "gateway_request":
            requests.append({"time": _ts(r.get("timestamp")), "span_id": _hex(r.get("id"), 16),
                             "parent_in_trace": r.get("parent") in request_ids, "api": _slug(r.get("api")),
                             "operation": _slug(r.get("operation")), "tenant": _slug(r.get("tenant")),
                             "result_code": _code(r.get("result")), "duration_ms": _num(r.get("duration_ms"))})
        elif kind == "gateway_call":
            calls.append({"time": _ts(r.get("timestamp")), "service": classify_target(r.get("target")),
                          "from_span_id": _hex(r.get("parent"), 16) if r.get("parent") in request_ids else None,
                          "result_code": _code(r.get("result")), "duration_ms": _num(r.get("duration_ms"))})
        elif kind == "decision":
            d = _decision_fields(r)
            d["from_span_id"] = _hex(r.get("parent"), 16) if r.get("parent") in request_ids else None
            d["correlation"] = "exact" if d["from_span_id"] else "unlinked"
            decisions.append(d)
    status = "partial" if partial else ("empty" if not raw else "ok")
    return {"status": status, "source": "application_insights", "operation_id": op, "truncated": truncated,
            "gateway_requests": requests, "gateway_calls": calls, "decisions": decisions,
            "errors": [{"code": partial, "message": "Some items may be missing."}] if partial else []}
