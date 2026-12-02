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
  (read from APIM at deploy time) are Container Apps secrets. Keys never reach the browser. No
  model or safety keys exist (Entra ID only).
- The Foundry project connections `apim-<tenant>-<agent>` are created by the app, not by Bicep.

## Local run

`scripts/write-env.ps1` (or `write-env.sh`) writes a gitignored `.env` from the azd environment:
endpoints, resource IDs, the tenant keys, `DEPLOYED_APP_URL` and the deployed admin key. Locally:

- State is in `.data/` (a laptop outside the VNet cannot reach the private Blob).
- `APIM_SYNC=false`: activation and publishing still create Agent Controls resources, but APIM
  routing is left to the deployed app. A banner in the UI says so.
- The Playground still calls the deployed APIM; Monitoring reads decisions from the deployed app.

## Monitoring

- APIM writes one `trace` per gateway decision (source `agent-controls`) to Application Insights;
  the message is the decision JSON (point, decision, reason, tenant, agent, policy, version,
  latency_ms, tool, request_id, api). `operation_Id` correlates it with the APIM request and the
  Foundry run. See [monitoring.kql](monitoring.kql).
- APIM also posts each decision (fire-and-forget) to the app, which keeps the most recent ones in
  memory for the Monitoring tab. That list resets on restart; App Insights is the durable record
  (ingestion takes a few minutes).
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
