"""Foundry Agent Service integration: publish an app agent as a Foundry prompt agent and
invoke it through the Responses API (function tools are executed by this host so the
pre/post tool hooks wrap them)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from functools import lru_cache

from app.config import settings
from app.agent.tools import TOOL_SCHEMAS

log = logging.getLogger(__name__)


def foundry_name(tenant: str, agent: str) -> str:
    name = f"{tenant}-{agent}"
    if len(name) <= 63:
        return name
    return f"{name[:46]}-{hashlib.sha256(name.encode()).hexdigest()[:16]}"


@lru_cache(maxsize=1)
def _project():
    from azure.ai.projects import AIProjectClient
    from azure.identity import DefaultAzureCredential
    import os

    cid = os.getenv("AZURE_CLIENT_ID")
    cred = DefaultAzureCredential(managed_identity_client_id=cid) if cid else DefaultAzureCredential()
    return AIProjectClient(endpoint=settings.foundry_project_endpoint, credential=cred, allow_preview=True)


def enabled() -> bool:
    return bool(settings.foundry_project_endpoint)


def _sync_agent(tenant: str, agent: dict) -> dict:
    from azure.ai.projects.models import FunctionTool, PromptAgentDefinition

    tools = [
        FunctionTool(name=n, description=TOOL_SCHEMAS[n]["description"], parameters=TOOL_SCHEMAS[n]["parameters"],
                     strict=True)
        for n in agent.get("tools", []) if n in TOOL_SCHEMAS
    ]
    ver = _project().agents.create_version(
        agent_name=foundry_name(tenant, agent["id"]),
        definition=PromptAgentDefinition(model=settings.model_deployment, instructions=agent["instructions"],
                                         tools=tools),
        description=f"Agent Hooks demo agent ({tenant}/{agent['id']})",
    )
    return {"name": ver.name, "version": ver.version, "id": getattr(ver, "id", None)}


async def sync_agent(tenant: str, agent: dict) -> dict:
    if not enabled():
        raise RuntimeError("FOUNDRY_PROJECT_ENDPOINT is not configured")
    return await asyncio.to_thread(_sync_agent, tenant, agent)


def _list_agents() -> list[dict]:
    return [{"name": a.name, "id": getattr(a, "id", None)} for a in _project().agents.list()]


async def list_agents() -> list[dict]:
    if not enabled():
        return []
    return await asyncio.to_thread(_list_agents)


@lru_cache(maxsize=1)
def _openai():
    return _project().get_openai_client()


def _respond(agent_name: str, input_items, previous_response_id: str | None) -> dict:
    client = _openai()
    kw = {"input": input_items}
    if previous_response_id:
        kw["previous_response_id"] = previous_response_id
    last_exc = None
    for key in ("agent_reference", "agent"):
        try:
            r = client.responses.create(**kw, extra_body={key: {"name": agent_name, "type": "agent_reference"}})
            break
        except Exception as exc:  # try the alternate body key used by older previews
            last_exc = exc
            if "400" not in str(exc) and "unknown" not in str(exc).lower():
                raise
    else:
        raise last_exc  # type: ignore[misc]
    calls = []
    for item in r.output or []:
        if getattr(item, "type", "") == "function_call":
            try:
                args = json.loads(item.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_raw": item.arguments}
            calls.append({"id": item.call_id, "name": item.name, "args": args})
    usage = r.usage.model_dump() if getattr(r, "usage", None) else {}
    return {"id": r.id, "content": r.output_text or "", "tool_calls": calls, "usage": usage}


async def respond(agent_name: str, input_items, previous_response_id: str | None = None) -> dict:
    return await asyncio.to_thread(_respond, agent_name, input_items, previous_response_id)
