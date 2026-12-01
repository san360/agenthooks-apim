"""Content identities: sha256 over canonical JSON (sorted keys, no whitespace).

Records carry identities instead of payloads, and approvals are bound to the
identity of the exact context that was reviewed, so a mutated replay is refused.
"""

from __future__ import annotations

import hashlib
import json


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def identity(value) -> str:
    return "sha256:" + hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def context_identity(ctx: dict) -> str:
    """Identity of the decision-relevant part of a context (point, tool, target)."""
    return identity(
        {
            "interception_point": ctx.get("interception_point"),
            "agent": ctx.get("agent", {}).get("id"),
            "session": ctx.get("session", {}).get("id"),
            "tool": (ctx.get("tool_call") or {}).get("name"),
            "target": ctx.get("target"),
        }
    )
