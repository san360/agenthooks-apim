# Operations, findings and limits

## Infrastructure and networking

The workload-profile Container Apps environment uses a delegated `/23` subnet.
A separate subnet hosts the blob private endpoint. The private DNS zone
`privatelink.blob.core.windows.net` is linked to the VNet. Shared-key access,
anonymous blob access and storage public-network access are disabled.

The app's managed identity has Blob Data Contributor, ACR pull, Foundry inference/
agent access and Content Safety evaluation/policy publication roles. The developer
principal receives local development roles when supplied by azd. APIM's identity
calls Prompt Shields; clients do not receive model or safety credentials.

This layout also works in tenants that enforce storage public-network access off.
An existing non-VNet Container Apps environment cannot be converted in place. Migrate
to a differently named environment and update/recreate the application deliberately;
do not disable storage network protections to work around an initialization failure.
Azure deletions can continue after CLI timeouts: inspect provisioning state before
retrying operations. A VNet-enabled environment may create a managed infrastructure
resource group and additional networking costs.

The generated `.env` uses a local file backend so a laptop outside the VNet does not
need to reach private Blob. Deployed and local policy state are independent.

## API examples

For app administration and direct invocation:

```powershell
$headers = @{ 'x-admin-key' = $env:APP_ADMIN_KEY }
$body = @{ message = 'Where is order 1002?' } | ConvertTo-Json
Invoke-RestMethod "$env:APP_URL/api/tenants/contoso-retail/agents/support-agent/invoke" `
    -Method Post -Headers $headers -ContentType 'application/json' -Body $body
```

For a tenant client, obtain **only that tenant's** product-scoped APIM key securely:

```powershell
$headers = @{ 'Ocp-Apim-Subscription-Key' = $env:APIM_SUBSCRIPTION_KEY }
$body = @{ agent = 'support-agent'; message = 'Where is order 1002?' } | ConvertTo-Json
Invoke-RestMethod "$env:APIM_GATEWAY_URL/agents/invoke" `
    -Method Post -Headers $headers -ContentType 'application/json' -Body $body
```

Do not use APIM all-access or API-scoped subscriptions for tenant clients: these do
not establish a product tenant. The backend rejects missing tenant context. The app's
admin-only `/api/apim/invoke` helper reads subscription keys server-side; keys are not
sent to the browser. Direct access to `/api/gateway/*` without the gateway shared
secret is rejected.

## Monitoring

The host emits `invoke_agent`, `chat`, `execute_tool` and `agent_hooks.<point>` spans,
plus `agent_hooks.decisions`, `agent_hooks.latency` and `agent_hooks.runs` metrics.
Hook attributes include point, verdict/reason, tenant, agent, engine, sequence and
policy version; before/after hashes demonstrate transformations without payload text.
Use [monitoring.kql](monitoring.kql) in the Application Insights resource.

APIM diagnostics use W3C correlation. The UI helper injects the current OpenTelemetry
context into its outgoing gateway call, including when a browser request supplied no
trace header. Clients can also supply `traceparent`. Gateway and backend spans can
then be queried by the same operation ID instead of correlating timestamps alone.

App Insights ingestion is asynchronous. Recent UI records are in-memory and appear
immediately; traces/metrics may take several minutes. Queries are a starting point,
not provisioned alerts. Recommended alerts: engine errors, hosted-unavailable
warnings, deny-rate spikes by tenant, missing hook bindings, policy publication
failures, p95 evaluation latency and unusual tool/approval volume. Build durable
audit/approval storage before using these signals for compliance.

## Live-preview findings

- The demo uses ACS `0.4.0-alpha.1`, ARM `2026-11-15-preview`, and Unified Moderate
  `2026-09-01-preview`. Preview availability and behavior can change by region.
- Unified Moderate strictly validates content shapes. Startup must contain
  `tools_registered`; shutdown has a valid `reason`; model responses need
  `content`, `tool_calls`, `finish_reason`. Extra host fields belong in `extensions`.
- `context` accepts `agentId`, `sessionId`, `sequence`, and a JSON-encoded
  `extensions` string, not arbitrary top-level tenant/correlation fields.
- Responses `function_call_output` items are converted to hook-visible
  `role: tool` messages, then back to Responses items after policy evaluation.
- Hosted refund denial, approval, contact-field masking, input attack detection,
  external-email blocking and a negative startup tool-catalog check were observed.
  However, a negative shutdown rule depending on host metadata returned allow.
  Consequently this app always enforces the four undocumented lifecycle/model
  points locally, even when hosted mode is selected, and marks that routing in the
  timeline. It does not rely on experimental hosted support at those points.
- Local output PII uses Azure Language's redacted text. Hosted PII behavior is not
  assumed equivalent: a sample customer name was not masked by the hosted result.
  Deterministic tool-result masking independently covers email/phone fields.
- APIM Prompt Shields checks the user prompt. Retrieved-document injection is checked
  by the host at `post_tool_call`, not by the gateway. Classifier misses and false
  positives remain possible; Rego business limits are independent of those signals.
- Approving runs executes only fictitious tools and does not resume the model loop.
  The admin key is not a substitute for an authenticated approval authority.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Container fails during state load | Managed identity Blob role, private DNS resolution, endpoint approval and VNet wiring |
| Local run 401/403 from Azure | `az account show`, intended directory/subscription, role assignments and propagation |
| Hook denies with `engine_error` | Timeline message, configured endpoints, service status and preview access |
| Linux Rego loader reports `libatomic.so.1` missing | Use the supplied Dockerfile, which installs `libatomic1` for the native `regopy` library |
| Hosted policy missing | Publish the active version before selecting hosted mode |
| Foundry agent not found | Sync agent settings in Policies before using `foundry-agent` mode |
| APIM helper returns 403 | Inspect whether Prompt Shields rejected input or the subscription is invalid |
| Cross-tenant agent returns 404 | Expected: tenant resolution happens before agent lookup |
| Model refuses without a hook denial | Not proof of interception; use a different explicit prompt and inspect tool requests |

Use `az containerapp logs show` with the resource names from your environment for
startup diagnostics. Keep raw diagnostic output, prompts and generated URLs out of
the public repository.

## Cost and lifecycle

Calls are live and billable. `gpt-4.1-nano` is the low-cost default for this demo.
Annotating each input/output and each KB tool result adds safety/Language transactions;
hosted and hybrid modes can add further evaluations. APIM Consumption, Container Apps
with one minimum replica, ACR Basic, private endpoints, Log Analytics and Foundry
inference also contribute. Hybrid can duplicate classification cost. Check current
[model pricing](https://azure.microsoft.com/pricing/details/cognitive-services/openai-service/),
[Content Safety pricing](https://azure.microsoft.com/pricing/details/content-safety/)
and your subscription's regional offers; the demo does not promise a fixed price.

Stop local uvicorn with Ctrl+C. To remove an environment, review the resources and
use `azd down` yourself when ready; it is destructive and removes deployed state.
Local `.data`, `.env` and `.azure` may contain configuration, prompts or keys and
are ignored by Git. Never publish them or raw Azure test evidence.
