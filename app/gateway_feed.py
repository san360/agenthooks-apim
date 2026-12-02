"""Gateway decision feed. APIM posts one record per evaluated point (fire and forget) so
the Playground and Monitoring tabs can show what the gateway decided. Bounded, in memory;
App Insights / Log Analytics keep the durable copy (see docs/monitoring.kql)."""

from __future__ import annotations

import time
from collections import deque

FIELDS = ("point", "decision", "reason", "message", "tenant", "agent", "policy", "version", "latency_ms",
          "tool", "status", "request_id", "api", "transformed")

_items: deque[dict] = deque(maxlen=2000)


def add(records: list[dict]) -> int:
    now = time.time()
    n = 0
    for r in records[:20]:
        if not isinstance(r, dict) or r.get("point") not in ("input", "output", "pre_tool_call", "post_tool_call"):
            continue
        item = {k: r.get(k) for k in FIELDS}
        item["message"] = str(item.get("message") or "")[:300]
        item["received"] = now
        _items.append(item)
        n += 1
    return n


def query(tenant: str | None = None, agent: str | None = None, since: float | None = None,
          limit: int = 200) -> list[dict]:
    out = []
    for r in reversed(_items):
        if tenant and r.get("tenant") != tenant:
            continue
        if agent and r.get("agent") != agent:
            continue
        if since and r["received"] < since:
            break
        out.append(r)
        if len(out) >= limit:
            break
    return out


def stats(items: list[dict]) -> dict:
    by: dict[str, dict[str, int]] = {}
    lat: dict[str, list[float]] = {}
    for r in items:
        by.setdefault(r["point"], {}).setdefault(r["decision"] or "unknown", 0)
        by[r["point"]][r["decision"] or "unknown"] += 1
        if isinstance(r.get("latency_ms"), (int, float)):
            lat.setdefault(r["point"], []).append(float(r["latency_ms"]))
    p50 = {p: sorted(v)[len(v) // 2] for p, v in lat.items() if v}
    return {"total": len(items), "by_point": by, "p50_latency_ms": p50}
