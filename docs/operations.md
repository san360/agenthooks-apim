# Operations, findings and limits

## Infrastructure

- Container Apps environment with workload profiles on a delegated `/23` subnet; Blob storage is
  private (private endpoint + `privatelink.blob.core.windows.net` zone, no public network access,
  no shared keys). Foundry, Content Safety, ACR and APIM are public endpoints with Entra ID auth.
- **Identities and roles**
  - App identity: Blob Data Contributor, AcrPull, Foundry user/contributor (agents and project
    connections), Content Safety contributor (publish `raiPolicies`/`raiRegos`), API Management
    contributor on the APIM service (named values).
  - APIM system identity: Cognitive Services user on the Content Safety account (Unified Moderate)
    and Foundry user (Responses API).
  - Developer principal (from azd): the same data-plane roles for local runs.
- **Secrets**: the APIM → app shared secret, the admin key and the tenant subscription keys
  (read from APIM at deploy time) are Container Apps secrets. Tenant keys and the APIM → app secret
  do not reach the browser; the admin key entered in the UI is retained in browser local storage.
  It is a demo-wide shared secret, not per-user authentication. An empty `APP_ADMIN_KEY` disables
  the admin check. No model or safety keys exist (Entra ID only).
- The Foundry project connections `apim-<tenant>-<agent>` are created by the app, not by Bicep.

### Redeploy safety

A repeated `azd provision` or `azd up` keeps the live runtime and security settings:

- **App image.** azd sets `SERVICE_WEB_RESOURCE_EXISTS` before provisioning. When the app exists,
  `infra/modules/app-image.bicep` reads the image it runs and the template reapplies that image,
  so provisioning never rolls the app back to an older `SERVICE_WEB_IMAGE_NAME`. On a first deploy
  the app starts on a placeholder image until `azd deploy` pushes the real one.
- **Subnet NSGs.** Network security groups can be attached to the `apps` and `private-endpoints`
  subnets outside this template (for example by policy). The `preprovision` hook
  (`scripts/preprovision.ps1` / `.sh`) reads the attached NSG IDs with read-only Azure CLI calls
  and stores them as `AZURE_APPS_SUBNET_NSG_ID` and `AZURE_PRIVATE_ENDPOINTS_SUBNET_NSG_ID`; the
  template re-attaches them by ID and never manages the NSGs or their rules. Both values are left
  empty only when the environment is demonstrably new: the resource group doesn't exist or holds
  no resources. The hook stops the provision instead of risking a detach when an Azure CLI call
  fails, more than one `vnet-*` VNet exists in the resource group, the resource group has
  resources but no VNet, or the VNet lacks the `apps` or `private-endpoints` subnet. After
  checking that nothing needs preserving (for example after a first provision that failed
  part-way), run `azd env set AZURE_NSG_DISCOVERY_ALLOW_MISSING true` to let the last two cases
  continue; it doesn't affect the other checks.
  A manual `az deployment` outside azd must pass `appsSubnetNsgId` and
  `privateEndpointsSubnetNsgId`, otherwise it removes the associations.
- **APIM.** The template declares `legacyPortalStatus: Disabled`, `publicNetworkAccess: Enabled`
  and disables TLS 1.0/1.1 and SSL 3.0 on the gateway and backend sides, so a redeploy can't
  re-enable the legacy portal or old protocols.
- Still rewritten on every provision: the routing named values start empty and the app restores
  them on startup (a short routing gap), and secret named values are set again from the azd
  environment.

## Local run

`scripts/write-env.ps1` (or `write-env.sh`) writes a gitignored `.env` from the azd environment:
endpoints, resource IDs, the tenant keys, `DEPLOYED_APP_URL` and the deployed admin key. Locally:

- State is in `.data/` (a laptop outside the VNet cannot reach the private Blob).
- `APIM_SYNC=false`: activation and publishing still create Agent Controls resources, but APIM
  routing is left to the deployed app. A banner in the UI says so.
- The Playground still calls the deployed APIM; Monitoring reads decisions from the deployed app.

## Policy storage, fetch and push

There are three distinct locations:

- **Starter templates:** local manifest/Rego files shipped with the app in `app/policies/templates`.
  They are not Azure policies and have no active/published status.
- **Saved versions:** immutable artifact snapshots in the app's state document (private Blob in
  Azure, `.data/state.json` locally). Draft versions do not change the gateway.
- **Published resources:** `raiPolicies` (ACS manifest and Rego references) and `raiRegos` (rules)
  under the Content Safety account. ARM uses the same API version for list, get and publish.

These resources have no intrinsic Foundry-agent attachment. The demo's tenant/agent/version/digest
names establish ownership in its store; the APIM named value `agent-policies-<tenant>` binds a
published policy to an agent's gateway route. Sharing the Content Safety account does not make
another agent's policies eligible for import.

In Policies, **Fetch / refresh Azure list** lists account resources, follows ARM pagination, and
returns only exact resource names associated with the selected agent's saved versions (including
recorded legacy published names). It is not an account-wide or cross-agent importer: orphan
resources with no saved-version association are intentionally excluded. **Import to editor draft**
GETs the manifest and its associated unencoded Rego modules. Missing resources, access failures,
unsupported formats/encodings or references outside the saved version produce an explicit error.
Nothing is saved or activated by fetching; existing versions and gateway routing are unchanged.

**View raw JSON** reads the complete ARM GET response bodies for the policy and its associated
Rego resources without changing the editor. Import also displays these bodies. Each response is
displayed as received, preserving its original JSON text; this is distinct from the **ARM**
publish-request preview. A policy can be inspected even if its format cannot be imported. Missing, invalid or
out-of-scope Rego references are reported alongside the available responses; cross-agent Rego
resources are never fetched. The bodies may contain resource identifiers and policy contents:
do not include them in public issues or logs.

After import, **Validate**, then **Save as new version**. **Push / Publish vN** uploads the saved
artifacts to new content-addressed resources (or republishes idempotently), not unsaved editor text.
For an inactive version, it does not change APIM. **Activate** publishes if needed and updates the
agent mapping; activating a previously published version is the rollback flow. Publishing an
already active version also synchronizes its APIM mapping. Receipts show the saved version,
policy/Rego resource IDs and APIM result separately. An APIM failure is not a successful live
activation: the store records the desired version and reconciliation retries the mapping.
Allow about a minute for Azure propagation. No resource is deleted.

The admin-protected read endpoints are
`GET /api/tenants/{tenant}/agents/{agent}/hosted-policies` and
`GET /api/tenants/{tenant}/agents/{agent}/hosted-policies/{policyName}` (importable artifacts), and
`GET /api/tenants/{tenant}/agents/{agent}/hosted-policies/{policyName}/raw` (read-only response bodies).

## Monitoring

- APIM writes one `trace` per gateway decision (source `agent-controls`) to Application Insights.
  The message is metadata-only decision JSON (point, decision, reason, tenant, agent, policy,
  version, latency_ms, tool, request_id, api): the Agent Controls `message` text is removed, a
  `reason` outside the closed set of known demo reason codes (plus `agent_controls_http_<status>`)
  is written as `redacted`, and a `tool` outside the tool catalog as `other`. The same closed sets
  are applied again when the Monitoring tab reads history (`REASON_CODES` / `TOOLS` in
  `app/monitoring_history.py`; a test keeps both lists in sync). Enforcement responses are
  unchanged. See [monitoring.kql](monitoring.kql).
- The APIM diagnostic logs no client IP, no headers and no bodies, and masks the
  `subscription-key` query parameter. App Insights keeps IP masking on.
- **Monitoring tab = Application Insights history.** The app runs fixed, bounded KQL queries
  (window 1h / 24h / 7d / 30d, allowlisted filters, at most 500 rows) through the App Insights
  query API with its managed identity. It needs `APPLICATIONINSIGHTS_APP_ID` and the **Reader**
  role on the App Insights component (granted to the app identity by `infra/modules/roles.bicep`;
  a local run needs the developer to have Reader too). The admin-protected endpoints are
  `GET /api/monitoring/history` and `GET /api/monitoring/trace/{operation_id}`; they return only
  allowlisted fields, never message text, hosts or IPs.
- States are explicit: `empty`, `stale` (newest record older than 15 minutes; ingestion takes a
  few minutes), `truncated`, `partial` (one query failed) and errors (`not_configured`,
  `forbidden`, `throttled`, `timeout`, `query_rejected`, `unavailable`). There is no fallback to
  the in-memory feed.
- Correlation is shown as **exact** only when a decision and an APIM request share the same W3C
  operation id **and** the decision's parent span id equals that request's id; otherwise it is
  **unlinked**. A trace view never links to a request beyond its 200-item limit. Foundry and
  Content Safety do not export spans here, and MCP calls Foundry makes without propagating
  `traceparent` start their own operation, so a run's tool calls are not always in the same trace.
  APIM calls are named `agent-controls`, `foundry` or `control-plane-app` only on an exact host
  match with the configured endpoints and this app's own ingress host; anything else is `other`.
- APIM still posts each decision (fire-and-forget) to the app's in-memory feed, which the
  Playground and `/api/stats` use. It resets on restart.
- Records written before this change may contain message text, free-text reasons, arbitrary tool
  names or unmasked IPs. They are **not deleted or rewritten**: they stay until the table retention
  expires. As configured, the App Insights tables (`AppTraces`, `AppRequests`, `AppDependencies`,
  `AppExceptions`) keep data for 90 days even though the workspace default is 30; container
  console logs (`ContainerAppConsoleLogs_CL`) keep 30 days. Check the per-table setting before
  relying on these numbers. The Monitoring tab does not display those fields.
- App log records exported to Application Insights (`agenthooks` logger) carry counts, codes and
  exception types only. Reconcile errors may include Azure response text, so they are shown only
  through the admin-protected `GET /api/apim/routing`, not logged. Client GenAI content capture
  is disabled, but that alone does not prove every automatically collected span is metadata-only.
- Foundry project-wide tracing and Content Safety diagnostic settings stay off because their
  content capture cannot yet be guaranteed metadata-only. The app sets
  `AZURE_TRACING_GEN_AI_CONTENT_RECORDING_ENABLED=false` and
  `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false`.
- Suggested alerts: `error` decisions (Agent Controls unavailable), deny-rate spikes per tenant,
  p95 `latency_ms`, publish failures in app logs.

## Findings from the live preview

- APIs: ACS `0.4.0-alpha.1`, ARM `2026-11-15-preview` (`raiPolicies`, `raiRegos`), Unified
  Moderate `2026-09-01-preview`. Preview behavior can change by region and over time.
- `context` accepts only `agentId`, `sessionId`, `sequence` and `extensions` (a JSON **string**).
- A point the policy does not bind returns `400 Policy does not govern requested source`; the
  gateway treats it as allow (`not_governed`). Any other non-200 fails closed (503 / tool error).
- A newly published policy takes about 30–40 s before Unified Moderate accepts it.
- Hosted Rego constraints observed: avoid comprehensions and multi-definition helper functions
  (HTTP 500 at evaluation); `sprintf("%v")` on objects is not matchable; iterate with
  `some v in obj; is_string(v)`.
- Foundry MCP tools use the **connection target URL**; the `server_url` path is ignored when a
  `project_connection_id` is set. Hence one connection per agent. Credentials are cached ~2 min.
- APIM Consumption limits a policy document to 16 KB; the shared logic is a policy fragment.
  APIM resources not declared in Bicep persist across deploys; the agents API has an explicit
  pass-through policy so an old API-level policy cannot linger.
- Classifiers and models are nondeterministic. The smoke test retries agent scenarios and asserts on
  gateway decisions, not on answer wording.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| UI 401 | Admin key in the header field (`x-admin-key`) |
| Gateway 404 for an agent | Agent belongs to another tenant, or its active version is not published yet (Overview matrix) |
| Gateway 503 `agent_controls_*` | Policy just published (wait ~40 s), APIM identity role on Content Safety, service status |
| Agent run without tool decisions / `tool_user_error` | Foundry connection `apim-<tenant>-<agent>` exists and targets `/mcp/<agent>`; re-sync the agent in Policies |
| Model answers without calling the tool | Not an enforcement result; use a more explicit prompt |
| Container fails at state load | Blob role, private DNS, private endpoint approval |
| Admin writes lost during deploy | Wait for the new revision before writing (whole-document writes) |

Use `az containerapp logs show` for startup errors. Keep raw logs, prompts and URLs out of the repo.

## Cost and lifecycle

All calls are live and billable: Foundry inference (`gpt-4.1-nano`), one Unified Moderate call per
governed point per request, APIM Consumption calls, Container Apps (one minimum replica), ACR Basic,
the private endpoint and Log Analytics ingestion. Check current
[Foundry pricing](https://azure.microsoft.com/pricing/details/cognitive-services/openai-service/) and
[Content Safety pricing](https://azure.microsoft.com/pricing/details/content-safety/).

`azd down` removes the environment (destructive). Published `raiPolicies`/`raiRegos` from older
versions are not deleted automatically. `.data`, `.env` and `.azure` are gitignored and may contain
keys: never commit or share them.
