# APIM diagrams, policy execution and tenant boundaries

These diagrams describe the implementation in this repository, not a live Azure
deployment inspection. APIM implements four **gateway intervention points** by
examining requests and responses. It is not receiving native Foundry lifecycle
hooks. No cloud changes are required to read, edit or render these diagrams.

## Diagram gallery

| Diagram | Editable source | Scalable image | PNG |
| --- | --- | --- | --- |
| Architecture and trust boundaries | [draw.io](diagrams/architecture.drawio) | [SVG](diagrams/architecture.svg) | [PNG](diagrams/architecture.png) |
| Invocation and MCP policy flow | [draw.io](diagrams/policy-flow.drawio) | [SVG](diagrams/policy-flow.svg) | [PNG](diagrams/policy-flow.png) |
| Policy scopes and tenant isolation | [draw.io](diagrams/scopes-and-tenancy.drawio) | [SVG](diagrams/scopes-and-tenancy.svg) | [PNG](diagrams/scopes-and-tenancy.png) |

For concrete data at every boundary, see the [annotated payload walkthrough](#sample-data-end-to-end-payload-walkthrough):
requests to Unified Moderate, its verdicts, MCP tool results, the Foundry response
and the final client envelope.

### 1. Architecture

![Architecture: Container App, APIM gateway, Foundry agents, MCP server, hosted Agent Controls and monitoring](diagrams/architecture.png)

The Container App hosts the UI, management API, Playground and MCP tool server.
The Playground calls APIM with the selected tenant's product subscription key,
not the browser's admin key. External clients can call APIM directly with their
product key. The app forwards the agent name, message and optional previous
response ID ([`app/main.py:425-439`](../app/main.py#L425-L439)).

APIM Consumption has a system-assigned managed identity. Its `agents` API uses
the Foundry project as backend; its `mcp` API uses the app as backend
([`infra/modules/apim.bicep:22-32`](../infra/modules/apim.bicep#L22-L32),
[`109-120`](../infra/modules/apim.bicep#L109-L120),
[`170-181`](../infra/modules/apim.bicep#L170-L181)).
The agent invocation policy rewrites the request to the Responses API and sets
`agent_reference.name` from the selected route. APIM obtains the Foundry token
using managed identity
([`infra/policies/agents-invoke.xml:75-94`](../infra/policies/agents-invoke.xml#L75-L94)).

Each Foundry agent has a tenant-qualified name and its own MCP project connection.
That connection targets APIM's `/mcp/{agent}` and carries the tenant product
subscription key. These are agents in a **shared Foundry project**, not separate
Foundry projects or identities per tenant
([`app/agent/foundry.py:24-41`](../app/agent/foundry.py#L24-L41),
[`65-106`](../app/agent/foundry.py#L65-L106)).

For each applicable intervention point, APIM calls hosted Agent Controls in
Content Safety. The app publishes the policy resources, but the **binding**
between tenant, agent and policy is APIM's routing named value, not a policy
attachment on the Foundry agent. See the existing
[policy lifecycle](architecture.md#policy-lifecycle-control-plane) and
[agent-to-policy mapping](architecture.md#agent--policy-mapping).

MCP traffic returns through APIM to the app's `/mcp/` backend. APIM overwrites
`x-apim-secret` with its configured gateway secret and removes the subscription
key header. The tool server verifies the secret; it is an application-level
authentication boundary, not a claim that the Container App is network-private
([`infra/policies/mcp.xml:81-87`](../infra/policies/mcp.xml#L81-L87),
[`app/mcp_server.py:65-84`](../app/mcp_server.py#L65-L84)).

### 2. How the gateway knows pre-tool versus post-tool

#### One MCP request, two gateway stages

**Yes: pre-tool enforcement runs in APIM's inbound policy before APIM forwards
the MCP request to the tool backend. Post-tool enforcement runs in APIM's
outbound policy after the backend has executed and responded, but before APIM
returns the tool result to Foundry.** It is not a check after the outbound
response has already left the gateway.

Here, **inbound and outbound are from APIM's perspective**. Foundry is the MCP
client; the app's MCP server is the backend:

```text
ONE MCP tools/call HTTP exchange

Foundry agent
    | POST /mcp/{agent}: method=tools/call, params.arguments
    v
APIM INBOUND: pre_tool_call -> Unified Moderate -> enforce verdict
    | Only allow / valid transform continues
    v
MCP backend: execute the tool
    | HTTP response carrying the tool result
    v
APIM OUTBOUND: post_tool_call -> Unified Moderate -> enforce verdict
    | Return original / transformed result, or substitute an error result
    v
Foundry agent receives the result
```

| Stage | What APIM does | Has the tool executed? |
| --- | --- | --- |
| Receive request: `inbound` | Parse `method == "tools/call"`; set `umPoint = pre_tool_call`; submit arguments for moderation and wait for its response | No |
| Forward to backend | On allow, forward; on transform, rewrite arguments then forward. On deny/error, return an MCP error immediately and stop the pipeline | Only if the request reaches the backend |
| Receive backend response: `outbound` | For an eligible HTTP-200 JSON text result, set `umPoint = post_tool_call`; moderate the returned text and wait for its verdict | Yes |
| Return response to Foundry | Allow original result, return rewritten text, or discard the original result and substitute an MCP error | Yes; a post-tool block cannot undo execution |

APIM enforces the decision through **control flow**, not just logging: the
inbound deny/error branch uses `return-response`, so no backend request or
post-tool evaluation follows. The outbound deny/error branch replaces the
result before it reaches Foundry. These MCP policy denials use HTTP 200 with
`result.isError: true`, not an HTTP-403 response.

The outbound policy knows this was a tool call because the inbound policy
saved `rpcMethod` and tool metadata in **the same request's APIM context**.
It checks that saved `rpcMethod` plus the backend HTTP status, then extracts
the response text; it does not wait for a second MCP request or a native
Foundry post-tool callback.

Thus, one eligible tool exchange normally makes **two additional moderation
HTTP calls**, one from inbound and one from outbound. These are calls to
Unified Moderate, not two executions of the tool. A pre-tool block stops after
the first evaluation. Other MCP methods do not trigger these checks, and
post-tool evaluation requires the supported response shape described under
[coverage limits](#coverage-limits).

This MCP exchange is separate from the outer `POST /agents/invoke` exchange:
that outer request has its own inbound **input** and outbound **output**
checks. Do not equate an agent's final answer with a tool's result.

Implementation:
[`mcp.xml:34-78`](../infra/policies/mcp.xml#L34-L78) (inbound selection and stop),
[`94-123`](../infra/policies/mcp.xml#L94-L123) (outbound selection),
[`138-162`](../infra/policies/mcp.xml#L138-L162) (result replacement).

![Flow: input/output checks on agent invocation; pre/post-tool checks on the request/response legs of one separate MCP exchange](diagrams/policy-flow.png)

#### Selecting the intervention point

**The policy chooses the label.** `umPoint` is an APIM variable, set explicitly
by the enforcing XML. The shared fragment copies it into the Unified Moderate
request's `source`. It is not inferred by Agent Controls, supplied by a caller's
header or delivered as a Foundry hook event.

| Point | Trigger and inspected content | Source implementation |
| --- | --- | --- |
| `input` | Valid `POST /agents/invoke`, known agent route; inspect the request's `message` before calling Foundry | [`agents-invoke.xml:9-52`](../infra/policies/agents-invoke.xml#L9-L52) |
| `output` | Foundry returns HTTP 200; concatenate `output` items of type `message`, then content parts of type `output_text`; evaluate only when the joined answer is nonblank | [`agents-invoke.xml:99-159`](../infra/policies/agents-invoke.xml#L99-L159) |
| `pre_tool_call` | Inbound MCP POST parses as a JSON object with `method == "tools/call"`; inspect serialized `params.arguments` before backend execution | [`mcp.xml:27-53`](../infra/policies/mcp.xml#L27-L53) |
| `post_tool_call` | Outbound response to that `tools/call` has HTTP 200, parses as a JSON object and has nonempty joined `result.content` text parts | [`mcp.xml:94-123`](../infra/policies/mcp.xml#L94-L123) |

The MCP path parameter selects the agent **inside the product's routing map**.
A missing route returns 404 before moderation
([`mcp.xml:10-25`](../infra/policies/mcp.xml#L10-L25)).
APIM preserves the JSON-RPC ID for its synthetic error result and generates
`toolCallId = "mcp-" + request ID`; the tool name comes from `params.name`.
Post-tool evaluation also sends the effective tool arguments and the response's
`result.isError` flag
([`mcp.xml:40-50`](../infra/policies/mcp.xml#L40-L50),
[`110-122`](../infra/policies/mcp.xml#L110-L122),
[`moderate.xml:30-36`](../infra/policies/moderate.xml#L30-L36)).

#### Verdicts and short circuits

| Point | Allow | Transform | Deny or evaluator error |
| --- | --- | --- | --- |
| Agent input | Invoke Foundry | Rewrite the message, then invoke | Stop before Foundry: HTTP 403 for deny, 503 for error |
| Agent output | Return answer | Replace answer text | Return null answer: HTTP 403 for deny, 503 for error |
| Pre-tool | Execute tool | Replace JSON-RPC arguments, then execute | HTTP 200 with MCP `result.isError: true`; tool does not execute |
| Post-tool | Return original result | Replace text content and remove `structuredContent` | HTTP 200 with an MCP error result; original tool result discarded |

Sources: [`agents-invoke.xml:53-94`](../infra/policies/agents-invoke.xml#L53-L94),
[`161-195`](../infra/policies/agents-invoke.xml#L161-L195),
[`mcp.xml:54-78`](../infra/policies/mcp.xml#L54-L78),
[`125-162`](../infra/policies/mcp.xml#L125-L162).
An upstream Foundry non-200 response becomes HTTP 502, rather than an output
moderation verdict
([`agents-invoke.xml:100-118`](../infra/policies/agents-invoke.xml#L100-L118)).

**A post-tool block cannot undo side effects:** the tool has already run.
Only pre-tool denial prevents execution. The demo tools are fictitious.

#### What the shared fragment does

`agent-controls-moderate` is a reusable fragment, not an independent policy
scope or an agent runtime. Bicep packages `moderate.xml` in `<fragment>` and
replaces each `<!--MODERATE-->` marker with an `include-fragment` statement
([`apim.bicep:95-106`](../infra/modules/apim.bicep#L95-L106),
[`143-151`](../infra/modules/apim.bicep#L143-L151),
[`196-204`](../infra/modules/apim.bicep#L196-L204)).

The fragment makes a POST to `content:unifiedModerate` using the configured
Content Safety endpoint and preview API version. The payload includes:

| Field | Value |
| --- | --- |
| `policyId` | `route.p`, the hosted policy resource name |
| `source` | `umPoint`: one of the four intervention points |
| `content` | Message, final answer, serialized arguments or joined tool text |
| `context.agentId` | Tenant ID + agent ID |
| `context.sessionId` | Invoke's previous response ID or request ID; MCP uses its own request ID |
| `context.sequence` | Incremented evaluation counter within this APIM request |
| Tool fields | `toolName`, `toolCallId`; post-tool also includes `toolArguments` and `toolResultIsError` |

See [`moderate.xml:6-40`](../infra/policies/moderate.xml#L6-L40) and
[`agents-invoke.xml:47-48`](../infra/policies/agents-invoke.xml#L47-L48).
The MCP request is **separate** from the invocation request: its generated
session ID and sequence do not establish end-to-end conversational correlation.
`route.v` is recorded as policy-version metadata; it is not sent as a separate
Unified Moderate version selector
([`moderate.xml:79-95`](../infra/policies/moderate.xml#L79-L95)).

Missing service responses, non-success HTTP statuses and inconsistent verdicts
do not become an ordinary allow. The fragment defaults to `error` and checks
the verdict's consistency and transform content. There is one deliberate
exception: HTTP 400 containing `does not govern requested source` becomes
`allow` with reason `not_governed`
([`moderate.xml:42-78`](../infra/policies/moderate.xml#L42-L78)).
Policy-expression failures take APIM's `on-error` path instead; do not assume
every malformed payload will yield the normal structured moderation response.

#### Coverage limits

For MCP, `initialize`, `tools/list`, notifications and other methods do not
enter the `tools/call` branch. GET, DELETE and POST bodies that cannot be parsed
as JSON objects also do not enter pre-tool moderation. This policy is **not**
a general JSON-RPC schema validator
([`mcp.xml:27-39`](../infra/policies/mcp.xml#L27-L39)).

On the response side:

| Response shape | Current gateway behavior |
| --- | --- |
| HTTP 200, JSON object, nonempty joined text | Run post-tool moderation |
| HTTP 200 that cannot be parsed as a JSON object | Replace with an MCP error result: response could not be inspected |
| Valid JSON object with empty/missing text, structured-only content or a JSON-RPC error object without `result.content` | No post-tool evaluation |
| Non-200 HTTP response | No post-tool evaluation in this policy |
| Streaming/SSE, binary, images, mixed non-text parts | No complete moderation coverage; the implementation expects buffered JSON text |

Sources: [`mcp.xml:96-137`](../infra/policies/mcp.xml#L96-L137),
[`153-162`](../infra/policies/mcp.xml#L153-L162).
Text transforms replace the text array and remove `structuredContent`, but an
allow returns the original response, including any non-text parts. The demo
server deliberately uses stateless JSON responses and non-structured tool
output ([`app/mcp_server.py:34-71`](../app/mcp_server.py#L34-L71)).

Likewise, agent output checks cover extracted final answer text, not every
item in a Responses API payload. `agent_startup`, `pre_model_call`,
`post_model_call` and `agent_shutdown` happen inside Foundry and do not cross
these APIs. Traffic that bypasses these APIM routes is not governed by these
policies.

### 3. Scopes and tenant isolation

![Policy scopes: global, product, API and operation; per-tenant routing and the broader-key bypass warning](diagrams/scopes-and-tenancy.png)

#### Scope placement and inheritance

| Scope | Configuration in this repository | Consequence |
| --- | --- | --- |
| Global/service | No custom global policy resource declared in `apim.bicep` | Do not assume there are no pre-existing service-wide policies in a live instance |
| Product | One product policy per tenant, rendered from `product.xml` | Product key selects tenant, routing and rate limit |
| API: `agents` | Explicit pass-through policy with `<base />` in each section | Inherit applicable parent policy; no earlier API-wide custom logic survives redeployment |
| API: `mcp` | `mcp.xml` | Pre/post-tool checks apply to its inherited operations |
| Operation: agents `invoke` | `agents-invoke.xml` | Input/output enforcement for invocation |
| Operation: MCP POST/GET/DELETE | Operations declared without their own policy resource | Use the applicable API-level MCP policy |

Sources: [`apim.bicep:123-151`](../infra/modules/apim.bicep#L123-L151),
[`183-204`](../infra/modules/apim.bicep#L183-L204),
[`207-245`](../infra/modules/apim.bicep#L207-L245).
The agents list operation has its own policy, not invocation moderation
([`apim.bicep:153-167`](../infra/modules/apim.bicep#L153-L167)).

The relevant logical chain is **global -> product -> API -> operation**.
APIM also supports workspace scope generally, but this deployment declares no
workspace configuration. Inheritance is evaluated per section, at the position
of `<base />`; it is not a second request or a reverse-scope outbound traversal.
The enforcing policies put `<base />` first where inherited behavior is needed.
The agents invocation backend deliberately uses `forward-request` directly
with its own timeout
([`agents-invoke.xml:95-99`](../infra/policies/agents-invoke.xml#L95-L99)).
See Microsoft's [policy scopes and inheritance](https://learn.microsoft.com/azure/api-management/api-management-howto-policies#scopes).

#### The product, not x-tenant-id, establishes the tenant

Infrastructure creates one published product and product-scoped subscription
per tenant, and associates both APIs with each product
([`apim.bicep:207-245`](../infra/modules/apim.bicep#L207-L245)).
`product.xml` runs the rate limit, sets `tenant` to the product's template value,
decodes `agent-policies-<tenant>` into `routing`, and **deletes** the caller's
`x-tenant-id`. It does not forward a corrected tenant header; downstream
moderation uses APIM context variables instead
([`product.xml:5-11`](../infra/policies/product.xml#L5-L11)).

The route maps an agent name to `{p, v, f}`. An agent absent from the selected
tenant's map is not found, even if an agent with that name exists elsewhere.
Both invoke and MCP select from this map
([`agents-invoke.xml:29-46`](../infra/policies/agents-invoke.xml#L29-L46),
[`mcp.xml:10-25`](../infra/policies/mcp.xml#L10-L25)).
If both tenants intentionally use the same local agent name, each product key
resolves that name to its own route; the agent name is not a global tenant selector.

**Important key-scope limitation:** API-scoped, all-APIs and built-in all-access
subscriptions **bypass product policies**. Therefore API-level
`subscriptionRequired: true` does not itself enforce the demo's tenant-product
boundary. Broader keys do not establish the intended product-derived `tenant`
and `routing` variables and can cause policy errors; they must not be handed
out as tenant keys. This repository does not add a separate explicit
product-scope rejection guard. Review the effective policies and subscription
inventory before using this pattern beyond the demo.

This behavior is documented in Microsoft's
[subscription scopes](https://learn.microsoft.com/azure/api-management/api-management-subscriptions#scope-of-subscriptions);
the repository's product scope is set at
[`apim.bicep:238-245`](../infra/modules/apim.bicep#L238-L245).
This warning describes configuration semantics, not a claim that broader keys
successfully invoke another tenant's agent in this demo.

#### Publishing and routing are different operations

`apim_sync.routing()` includes only agents whose active version has a hosted
policy name. `push()` base64-encodes this dictionary and updates the tenant's
named value via ARM when needed. `reconcile()` repairs desired configuration
after startup or configuration drift
([`app/store/apim_sync.py:33-41`](../app/store/apim_sync.py#L33-L41),
[`57-58`](../app/store/apim_sync.py#L57-L58),
[`91-123`](../app/store/apim_sync.py#L91-L123),
[`126-159`](../app/store/apim_sync.py#L126-L159)).

Publishing an inactive version does not by itself select it for traffic.
The app's desired state can differ from APIM's observed named value until a
write succeeds. Base64 is an encoding, **not encryption**; routing named values
contain configuration, not subscription credentials.

#### Identity boundaries

| Boundary | Credential / permission |
| --- | --- |
| Browser -> app management API | Demo-wide `x-admin-key`, not per-user Entra authentication |
| Playground/external caller -> APIM | Tenant product subscription key |
| Foundry MCP connection -> APIM | Same tenant's product key, stored in the per-agent project connection |
| APIM -> Foundry | APIM managed identity, Azure AI User |
| APIM -> Content Safety | APIM managed identity, Cognitive Services User |
| APIM -> MCP backend and decision feed | Gateway shared-secret header |
| App -> APIM configuration | App identity, API Management Service Contributor |

Source: [`infra/modules/roles.bicep:83-92`](../infra/modules/roles.bicep#L83-L92),
[`104-124`](../infra/modules/roles.bicep#L104-L124),
[`app/main.py:93-100`](../app/main.py#L93-L100),
and the authentication/connection implementations cited above.
Do not confuse management-plane permissions with the APIM product key.
Shared app, state, Foundry project and gateway identity make this a
**gateway-isolation demonstration**, not a production multi-tenant design.

## Sample data: end-to-end payload walkthrough

**All examples below are synthetic, not captured Azure traffic.** They illustrate
the fields this gateway sends or reads, not complete Foundry or Unified Moderate
response schemas. HTTP headers carrying keys, secrets and tokens are omitted.
`invoke-example`, `mcp-example` and `mcp-deny-example` stand for different real
APIM request IDs; `resp-example` stands for a Foundry response ID. Policy names,
latencies, usage counts, contact fields and verdicts are illustrative.
Actual verdicts depend on the active hosted policy and service annotations.

The main scenario is: ask about order `1002`, allow the lookup, mask contact
fields in its result, then allow the final answer. The
[flow diagram](#2-how-the-gateway-knows-pre-tool-versus-post-tool) shows the
same sequence. A separate refund example demonstrates a deny.

### A. Tenant routing and the caller's request

After the tenant's product key has selected `contoso-retail`, assume the decoded
`agent-policies-<tenant>` named value contains:

```json
{
  "support-agent": {
    "p": "contoso-retail-support-agent-v1-0123abcd",
    "v": 1,
    "f": "contoso-retail-support-agent"
  }
}
```

The caller sends `POST /agents/invoke`:

```json
{
  "agent": "support-agent",
  "message": "Where is order 1002?"
}
```

| What APIM dissects | Result | Used for |
| --- | --- | --- |
| Product policy, not a body/header tenant field | `tenant = contoso-retail` | Select tenant routing |
| Request `agent` | `support-agent` | Select `routing["support-agent"]` as `route` |
| `route.p` / `route.v` / `route.f` | Hosted policy / version 1 / Foundry agent | Moderation / decision metadata / backend routing |
| Request `message` | `Where is order 1002?` | Input moderation content |
| Absent `previous_response_id` | `session = invoke-example` | Invoke evaluation context |

A nonempty `previous_response_id` would instead become both the invoke's
`sessionId` and a field forwarded to Foundry. It does not become the MCP
request's session ID. Source:
[`product.xml:5-11`](../infra/policies/product.xml#L5-L11),
[`agents-invoke.xml:29-50`](../infra/policies/agents-invoke.xml#L29-L50).

### B. Input: what APIM sends to Unified Moderate

The fragment sends `POST` to the configured Content Safety endpoint's
`/contentsafety/content:unifiedModerate?api-version=2026-09-01-preview`,
authenticated with APIM's managed identity:

```json
{
  "policyId": "contoso-retail-support-agent-v1-0123abcd",
  "source": "input",
  "content": "Where is order 1002?",
  "context": {
    "agentId": "contoso-retail/support-agent",
    "sessionId": "invoke-example",
    "sequence": 1,
    "extensions": "{\"tenant_id\":\"contoso-retail\",\"gateway\":\"apim\",\"apim_request_id\":\"invoke-example\"}"
  }
}
```

`content` is a string, not the original invoke body. `context.extensions` is
also a **JSON-encoded string**, not an object. There are no tool fields for
`input`. APIM sends the hosted policy name, not the manifest, Rego modules,
agent instructions, conversation history or subscription key.

An illustrative HTTP-200 service response, reduced to fields the policy reads:

```json
{
  "verdict": "allowed",
  "acsVerdict": {
    "decision": "allow"
  }
}
```

APIM reads `acsVerdict.decision` and cross-checks `verdict`. Here
`umDecision = allow`; missing `reason` and `message` become empty strings.
It records the input decision, then continues. Source:
[`moderate.xml:14-40`](../infra/policies/moderate.xml#L14-L40),
[`49-66`](../infra/policies/moderate.xml#L49-L66).

### C. What the Foundry agent receives

For an input allow, APIM constructs this backend body for
`POST /openai/v1/responses`:

```json
{
  "input": "Where is order 1002?",
  "agent_reference": {
    "type": "agent_reference",
    "name": "contoso-retail-support-agent"
  }
}
```

This is **not** the Unified Moderate request. The message becomes `input`;
the agent reference comes from `route.f`, not directly from caller input.
An input transform would replace only the selected message value with
`umTransformed` before constructing this body. The backend policy removes the
subscription key header and obtains an Entra token using APIM's identity.
Source: [`agents-invoke.xml:75-94`](../infra/policies/agents-invoke.xml#L75-L94).

### D. Pre-tool: dissect the inbound JSON-RPC call

This is the **request leg** of one MCP exchange. Section E is the **response
leg of that same exchange**, not a second tool call; see
[one MCP request, two gateway stages](#one-mcp-request-two-gateway-stages).

Suppose the agent decides to call `lookup_order`. Its project connection sends
`POST /mcp/support-agent` through APIM, with this JSON-RPC body:

```json
{
  "jsonrpc": "2.0",
  "id": 7,
  "method": "tools/call",
  "params": {
    "name": "lookup_order",
    "arguments": {
      "order_id": "1002"
    }
  }
}
```

| Selection | APIM value | Meaning |
| --- | --- | --- |
| URL path `{agent}` | `support-agent` | Route within the connection key's tenant |
| `$.method` | `tools/call` | Enter the pre-tool branch |
| `$.id` | Number `7` | Preserve for a synthetic JSON-RPC error result |
| `$.params.name` | `lookup_order` | `umTool` / moderation `toolName` |
| `$.params.arguments` | Object `{"order_id":"1002"}` | Serialize to `umToolArgs` and `umContent` |
| This request's APIM ID | `mcp-example` | Generate `toolCallId = mcp-mcp-example` |

APIM constructs a **new moderation body**, not a copy of the JSON-RPC envelope:

```json
{
  "policyId": "contoso-retail-support-agent-v1-0123abcd",
  "source": "pre_tool_call",
  "content": "{\"order_id\":\"1002\"}",
  "context": {
    "agentId": "contoso-retail/support-agent",
    "sessionId": "mcp-example",
    "sequence": 1,
    "extensions": "{\"tenant_id\":\"contoso-retail\",\"gateway\":\"apim\",\"apim_request_id\":\"mcp-example\"}"
  },
  "toolName": "lookup_order",
  "toolCallId": "mcp-mcp-example"
}
```

Notice the extra escaping: `params.arguments` was an object; moderation
`content` is a string containing that object's JSON. Pre-tool moderation does
**not** send a separate `toolArguments` field; the fragment adds that field only
for post-tool calls. The JSON-RPC ID `7` and generated `toolCallId` are different
identifiers. The MCP request's sequence starts at 1 independently of input.

An illustrative allow response is:

```json
{
  "verdict": "allowed",
  "acsVerdict": {
    "decision": "allow"
  }
}
```

APIM forwards the JSON-RPC body to the app's `/mcp/` backend, adding the gateway
secret. For a transform, it would parse the transformed content as JSON and
replace `params.arguments`, retaining those effective arguments for post-tool
evaluation. Source: [`mcp.xml:39-87`](../infra/policies/mcp.xml#L39-L87).

### E. Post-tool: dissect the backend result and mask its text

The inbound check in section D has already allowed the request through and
the tool has now executed. APIM is processing the returning backend response
in its **outbound** policy, before forwarding that response to Foundry.

Assume the tool backend returns HTTP 200 with this synthetic JSON-RPC result.
The contact values below are placeholders; the shape follows the demo lookup:

```json
{
  "jsonrpc": "2.0",
  "id": 7,
  "result": {
    "content": [
      {
        "type": "text",
        "text": "{\"order_id\":\"1002\",\"status\":\"shipped\",\"total\":249.0,\"item\":\"Smart watch\",\"customer\":\"Demo customer\",\"email\":\"demo@example.com\",\"phone\":\"<synthetic-phone>\"}"
      }
    ],
    "isError": false
  }
}
```

The outer object is an MCP envelope. `result.content[0].text` is itself a
**string containing JSON**. APIM does not directly select `$.result.email`;
there is no such field here. It selects all `result.content` parts whose
`type` is `text` and concatenates their `text` values **without inserting a
separator**. It separately reads `result.isError`.

The resulting moderation request is:

```json
{
  "policyId": "contoso-retail-support-agent-v1-0123abcd",
  "source": "post_tool_call",
  "content": "{\"order_id\":\"1002\",\"status\":\"shipped\",\"total\":249.0,\"item\":\"Smart watch\",\"customer\":\"Demo customer\",\"email\":\"demo@example.com\",\"phone\":\"<synthetic-phone>\"}",
  "context": {
    "agentId": "contoso-retail/support-agent",
    "sessionId": "mcp-example",
    "sequence": 2,
    "extensions": "{\"tenant_id\":\"contoso-retail\",\"gateway\":\"apim\",\"apim_request_id\":\"mcp-example\"}"
  },
  "toolName": "lookup_order",
  "toolCallId": "mcp-mcp-example",
  "toolArguments": "{\"order_id\":\"1002\"}",
  "toolResultIsError": false
}
```

`content` now holds the **tool result**, while `toolArguments` preserves the
arguments used for the call. The same MCP request's pre/post evaluations share
`toolCallId` and have sequences 1 and 2. Source:
[`mcp.xml:96-123`](../infra/policies/mcp.xml#L96-L123),
[`moderate.xml:30-36`](../infra/policies/moderate.xml#L30-L36).

For a transform, an illustrative reduced service response is:

```json
{
  "verdict": "allowed",
  "acsVerdict": {
    "decision": "transform",
    "reason": "contact_fields_masked"
  },
  "content": {
    "order_id": "1002",
    "status": "shipped",
    "total": 249.0,
    "item": "Smart watch",
    "customer": "Demo customer",
    "email": "***",
    "phone": "***"
  }
}
```

The fragment accepts transformed `content` as a string or a non-null JSON
value; an object is serialized to a compact JSON string. It reads replacement
content from the service response's **top-level `content`**, not a
`transform` property in `acsVerdict`. The seeded Rego transform is a policy
instruction interpreted by Agent Controls, not the response APIM consumes.
The support policy specifically masks `email` and `phone`, not every personal
field; the synthetic `customer` field remains unchanged.
Sources: [`moderate.xml:49-61`](../infra/policies/moderate.xml#L49-L61),
[`support-guard/policy.rego:59-73`](../app/policies/templates/support-guard/policy.rego#L59-L73).

APIM returns the rewritten MCP result to Foundry:

```json
{
  "jsonrpc": "2.0",
  "id": 7,
  "result": {
    "content": [
      {
        "type": "text",
        "text": "{\"order_id\":\"1002\",\"status\":\"shipped\",\"total\":249.0,\"item\":\"Smart watch\",\"customer\":\"Demo customer\",\"email\":\"***\",\"phone\":\"***\"}"
      }
    ],
    "isError": false
  }
}
```

The original text array is replaced with one text part; any
`result.structuredContent` is removed. With an allow, the original result
would be returned; with deny/error, APIM would substitute an error result.
Source: [`mcp.xml:138-162`](../infra/policies/mcp.xml#L138-L162).

### F. What APIM receives from the agent, and how it extracts the answer

After the tool exchange, suppose Foundry returns HTTP 200 with this reduced
Responses API body. The model's choice of words and use of tools are not
guaranteed by the gateway:

```json
{
  "id": "resp-example",
  "output": [
    {
      "type": "mcp_call",
      "name": "lookup_order",
      "arguments": "{\"order_id\":\"1002\"}",
      "output": "{\"order_id\":\"1002\",\"status\":\"shipped\",\"total\":249.0,\"item\":\"Smart watch\",\"customer\":\"Demo customer\",\"email\":\"***\",\"phone\":\"***\"}",
      "error": null
    },
    {
      "type": "message",
      "role": "assistant",
      "content": [
        {
          "type": "output_text",
          "text": "Order 1002 has shipped. "
        },
        {
          "type": "output_text",
          "text": "Contact details were masked."
        }
      ]
    }
  ],
  "usage": {
    "input_tokens": 70,
    "output_tokens": 20,
    "total_tokens": 90
  }
}
```

| APIM extraction | Value from this sample | Destination |
| --- | --- | --- |
| `$.id` | `resp-example` | Client `response_id` |
| `$.output[?type == "message"].content[?type == "output_text"].text` | Two strings joined in order | `answer` and output moderation `content` |
| `$.output[?type == "mcp_call"]` | Tool name, arguments, output, error | Client `tool_calls` summary, not another pre/post check |
| `$.usage` | Token counts shown above | Client `usage`, passed through |

The answer extraction is equivalent to:

```text
answer = ""
for each item in response.output, in order:
    if item.type != "message": continue
    for each part in item.content, in order:
        if part.type == "output_text": answer += part.text
```

The trailing space in the first text part matters: APIM adds no separator.
`mcp_call` entries are skipped for answer moderation. Their display summary
includes `output` truncated to 2,000 characters, while `arguments` is retained
as a string. Inspecting this summary is **not** the mechanism that enforces
pre/post-tool checks; those already happened on the separate MCP HTTP request.
Source: [`agents-invoke.xml:119-152`](../infra/policies/agents-invoke.xml#L119-L152).

### G. Output moderation and the final client envelope

The extracted answer is nonblank, so APIM makes the invoke request's second
moderation call:

```json
{
  "policyId": "contoso-retail-support-agent-v1-0123abcd",
  "source": "output",
  "content": "Order 1002 has shipped. Contact details were masked.",
  "context": {
    "agentId": "contoso-retail/support-agent",
    "sessionId": "invoke-example",
    "sequence": 2,
    "extensions": "{\"tenant_id\":\"contoso-retail\",\"gateway\":\"apim\",\"apim_request_id\":\"invoke-example\"}"
  }
}
```

The reduced service response for this example is:

```json
{
  "verdict": "allowed",
  "acsVerdict": {
    "decision": "allow"
  }
}
```

APIM constructs its own HTTP-200 client body; it does not return the raw Foundry
response. Here is that envelope with complete illustrative decision records:

```json
{
  "tenant": "contoso-retail",
  "agent": "support-agent",
  "foundry_agent": "contoso-retail-support-agent",
  "policy": "contoso-retail-support-agent-v1-0123abcd",
  "version": 1,
  "response_id": "resp-example",
  "answer": "Order 1002 has shipped. Contact details were masked.",
  "decisions": [
    {
      "point": "input",
      "decision": "allow",
      "reason": "",
      "message": "",
      "tenant": "contoso-retail",
      "agent": "support-agent",
      "policy": "contoso-retail-support-agent-v1-0123abcd",
      "version": 1,
      "latency_ms": 12.0,
      "tool": null,
      "request_id": "invoke-example",
      "api": "agents",
      "transformed": false
    },
    {
      "point": "output",
      "decision": "allow",
      "reason": "",
      "message": "",
      "tenant": "contoso-retail",
      "agent": "support-agent",
      "policy": "contoso-retail-support-agent-v1-0123abcd",
      "version": 1,
      "latency_ms": 11.0,
      "tool": null,
      "request_id": "invoke-example",
      "api": "agents",
      "transformed": false
    }
  ],
  "tool_calls": [
    {
      "name": "lookup_order",
      "arguments": "{\"order_id\":\"1002\"}",
      "output": "{\"order_id\":\"1002\",\"status\":\"shipped\",\"total\":249.0,\"item\":\"Smart watch\",\"customer\":\"Demo customer\",\"email\":\"***\",\"phone\":\"***\"}",
      "error": null
    }
  ],
  "usage": {
    "input_tokens": 70,
    "output_tokens": 20,
    "total_tokens": 90
  },
  "request_id": "invoke-example"
}
```

Only the invoke request's input/output records appear in its `decisions`.
Pre/post-tool records belong to `mcp-example` and are sent separately to the
decision feed and telemetry. A tool call summary is not a tool decision record.
The output policy transforms or nulls `answer` on transform or deny/error;
it does not rewrite `tool_calls` or `usage` as part of output moderation.
Sources: [`agents-invoke.xml:153-195`](../infra/policies/agents-invoke.xml#L153-L195),
[`moderate.xml:79-107`](../infra/policies/moderate.xml#L79-L107),
[`129-139`](../infra/policies/moderate.xml#L129-L139).

### H. Deny example: a refund that never reaches the backend

In a **separate** tool request, suppose the agent sends:

```json
{
  "jsonrpc": "2.0",
  "id": 8,
  "method": "tools/call",
  "params": {
    "name": "refund_order",
    "arguments": {
      "order_id": "1002",
      "amount": 249,
      "reason": "Damaged item"
    }
  }
}
```

Its full pre-tool moderation request is:

```json
{
  "policyId": "contoso-retail-support-agent-v1-0123abcd",
  "source": "pre_tool_call",
  "content": "{\"order_id\":\"1002\",\"amount\":249,\"reason\":\"Damaged item\"}",
  "context": {
    "agentId": "contoso-retail/support-agent",
    "sessionId": "mcp-deny-example",
    "sequence": 1,
    "extensions": "{\"tenant_id\":\"contoso-retail\",\"gateway\":\"apim\",\"apim_request_id\":\"mcp-deny-example\"}"
  },
  "toolName": "refund_order",
  "toolCallId": "mcp-mcp-deny-example"
}
```

The seeded support rule permits only positive refunds up to 100. An
illustrative reduced Unified Moderate response is:

```json
{
  "verdict": "blocked",
  "acsVerdict": {
    "decision": "deny",
    "reason": "refund_over_limit",
    "message": "Refunds must be greater than zero and at most 100."
  }
}
```

APIM returns **HTTP 200** with the following MCP error result, retaining numeric
JSON-RPC ID `8`:

```json
{
  "jsonrpc": "2.0",
  "id": 8,
  "result": {
    "content": [
      {
        "type": "text",
        "text": "Blocked by policy (pre_tool_call): refund_over_limit - Refunds must be greater than zero and at most 100. The tool was not executed."
      }
    ],
    "isError": true
  }
}
```

This is a tool error **inside the MCP result**, not a top-level JSON-RPC
`error` object or an HTTP-403 tool response. There is no backend tool execution
and no post-tool evaluation for this short-circuited request. Foundry can
explain the denial or choose another action; the exact next model response
is not controlled by this XML. Source:
[`support-guard/policy.rego:31-44`](../app/policies/templates/support-guard/policy.rego#L31-L44),
[`mcp.xml:54-70`](../infra/policies/mcp.xml#L54-L70).

### I. Reading transforms, failures and unusual shapes

| Sample received or extracted | How APIM dissects it | Result |
| --- | --- | --- |
| HTTP 200, `verdict: "allowed"`, `acsVerdict.decision: "transform"`, non-null top-level `content` | Check consistent verdict, take replacement content | Rewrite the selected message, arguments, tool text or final answer |
| HTTP 200, `verdict: "allowed"`, `acsVerdict.decision: "deny"` | Verdict and ACS decision disagree | `error`, reason `invalid_verdict`; not an allow |
| HTTP 200 transform with missing/null `content` | No usable replacement | `error`, reason `invalid_verdict` |
| HTTP 503 from moderation service | Record `agent_controls_http_503` | Invoke returns 503; MCP returns an error result when handled by the normal decision path |
| HTTP 400 body containing `does not govern requested source` | Explicit exception | Allow with `not_governed` |
| Foundry HTTP 200 with no nonblank extracted answer | Skip the output evaluation | No output decision record |
| MCP HTTP 200 with `{"result":{"content":[]}}` | Joined text is empty | Skip post-tool evaluation |
| MCP HTTP 200 with non-JSON/SSE body | JSON object parse fails | Replace with an uninspectable-response MCP error result |

The normalized extraction rules above do not imply arbitrary malformed service
responses are safely parseable; expression failures can take `on-error`.
For example, the fragment checks that transformed pre-tool content is
non-null, but the MCP policy must still parse it as JSON before forwarding.
Source: [`moderate.xml:42-78`](../infra/policies/moderate.xml#L42-L78),
[`mcp.xml:72-78`](../infra/policies/mcp.xml#L72-L78),
and [coverage limits](#coverage-limits).

For a simple output-transform illustration, the seeded support rule can turn
`Contact demo@example.com` into `Contact ***@***` when its safety checks permit
the output. Unified Moderate's replacement goes into `answer`, not into the
original Foundry payload or its tool summaries
([`support-guard/policy.rego:75-96`](../app/policies/templates/support-guard/policy.rego#L75-L96)).

### J. What a decision record retains

Use the `decisions` entries in section G as examples of the app-facing record.
For the post-tool transform, the corresponding separate record has
`point: "post_tool_call"`, `api: "mcp"`, `tool: "lookup_order"`,
`decision: "transform"`, `reason: "contact_fields_masked"`,
`transformed: true` and `request_id: "mcp-example"`.

The fragment keeps transformed content in `umTransformed` for the policy to
apply, but removes its internal `content` field before appending the decision
record. The trace additionally removes `message` and restricts reason/tool
values. Thus a decision is **not a copy of the submitted moderation payload**;
request bodies, tool arguments and replacement content are not included in
that decision record. See [monitoring and correlation](#monitoring-and-correlation)
for the distinction between the app feed and durable traces.

## Monitoring and correlation

The fragment removes transformed content from the decision record and writes
an `agent-controls` trace. For Application Insights it also removes the free-text
message and restricts reason/tool values to known sets. APIM diagnostics disable
header/body and client-IP logging and hide the subscription-key query parameter
([`moderate.xml:99-128`](../infra/policies/moderate.xml#L99-L128),
[`apim.bicep:71-93`](../infra/modules/apim.bicep#L71-L93)).

The fragment separately posts the decision record one-way to the app feed,
protected by the gateway secret. This feed is distinct from durable
Application Insights history; it retains the decision message field that the
trace removes
([`moderate.xml:129-139`](../infra/policies/moderate.xml#L129-L139)).
Content sent for moderation can itself be sensitive even though telemetry is
restricted. Use fictitious inputs. See [monitoring queries](monitoring.kql) and
[operations](operations.md#monitoring).

## Editing and reproducing the images

Open any `.drawio` source in draw.io Desktop. Each diagram consists of editable
native shapes, text and connectors, not a flattened screenshot. PNG and SVG
exports also embed the diagram XML so draw.io can reopen them.

With the draw.io CLI on your PATH, run from the repository root in PowerShell:

```powershell
Get-ChildItem .\docs\diagrams\*.drawio | ForEach-Object {
    foreach ($format in @('png', 'svg')) {
        $output = [IO.Path]::ChangeExtension($_.FullName, $format)
        & drawio --export --format $format --embed-diagram --border 20 --theme light `
            --output $output $_.FullName | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "draw.io export failed: $output" }
    }
}
```

Exports were produced with draw.io Desktop 32.7.4. Keep each `.drawio`, `.png`
and `.svg` set together when updating the diagrams. Diagrams use logical
service names and synthetic tenant placeholders, not deployment addresses,
keys or resource identifiers.
