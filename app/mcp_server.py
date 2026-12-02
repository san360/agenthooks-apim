"""MCP tool server (real MCP Python SDK, streamable HTTP, stateless JSON).

Hosts the fictitious demo tools. It is mounted at /mcp/ in the web app and only accepts
requests that carry the APIM shared secret, so Foundry agents reach it through the
gateway, where pre_tool_call and post_tool_call are enforced.
"""

from __future__ import annotations

import hmac
import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from app.agent.tools import run_tool
from app.config import settings

server = MCPServer(
    name="agenthooks-tools",
    instructions="Fictitious retail and treasury tools for the Agent Controls demo. All data is made up.",
)


def _call(name: str, args: dict) -> str:
    value, is_error, _ = run_tool(name, args)
    if is_error:
        raise ToolError(json.dumps(value))
    return json.dumps(value)


@server.tool(structured_output=False)
def lookup_order(order_id: str) -> str:
    """Look up an order by id (for example 1001, 1002 or 1003)."""
    return _call("lookup_order", {"order_id": order_id})


@server.tool(structured_output=False)
def refund_order(order_id: str, amount: float, reason: str) -> str:
    """Issue a refund for an order."""
    return _call("refund_order", {"order_id": order_id, "amount": amount, "reason": reason})


@server.tool(structured_output=False)
def send_email(to: str, subject: str, body: str) -> str:
    """Send an email to a recipient."""
    return _call("send_email", {"to": to, "subject": subject, "body": body})


@server.tool(structured_output=False)
def fetch_document(doc_id: str) -> str:
    """Fetch a knowledge-base document by id (policy-returns, faq-shipping, vendor-note)."""
    return _call("fetch_document", {"doc_id": doc_id})


@server.tool(structured_output=False)
def transfer_funds(from_account: str, to_account: str, amount: float) -> str:
    """Transfer funds between treasury accounts (ops, payroll, reserve)."""
    return _call("transfer_funds", {"from_account": from_account, "to_account": to_account, "amount": amount})


def build_app():
    """Starlette app serving MCP at '/' (mounted under /mcp by the web app)."""
    inner = server.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        # The Host header is the container app (or APIM) name; the shared secret is the access control.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            secret = headers.get("x-apim-secret", "")
            if not settings.apim_shared_secret or not hmac.compare_digest(secret, settings.apim_shared_secret):
                await JSONResponse({"error": "the MCP tool server is only reachable through API Management"},
                                   status_code=401)(scope, receive, send)
                return
        await inner(scope, receive, send)

    return inner, guarded
