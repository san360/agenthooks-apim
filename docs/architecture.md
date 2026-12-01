# Architecture and enforcement boundaries

```mermaid
flowchart LR
    UI[Browser control plane] -->|admin key| APP[FastAPI hook host]
    CLIENT[API client] -->|tenant subscription key| APIM[APIM product policy]
    APIM --> SHIELD[Azure Prompt Shields]
    APIM -->|shared secret + product tenant| APP
    APP --> STORE[(Policy versions: private Blob)]
    APP --> LOCAL[Local Rego + real Azure annotators]
    APP --> HOSTED[Agent Controls Unified Moderate]
    APP -->|publish manifest + Rego via ARM| POLICY[raiPolicies / raiRegos]
    HOSTED --> POLICY
    APP -->|host-loop| MODEL[Foundry model deployment]
    APP -->|foundry-agent: Responses API| AGENT[Foundry prompt agents]
    APP --> TOOLS[Fictitious business tools]
    APP --> OTEL[OpenTelemetry]
    APIM --> INSIGHTS[Application Insights]
    OTEL --> INSIGHTS
```

The UI is a control plane for trusted administrators, not a tenant end-user portal.
It can manage every logical tenant. The APIM channel is the tenant-scoped data plane.
Container Apps reaches blob storage through private DNS and a private endpoint;
inference/safety/APIM endpoints remain public and authenticated with Entra identities.

The [Agent Hooks engineering article](https://commandline.microsoft.com/agent-hooks-framework-neutral-ai-governance-contract/)
motivates enforcement in the execution path rather than observe-only callbacks.
The [Agent Controls announcement](https://commandline.microsoft.com/introducing-agent-controls-an-enterprise-control-plane-for-agent-behavior/)
separates centrally managed decisions from host-side enforcement. This demo follows
those boundaries: a policy refusal must stop dispatch, transformed values must be
the consumed values, and hashes/versions make the evaluated action auditable. This
does not claim upstream conformance certification.

## Eight interception points

| Point | Canonical target | Example enforcement |
| --- | --- | --- |
| `agent_startup` | `$snap.agent_init` | Reject tools outside the catalog; require an approved model |
| `input` | `$snap.input` | Content Safety and Prompt Shields reject harmful/injection input |
| `pre_model_call` | `$snap.messages` | Reject oversized message lists |
| `post_model_call` | `$snap.response` | Reject unknown requested tools or parallel treasury actions |
| `pre_tool_call` | `$snap.tool_call.args` | Refund/transfer thresholds, approvals, email destinations |
| `post_tool_call` | `$snap.tool_result.value` | Mask contact fields; withhold poisoned retrieved documents |
| `output` | `$snap.output` | Harm blocking and Language PII redaction |
| `agent_shutdown` | `$snap.summary` | Audit flag when denial/tool-call budgets are exceeded |

Shutdown is after actions have happened: a deny flags the run; it cannot undo tools.
A denied tool is never dispatched, while a denied tool **result** cannot undo an
already executed operation. Transformations change what downstream steps consume.
An unbound point allows with `no_policy_bound`, visible in coverage and records.
Review bindings as well as policy logic.

The lifecycle targets follow the Agent Hooks schema:
`agent_init = {"tools_registered":[...]}` and
`summary = {"reason":"completed|error|cancelled"}`.
Host-only metadata (model, run mode, channel, counts) travels in `extensions`.
Local Rego sees it at `input.snapshot.extensions`.

All eight points are implemented in both app-owned run modes. For a registered
Foundry prompt agent, pre/post model hooks wrap each Responses round-trip, not hidden
model/tool execution inside Foundry. The app executes the registered function tools.
Server-side stored instructions and previous Responses context are not fully exposed
to the host's `pre_model_call` target. This is not a Foundry hosted-agent container
or an automatic instrumentation layer for unrelated agents.

## Evaluation choices

| Engine | Evaluation path | Availability behavior |
| --- | --- | --- |
| `local` | `regopy` evaluates manifest-selected Rego; Azure safety/shield/PII services annotate | Annotator/evaluator errors deny by default |
| `hosted` | Unified Moderate at its four documented sources; local Rego at lifecycle/model points | Missing publication or service/schema errors at hosted sources deny by default |
| `hybrid` | Local at all points; hosted at the four documented sources | Most restrictive verdict wins; if hosted fails, local verdict is used with `hosted_unavailable` |

Hybrid's hosted failure behavior is an explicit availability tradeoff, **not**
strict enforcement of both services during an outage. `on_error=continue` is a
separate, deliberate fail-open setting and is visibly flagged; leave it at `deny`.
The local evaluator is this project's implementation over `regopy`, not the upstream
ACS Python runtime. Artifact compatibility does not imply identical classifier results.

The hosted preview accepted spec-shaped events at all eight points during live
testing, but a negative shutdown-metadata check returned allow rather than the
expected deny. The current Learn documentation lists only `input`, `output`,
`pre_tool_call`, `post_tool_call` for Unified Moderate. Accordingly **all engine modes
enforce lifecycle/model points locally**, using the same active manifest/Rego, with
`hosted_not_applicable` visible in hosted/hybrid timelines. We do not rely on accepted
requests as proof of supported enforcement. Only input/output/tool targets support
hosted transformations.

## Versioning and publication

An agent has a list of immutable-in-the-UI versions and one `active_version`.
Editing produces a draft; Activate switches subsequent invocations, not in-flight
runs. Publish uploads version-qualified Rego resources, then a policy referencing
them. ARM resource names include tenant, agent, version and a digest of the manifest
and modules. Long names retain a hash suffix. Independent local/deployed stores
therefore cannot collide merely because they both have a different "version 1".

Activation and publication are distinct. Publish alone does not activate; activating
an unpublished version works locally but fails in hosted mode. Rollback activates
an earlier version; no service deletion is needed. The current demo assumes a single
policy writer; it does not implement distributed optimistic concurrency or validate
existing ARM resource contents on an idempotent republish.

## Logical multi-tenancy

The seeded topology is:

| Tenant | Agent | Policy |
| --- | --- | --- |
| `contoso-retail` | `support-agent` | Eight-point support controls |
| `contoso-retail` | `kb-agent` | Grounding and retrieved-document protection |
| `fabrikam-finance` | `treasury-agent` | Financial thresholds and stricter safety |

The host resolves an agent inside the selected tenant and selects that agent's active
policy. Foundry agent names and ARM policy names are tenant-qualified. APIM gives each
seeded tenant a product/subscription, sets `x-tenant-id` with `exists-action=override`,
and applies tenant throttling. Backend gateway endpoints require an APIM-only shared
secret. A caller-supplied tenant header must not choose another tenant.

This is **logical** isolation within one Azure subscription/project, identity and
state document. Tenant policy owners are not independent Azure principals. The admin
key can manage all tenants; compromising it or the app identity compromises all of
them. A custom tenant safety endpoint alone is not full isolation: policy resource
IDs, identities, network boundaries and storage partitions must also align.

Adding a tenant in the UI creates local application state, not an APIM product or a
separate Foundry project. Add its product/subscription and key mapping in infrastructure
before gateway use. For production use Entra authentication/authorization, per-tenant
RBAC and managed identities, validated endpoint allow-lists, separate resource/project
boundaries as appropriate, partitioned durable state and audited deployment pipelines.

## Approvals and privacy

An approval is a deny carrying approval metadata. The host stores the exact reviewed
context and binds it to a SHA-256 identity. Argument changes are refused, expired or
rejected approvals cannot execute, and approved pre-tool actions get a post-tool hook.
It is a demo admin workflow, not an identity-backed supervisor entitlement system.

Policy state persists to Blob in Azure or an atomic file replacement locally.
Approvals, synthetic transactions and the UI's recent-run/record buffers are in
memory and disappear on restart. The deployment intentionally caps replicas at one.
Scale-out requires durable approvals, atomic execution/idempotency and concurrent
version storage before increasing this limit.
Quiesce administrative writes during deployments: even with a one-replica limit,
old and new revisions can overlap during replacement. Whole-document Blob writes
have no ETag conflict protection and can overwrite changes made by another revision.
Wait for revision activation and drain in-flight writes before continuing the demo.

Hook records/spans contain decisions, tenant/agent IDs, versions, timings and content
hashes, not target payloads by default. Hashes are correlation identifiers, not
anonymization. Approval details can contain tool arguments. Models and safety services
receive prompt/target content; errors can contain service diagnostics. Do not enable
`AGENT_HOOKS_CAPTURE_CONTENT` with sensitive data, and apply retention/access controls
to logs even with capture off.
