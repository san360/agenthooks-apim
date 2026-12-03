# Architecture

## Diagrams and policy walkthrough

See the [diagram gallery and APIM policy walkthrough](apim-policies.md) for three
editable draw.io diagrams with PNG/SVG exports: [architecture](apim-policies.md#1-architecture),
[invocation and MCP flow](apim-policies.md#2-how-the-gateway-knows-pre-tool-versus-post-tool),
and [policy scopes and tenant isolation](apim-policies.md#3-scopes-and-tenant-isolation).
The walkthrough cites the implementing source lines and distinguishes gateway
checks from native Foundry hooks, including streaming/non-text coverage limits
and the product-policy bypass for broader subscription keys.

## Components

| Component | Role |
| --- | --- |
| **Control plane app** (FastAPI + vanilla JS, Container Apps) | Author, validate, version, activate and publish per-agent policies; sync Foundry agents and their MCP connections; write the APIM routing; show gateway decisions. Admin API protected by `x-admin-key`. Also hosts the MCP tool server at `/mcp/` (reachable only with the gateway secret). |
| **Agent Controls** (Content Safety account) | Stores the published policies (ARM `raiPolicies` + `raiRegos`) and evaluates them through `content:unifiedModerate`. |
| **APIM** (Consumption) | The data plane. Tenant products, agent invocation API, MCP tool API, and the shared `agent-controls-moderate` policy fragment that calls Unified Moderate with APIM's managed identity. |
| **Foundry** (account + project, `gpt-4.1-nano`) | Runs the prompt agents. Each agent has one MCP tool whose project connection points at APIM. |
| **Blob storage** (private endpoint) | Control plane state (tenants, agents, policy versions). |
| **Application Insights / Log Analytics** | Metadata-only APIM traces (one per gateway decision) and app telemetry. The Monitoring tab reads its history with bounded queries (app identity, Reader role). |

## Policy lifecycle (control plane)

1. **Author** `policy.json` (ACS `0.4.0-alpha.1` manifest) and Rego modules in the Policies tab.
2. **Validate**: structural checks in the app (ACS version, Rego policy/query ↔ module package,
   governed points limited to `input`, `output`, `pre_tool_call`, `post_tool_call` with the right
   targets, annotators, tools catalog for tool points). Agent Controls compiles the Rego on publish.
3. **Save version**: immutable version stored with its content hash.
4. **Publish** (also done by Activate when needed): `app/store/publisher.py` PUTs the Rego modules as `raiRegos` and the manifest as a
   `raiPolicies` resource on the Content Safety account (ARM `2026-11-15-preview`). Names are
   content-addressed (`<tenant>-<agent>-v<n>-<hash>`), so republishing identical content is a no-op
   and a new version never overwrites what APIM is currently using.
5. **Activate**: marks the version as the one the agent uses, publishing it first if needed.
6. **APIM uses it**: `app/store/apim_sync.py` writes the named value `agent-policies-<tenant>`
   (base64 JSON `{agent: {p: policyId, v: version, f: foundryAgentName}}`) over ARM. Only the active
   **and** published version is routed. The deployed app also reconciles periodically, so a
   missed write heals itself. A newly published policy is usable by Unified Moderate after roughly
   30–40 seconds.

## Data plane (APIM)

```text
POST /agents/invoke  {"agent", "message", "previous_response_id"?}
  product policy   : tenant := product; drop x-tenant-id; routing := agent-policies-<tenant>
  inbound          : agent in routing? else 404 → input moderation → deny 403 / error 503 / transform rewrites the message
  backend          : Foundry Responses API, agent_reference = routing.f (APIM managed identity)
  outbound         : output moderation on the final answer → deny 403 / transform rewrites text
  response         : JSON with the answer and `decisions` (every gateway decision of this request)

POST /mcp/{agent}    (MCP streamable HTTP, JSON-RPC)
  product policy   : as above (Foundry sends the tenant key from the agent's connection)
  inbound          : tools/call → pre_tool_call moderation → deny = MCP result isError, no backend call; transform = rewritten arguments
  backend          : app /mcp/ with the gateway shared secret
  outbound         : post_tool_call moderation on the result → deny = error result / transform = rewritten
```

### Invocation and authentication

The browser sends the shared **admin key** as `x-admin-key` to the app's management API. The
Playground endpoint then calls APIM with the selected tenant's product subscription key; external
callers use their own product key and do not need the app's admin key. APIM checks the input policy,
removes the subscription key, obtains an Entra token with its system-assigned managed identity, and
calls the Foundry Responses API with the mapped `agent_reference`. That identity has the Azure AI
User role on the Foundry account. APIM also uses managed identity to call Agent Controls.

When Foundry invokes an MCP tool, its per-agent project connection sends the tenant's APIM product
key back to `/mcp/<agent>`. APIM checks the tool call and adds a separate shared secret before
forwarding to the app's MCP server. The app uses its own managed identity to manage Foundry,
policies, Blob and APIM; these identities and keys serve different boundaries.

The admin key is a demo-wide shared secret, not a per-user Entra sign-in. It is generated during
provisioning, stored as a Container Apps secret, and retained by the UI in browser local storage.
Anyone holding it can administer the demo. An empty `APP_ADMIN_KEY` disables the app's admin check;
do not use that configuration for a shared deployment.

Other MCP methods (`initialize`, `tools/list`, notifications) pass through without moderation.

For one MCP `tools/call`, **pre-tool** enforcement happens in APIM's **inbound**
policy after receiving the request but before forwarding it to the tool server.
**Post-tool** enforcement happens in APIM's **outbound** policy after the server
has executed and responded but before the result returns to Foundry. These are
the two legs of the **same MCP HTTP exchange**, not two MCP requests. A pre-tool
block prevents execution; a post-tool block discards the result but cannot undo
execution. See the [explicit request/response sequence](apim-policies.md#one-mcp-request-two-gateway-stages)
for how the gateway waits for moderation and enforces each verdict.

The fragment `infra/policies/moderate.xml` builds the Unified Moderate request:
`policyId`, `source` (the point), `content`, and for tool points `toolName`, `toolCallId`,
`toolArguments`, `toolResultIsError`; `context` carries only `agentId` (`<tenant>/<agent>`),
`sessionId`, `sequence` and an `extensions` JSON string (tenant, gateway, APIM request ID). It maps
the response to `allow | deny | transform | error`, fails closed on any service error or
inconsistent verdict, and treats `400 "does not govern requested source"` as `allow` with reason
`not_governed`. Each decision is written as a metadata-only APIM `trace` (source `agent-controls`;
no message text; reasons outside the known reason codes become `redacted`, tools outside the
catalog `other`), which the Monitoring tab reads from Application
Insights, and posted one-way to the app's `/api/gateway/decisions` for the Playground feed.

### Agent ↔ policy mapping

A published policy is not attached to a Foundry agent, and the Foundry agent stores no policy
reference. The binding lives only in APIM, per tenant:

1. The app's store holds each agent's versions; the **active** version records the published
   `raiPolicies` name (`hosted.policy_name`).
2. `app/store/apim_sync.py` (`routing()`/`push()`) writes the named value
   `agent-policies-<tenant>` = base64 of JSON like this (synthetic):

   ```json
   {"kb-agent":      {"p": "contoso-retail-kb-agent-v1-89ab4567",      "v": 1, "f": "contoso-retail-kb-agent"},
    "support-agent": {"p": "contoso-retail-support-agent-v1-0123abcd", "v": 1, "f": "contoso-retail-support-agent"}}
   ```

   `p` is the `raiPolicies` name sent to Unified Moderate as `policyId`, `v` the version (copied into
   decision records), `f` the Foundry agent name APIM invokes. Only agents whose active version is
   published appear; others get 404.
3. `product.xml` decodes the tenant's named value into `routing`; `agents-invoke.xml` (body `agent`)
   and `mcp.xml` (path `/mcp/{agent}`) select the agent's entry as `route`; `moderate.xml` uses
   `route.p`. Activating another version rewrites the named value; nothing else changes.

   **Desired vs observed.** The app's store (`apim_sync.routing()`) is the *desired* mapping; APIM's
   named value is what the gateway actually uses. They can differ briefly (failed write, reconcile not
   yet run) or durably (missing ARM permission). `/api/coverage` reads the named value with a read-only
   ARM GET (`apim_sync.current()`) and reports per agent `desired` (bool), `gateway` = `routed` (matches),
   `differs` (other policy/version), `not_routed` (absent, 404) or `unknown` (not read: local run,
   permission or error), and `gateway_route` (the observed entry). `/api/apim/routing` returns both maps
   per tenant. The Tenants tab and the "routable" status card show app state only.

   To inspect the live mapping: the Overview table, `/api/apim/routing`, or
`az apim nv show -g <rg> --service-name <apim> --named-value-id agent-policies-<tenant>` and base64-decode
the value.

### What Agent Controls receives per call

One `POST {endpoint}/contentsafety/content:unifiedModerate?api-version=2026-09-01-preview` per point,
authenticated with APIM's managed identity. Synthetic examples:

```jsonc
// input — POST /agents/invoke {"agent":"support-agent","message":"Where is my order 1042?"}
{"policyId": "contoso-retail-support-agent-v1-0123abcd", "source": "input",
 "content": "Where is my order 1042?",
 "context": {"agentId": "contoso-retail/support-agent",
             "sessionId": "<previous_response_id, else the APIM request ID>", "sequence": 1,
             "extensions": "{\"tenant_id\":\"contoso-retail\",\"gateway\":\"apim\",\"apim_request_id\":\"<id>\"}"}}

// output — same request, after Foundry answers
{"policyId": "…", "source": "output", "content": "<final answer text>",
 "context": {"agentId": "contoso-retail/support-agent", "sessionId": "<same>", "sequence": 2, "extensions": "…"}}

// pre_tool_call — Foundry calls POST /mcp/support-agent tools/call
{"policyId": "…", "source": "pre_tool_call", "content": "{\"order_id\":\"1042\"}",
 "toolName": "get_order_status", "toolCallId": "mcp-<APIM request ID>",
 "context": {"agentId": "contoso-retail/support-agent", "sessionId": "<MCP request's APIM ID>", "sequence": 1, "extensions": "…"}}

// post_tool_call — the tool result (text parts joined); skipped when the result has no text
{"policyId": "…", "source": "post_tool_call", "content": "<tool result text>",
 "toolName": "get_order_status", "toolCallId": "mcp-<APIM request ID>",
 "toolArguments": "{\"order_id\":\"1042\"}", "toolResultIsError": false,
 "context": {"agentId": "contoso-retail/support-agent", "sessionId": "<same MCP request ID>", "sequence": 2, "extensions": "…"}}
```

Not sent as separate fields: subscription keys, the agent's instructions or model, earlier
conversation turns, or user identity. Message and tool content may themselves contain sensitive
data. Tool calls arrive as separate MCP requests, so their `sessionId` is the MCP request's APIM ID
and is not correlated with the invoke call. The tool names above are illustrative.

### Points not covered

`agent_startup`, `pre_model_call`, `post_model_call` and `agent_shutdown` happen inside Foundry and
never cross the gateway; hosted Unified Moderate documents only the four sources above. The policy
validator rejects manifests that govern them, so the UI cannot suggest coverage that does not exist.
Streaming responses are not supported: APIM must see the whole answer to moderate it.

## Foundry agents and MCP connections

Foundry calls an MCP tool at the **project connection's target URL**, not at the path of the tool's
`server_url`. The app therefore creates one connection per agent, `apim-<tenant>-<agent>`
(category `RemoteTool`, target `APIM /mcp/<agent>`, custom key `Ocp-Apim-Subscription-Key` = the
tenant's key), with an ARM PUT on the project before syncing the agent. Agent names in Foundry are
collision-safe (`<tenant>-<agent>`). Foundry caches connection credentials for about two minutes.

## Tenancy

- Tenant = APIM product + subscription key + its agents. Two seeded: `contoso-retail` (60 rpm),
  `fabrikam-finance` (30 rpm).
- The product policy sets the tenant; a caller's `x-tenant-id` is deleted.
- Agents are resolved only inside the tenant's routing: another tenant's agent is 404, a missing or
  wrong key is 401 (APIM).
- The MCP server is reachable only from APIM (shared secret header added by the API policy; the app
  rejects requests without it). Each agent's connection carries its own tenant's key, so a tool call
  for another tenant's agent is also 404.
- This demonstrates gateway-level isolation; it is not a production multi-tenant design (shared app,
  shared Foundry project, shared state).

## State and seeding

State is a single JSON document in Blob (or `.data/` locally) with a `schema` number. When the
schema changes, the state is reseeded from `app/policies/templates`. The deployed app
(`BOOTSTRAP_ON_STARTUP=true`) publishes any unpublished active version, syncs Foundry agents and
connections and writes the APIM routing at startup. Writes replace the whole document, so wait for
a new revision to be ready before admin writes during a deploy.
