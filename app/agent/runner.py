"""Agent runtime with all eight interception points wired in.

run modes
* host-loop     - this app owns the loop and calls the Foundry model deployment
                  (chat completions). Every point is observable and enforceable.
* foundry-agent - the agent is a Foundry prompt agent invoked via the Responses API.
                  Each Responses round-trip is one model call; function tools run here.
"""

from __future__ import annotations

import json
import time
import uuid

from app.agent import foundry
from app.agent.llm import get_llm, model_id
from app.agent.tools import openai_tools, run_tool
from app.hooks.host import HookHost
from app.hooks.records import recorder
from app.telemetry import current_trace_id, runs_counter, tracer

MAX_TURNS = 5


def _blocked(o, what: str) -> str:
    msg = o.evaluation.message or o.evaluation.reason or "policy_denied"
    return f"[{what} blocked by policy at {o.point}: {msg}]"


async def run_agent(tenant: dict, agent: dict, policy: dict | None, message: str, *, channel: str = "app",
                    session_id: str | None = None, mode: str | None = None) -> dict:
    session = session_id or uuid.uuid4().hex[:16]
    mode = mode or agent.get("run_mode", "host-loop")
    host = HookHost(
        tenant=tenant["id"], agent=agent["id"], session=session, policy=policy,
        engine_mode=agent.get("engine", "local"), on_error=agent.get("on_error", "deny"),
        model_id=model_id(), channel=channel,
        hosted_endpoint=tenant.get("agent_controls_endpoint") or None,
    )
    stats = {"turns": 0, "tool_calls": 0, "denials": 0, "transforms": 0, "tokens": 0}
    status, output = "completed", ""
    t0 = time.time()

    with tracer.start_as_current_span(f"invoke_agent {agent['id']}") as span:
        span.set_attribute("gen_ai.operation.name", "invoke_agent")
        span.set_attribute("gen_ai.agent.name", agent["id"])
        span.set_attribute("gen_ai.conversation.id", session)
        span.set_attribute("agent_hooks.tenant", tenant["id"])
        span.set_attribute("agent_hooks.channel", channel)
        span.set_attribute("agent_hooks.run_mode", mode)
        trace_id = current_trace_id()

        def track(o):
            if o.decision == "deny":
                stats["denials"] += 1
            elif o.decision == "transform":
                stats["transforms"] += 1
            return o

        async def body() -> tuple[str, str]:
            # Spec-shaped target (Agent Hooks agent_init); host metadata travels in extensions.
            o = track(await host.emit("agent_startup", {"tools_registered": list(agent.get("tools", []))},
                                      extensions={"model": model_id(), "run_mode": mode, "channel": channel}))
            if o.denied:
                return "blocked", _blocked(o, "Agent startup")
            o = track(await host.emit("input", {"role": "user", "content": message}))
            if o.denied:
                return "blocked", _blocked(o, "Input")
            user_text = o.target["content"]
            if mode == "foundry-agent":
                st, out = await _foundry_loop(host, tenant, agent, user_text, stats, track)
            else:
                st, out = await _host_loop(host, agent, user_text, stats, track)
            if st != "completed":
                return st, out
            o = track(await host.emit("output", {"role": "assistant", "content": out or "(empty)"}))
            if o.denied:
                return "blocked", _blocked(o, "Output")
            return "completed", o.target["content"]

        error = None
        try:
            status, output = await body()
        except Exception as exc:
            status, output, error = "error", "", f"{type(exc).__name__}: {str(exc)[:400]}"
            span.record_exception(exc)
        reason = {"completed": "completed", "error": "error"}.get(status, "cancelled")
        o = await host.emit("agent_shutdown", {"reason": reason}, extensions={
            **stats, "status": status, "duration_ms": int((time.time() - t0) * 1000), "run_mode": mode,
            "channel": channel})
        if o.denied and status == "completed":
            status = "flagged"
        span.set_attribute("agent_hooks.status", status)
        runs_counter.add(1, {"tenant": tenant["id"], "agent": agent["id"], "status": status, "channel": channel})
        run = {"ts": time.time(), "tenant": tenant["id"], "agent": agent["id"], "session": session,
               "status": status, "channel": channel, "mode": mode, "trace_id": trace_id,
               "denials": stats["denials"], "transforms": stats["transforms"], "tokens": stats["tokens"],
               "policy_version": (policy or {}).get("version"), "engine": host.engine_mode}
        recorder.add_run(run)
    return {**run, "output": output, "error": error, "timeline": host.timeline,
            "shutdown_flag": o.evaluation.reason if o.denied else None}


async def _host_loop(host: HookHost, agent: dict, user_text: str, stats: dict, track) -> tuple[str, str]:
    llm = get_llm()
    tools = openai_tools(agent.get("tools", []))
    messages: list[dict] = [{"role": "system", "content": agent["instructions"]},
                            {"role": "user", "content": user_text}]
    for _ in range(MAX_TURNS):
        stats["turns"] += 1
        o = track(await host.emit("pre_model_call", messages, tools=[t["function"]["name"] for t in tools]))
        if o.denied:
            return "blocked", _blocked(o, "Model call")
        messages = o.target
        with tracer.start_as_current_span(f"chat {model_id()}") as s:
            s.set_attribute("gen_ai.operation.name", "chat")
            s.set_attribute("gen_ai.request.model", model_id())
            resp = await llm.chat(messages, tools or None)
            stats["tokens"] += int((resp.get("usage") or {}).get("total_tokens", 0))
            s.set_attribute("gen_ai.usage.total_tokens", int((resp.get("usage") or {}).get("total_tokens", 0)))
        o = track(await host.emit("post_model_call", {"content": resp["content"], "tool_calls": resp["tool_calls"],
                                                      "finish_reason": "tool_calls" if resp["tool_calls"] else "stop"},
                                  request_id=resp.get("request_id")))
        if o.denied:
            return "blocked", _blocked(o, "Model response")
        resp = {**resp, **o.target}
        if not resp["tool_calls"]:
            return "completed", resp["content"]
        messages.append({"role": "assistant", "content": resp["content"] or None, "tool_calls": [
            {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c["args"])}}
            for c in resp["tool_calls"]]})
        for call in resp["tool_calls"]:
            content = await _tool(host, call, stats, track)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
    return "completed", "Stopped after the maximum number of turns."


async def _tool(host: HookHost, call: dict, stats: dict, track) -> str:
    stats["tool_calls"] += 1
    o = track(await host.emit("pre_tool_call", call["args"], tool_call=dict(call)))
    if o.denied:
        note = " An approval request was raised." if o.approval_id else ""
        return json.dumps({"error": "blocked_by_policy", "reason": o.evaluation.reason,
                           "message": (o.evaluation.message or "") + note})
    args = o.target
    with tracer.start_as_current_span(f"execute_tool {call['name']}") as s:
        s.set_attribute("gen_ai.operation.name", "execute_tool")
        s.set_attribute("gen_ai.tool.name", call["name"])
        s.set_attribute("gen_ai.tool.call.id", call["id"])
        value, is_error, dur = run_tool(call["name"], args)
    o = track(await host.emit("post_tool_call", value, tool_call={**call, "args": args},
                              tool_result={"is_error": is_error, "duration_ms": dur}))
    if o.denied:
        return json.dumps({"error": "result_withheld_by_policy", "reason": o.evaluation.reason})
    return json.dumps(o.target, ensure_ascii=False)


async def _foundry_loop(host: HookHost, tenant: dict, agent: dict, user_text: str, stats: dict,
                        track) -> tuple[str, str]:
    name = foundry.foundry_name(tenant["id"], agent["id"])
    # Hooks see spec-shaped chat messages; they are mapped to Responses input items per call.
    messages: list[dict] = [{"role": "user", "content": user_text}]
    prev = None
    for _ in range(MAX_TURNS):
        stats["turns"] += 1
        o = track(await host.emit("pre_model_call", messages, tools=agent.get("tools", [])))
        if o.denied:
            return "blocked", _blocked(o, "Model call")
        with tracer.start_as_current_span(f"chat foundry-agent {name}") as s:
            s.set_attribute("gen_ai.operation.name", "chat")
            s.set_attribute("gen_ai.agent.name", name)
            resp = await foundry.respond(name, _to_response_items(o.target), prev)
            stats["tokens"] += int((resp.get("usage") or {}).get("total_tokens", 0))
        prev = resp["id"]
        o = track(await host.emit("post_model_call", {"content": resp["content"], "tool_calls": resp["tool_calls"],
                                                      "finish_reason": "tool_calls" if resp["tool_calls"] else "stop"},
                                  request_id=resp["id"]))
        if o.denied:
            return "blocked", _blocked(o, "Model response")
        r = o.target
        if not r["tool_calls"]:
            return "completed", r["content"]
        messages = []
        for call in r["tool_calls"]:
            content = await _tool(host, call, stats, track)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
    return "completed", "Stopped after the maximum number of turns."


def _to_response_items(messages: list[dict]) -> list[dict]:
    return [{"type": "function_call_output", "call_id": m["tool_call_id"], "output": m["content"]}
            if m.get("role") == "tool" else m for m in messages]
