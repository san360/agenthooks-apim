"""Foundry Agent Service integration: keep each app agent in sync as a Foundry prompt agent.

The agent's tools are an MCP server reached through API Management (`{APIM}/mcp/{agent}`),
authenticated with the tenant's APIM subscription key stored in a per-agent Foundry project
connection (`apim-<tenant>-<agent>`, upserted by the app over ARM). Invocation also goes through APIM (`/agents/invoke`), so the
app never calls the agent directly.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from functools import lru_cache

from app.agent.tools import TOOL_SCHEMAS
from app.config import settings

log = logging.getLogger(__name__)


def foundry_name(tenant: str, agent: str) -> str:
    name = f"{tenant}-{agent}"
    if len(name) <= 63:
        return name
    return f"{name[:46]}-{hashlib.sha256(name.encode()).hexdigest()[:16]}"


def connection_name(tenant: str, agent: str) -> str:
    # One connection per agent: Foundry calls the connection's target URL (not the tool's server_url),
    # so the target must carry the agent path that APIM routes on.
    name = f"apim-{tenant}-{agent}"
    if len(name) <= 63:
        return name
    return f"{name[:46]}-{hashlib.sha256(name.encode()).hexdigest()[:16]}"


def mcp_url(agent_id: str) -> str:
    return f"{settings.apim_gateway_url.rstrip('/')}/mcp/{agent_id}"


def fingerprint(tenant: str, agent: dict) -> str:
    """Changes when anything that the Foundry definition depends on changes."""
    body = json.dumps([settings.model_deployment, agent.get("instructions"), sorted(agent.get("tools", [])),
                       mcp_url(agent["id"]), connection_name(tenant, agent["id"])])
    return hashlib.sha256(body.encode()).hexdigest()[:16]


@lru_cache(maxsize=1)
def _project():
    from azure.ai.projects import AIProjectClient
    from azure.identity import DefaultAzureCredential

    cid = os.getenv("AZURE_CLIENT_ID")
    cred = DefaultAzureCredential(managed_identity_client_id=cid) if cid else DefaultAzureCredential()
    return AIProjectClient(endpoint=settings.foundry_project_endpoint, credential=cred, allow_preview=True)


def enabled() -> bool:
    return bool(settings.foundry_project_endpoint and settings.apim_gateway_url)


def _sync_agent(tenant: str, agent: dict) -> dict:
    from azure.ai.projects.models import MCPTool, PromptAgentDefinition

    names = [n for n in agent.get("tools", []) if n in TOOL_SCHEMAS]
    tools = []
    if names:
        tools.append(MCPTool(
            server_label="tools",
            server_url=mcp_url(agent["id"]),
            server_description="Demo tools behind API Management (Agent Controls enforced on every call)",
            require_approval="never",
            allowed_tools=names,
            project_connection_id=connection_name(tenant, agent["id"]),
        ))
    ver = _project().agents.create_version(
        agent_name=foundry_name(tenant, agent["id"]),
        definition=PromptAgentDefinition(model=settings.model_deployment, instructions=agent["instructions"],
                                         tools=tools),
        description=f"Agent Controls demo agent ({tenant}/{agent['id']}), tools via APIM MCP",
    )
    return {"name": ver.name, "version": ver.version, "id": getattr(ver, "id", None),
            "fingerprint": fingerprint(tenant, agent), "mcp_url": mcp_url(agent["id"]) if names else None}


async def ensure_connection(tenant: str, agent_id: str) -> str:
    """Upsert the agent's Foundry project connection: target `{APIM}/mcp/{agent}`, tenant APIM key."""
    import httpx

    from app.azure_auth import arm_token

    if not settings.foundry_project_resource_id:
        raise RuntimeError("FOUNDRY_PROJECT_RESOURCE_ID must be configured")
    key = settings.apim_tenant_keys.get(tenant)
    if not key:
        raise RuntimeError(f"No APIM subscription key configured for tenant {tenant}")
    name = connection_name(tenant, agent_id)
    url = (f"https://management.azure.com{settings.foundry_project_resource_id}/connections/{name}"
           "?api-version=2025-06-01")
    body = {"properties": {
        "category": "RemoteTool", "target": mcp_url(agent_id), "authType": "CustomKeys", "isSharedToAll": False,
        "credentials": {"keys": {"Ocp-Apim-Subscription-Key": key}}, "metadata": {"type": "custom_MCP"}}}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.put(url, json=body, headers={"Authorization": f"Bearer {await arm_token()}"})
    if r.status_code >= 300:
        raise RuntimeError(f"Creating Foundry connection {name} failed: HTTP {r.status_code}")
    return name


async def sync_agent(tenant: str, agent: dict) -> dict:
    if not enabled():
        raise RuntimeError("FOUNDRY_PROJECT_ENDPOINT and APIM_GATEWAY_URL must be configured")
    if any(n in TOOL_SCHEMAS for n in agent.get("tools", [])):
        await ensure_connection(tenant, agent["id"])
    return await asyncio.to_thread(_sync_agent, tenant, agent)


def _list_agents() -> list[dict]:
    return [{"name": a.name, "id": getattr(a, "id", None)} for a in _project().agents.list()]


async def list_agents() -> list[dict]:
    if not enabled():
        return []
    return await asyncio.to_thread(_list_agents)
