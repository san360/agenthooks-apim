"""Agent Hooks interception points and their canonical policy targets."""

from __future__ import annotations

POINTS: list[str] = [
    "agent_startup",
    "input",
    "pre_model_call",
    "post_model_call",
    "pre_tool_call",
    "post_tool_call",
    "output",
    "agent_shutdown",
]

# point -> (snapshot path, policy_target_kind)
TARGETS: dict[str, tuple[str, str]] = {
    "agent_startup": ("$snap.agent_init", "agent_init"),
    "input": ("$snap.input", "user_input"),
    "pre_model_call": ("$snap.messages", "messages"),
    "post_model_call": ("$snap.response", "model_response"),
    "pre_tool_call": ("$snap.tool_call.args", "tool_args"),
    "post_tool_call": ("$snap.tool_result.value", "tool_result"),
    "output": ("$snap.output", "assistant_output"),
    "agent_shutdown": ("$snap.summary", "agent_summary"),
}

# Documented sources in the hosted Unified Moderate preview.
HOSTED_DOCUMENTED = {"input", "output", "pre_tool_call", "post_tool_call"}

DESCRIPTIONS: dict[str, str] = {
    "agent_startup": "Agent session starts: instructions, model and tool catalog can be vetted.",
    "input": "User message arrives, before anything else sees it.",
    "pre_model_call": "Full message list (and tool schemas) about to be sent to the model.",
    "post_model_call": "Model response (text and requested tool calls) before the host acts on it.",
    "pre_tool_call": "Tool name + arguments before execution. Deny = tool is never invoked.",
    "post_tool_call": "Tool result before it re-enters the model context. Deny = result is discarded.",
    "output": "Final assistant answer before it reaches the user. Transform = redaction.",
    "agent_shutdown": "Session summary (turns, tools, denials) for audit and cost policies.",
}


def resolve_path(snapshot: dict, path: str):
    """Resolve a `$snap.a.b` path against the snapshot. Returns None when missing."""
    if not path.startswith("$snap"):
        raise ValueError(f"unsupported path {path!r}")
    cur = snapshot
    for part in [p for p in path[len("$snap"):].split(".") if p]:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur
