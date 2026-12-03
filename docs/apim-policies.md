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

![Flow: input and output checks on agent invocation, with pre-tool and post-tool checks on separate MCP requests](diagrams/policy-flow.png)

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
