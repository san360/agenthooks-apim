# Agent Hooks control plane

A runnable Microsoft Foundry Agent Controls demo: edit per-agent ACS + Rego policies
in a web UI, activate versions, publish to Agent Controls, and invoke agents directly
or through Azure API Management.

**Real Azure model calls and real safety services are required. There is no offline
model or safety fallback.** The business tools use explicitly fictitious orders,
documents and transactions; they do not send real email, move money or issue refunds.
Never load customer or personal data into this demo.

## What it demonstrates

- Eight host-enforced interception points, with allow, deny, transform and approval.
- Two logical tenants with three agents and independent versioned policies.
- In-process Rego with Azure annotators, hosted Agent Controls, or hybrid evaluation.
- Foundry model calls or registered Foundry prompt agents through the Responses API.
- APIM product-scoped subscriptions, per-tenant throttling and gateway Prompt Shields.
- Payload-free hook records, OpenTelemetry traces/metrics and Application Insights.
- FastAPI + vanilla HTML/CSS/JavaScript, without a frontend build step.

This is a demo host implementing Agent Hooks/ACS concepts, not an official Python
Agent Hooks SDK or a production tenant-isolation solution. The app owns interception
and enforcement, including when a Foundry prompt agent performs the model inference.
Publishing a policy does **not** automatically attach hooks inside arbitrary agents.

## Deploy with `azd up`

Prerequisites: Python 3.11+, Docker-compatible build access through Azure Container
Registry, Azure CLI, Azure Developer CLI, and an Azure subscription with:

- Foundry/Agent Controls preview access, supported API versions and model quota.
- A region supporting `gpt-4.1-nano` GlobalStandard, Language PII, Content Safety,
  Container Apps workload profiles and API Management Consumption.
- Permission to create resources and role assignments (for example Contributor plus
  Role Based Access Control Administrator at the relevant scopes).

Choose the intended directory and subscription explicitly. Use your own values; do
not commit account identifiers or generated configuration.

```powershell
az login --tenant <directory-id>
az account set --subscription <subscription-id>
azd auth login --tenant-id <directory-id>
azd init
azd env new agenthooks-demo
azd env set AZURE_SUBSCRIPTION_ID <subscription-id>
azd env set AZURE_LOCATION eastus2
azd up
```

The template provisions Foundry + a project and model deployment, a separate Content
Safety account for Agent Controls, APIM, Container Apps, ACR, a managed identity,
private blob storage, a VNet/private endpoint and Application Insights/Log Analytics.
Remote image builds mean a local Docker daemon is not required.

Open the `SERVICE_WEB_URI` printed by azd. Obtain the generated admin key locally:

```powershell
$rg = azd env get-value AZURE_RESOURCE_GROUP
$apps = az containerapp list --resource-group $rg -o json | ConvertFrom-Json
$name = ($apps | Where-Object { $_.tags.'azd-service-name' -eq 'web' }).name
$env:APP_ADMIN_KEY = az containerapp secret list --resource-group $rg --name $name `
    --show-values --query "[?name=='admin-key'].value | [0]" -o tsv
```

Enter the key in the UI header. Do not paste it into screenshots, issues or logs.
`/healthz` is the unauthenticated readiness endpoint. All administrative operations
require `x-admin-key` when `APP_ADMIN_KEY` is configured; azd configures it by default.

The default model is the small, low-cost tool-calling `gpt-4.1-nano`, not a guarantee
of the cheapest model in every region. Change `modelName`, `modelVersion` and
`modelCapacity` in azd infrastructure parameters if needed, and update any policy
model allow-lists. See [operations and cost](docs/operations.md).

## Run locally against Azure

After provisioning, the postprovision hook writes a gitignored `.env` pointing to the
real services. Local policy state stays in `.data`, separate from deployed blob state.
Alternatively copy `.env.sample` to `.env` and supply existing service endpoints.

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.\scripts\write-env.ps1
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Visit `http://127.0.0.1:8000`. Azure CLI credentials must have the data-plane and policy
publishing roles assigned by the infrastructure. Local runs still call Azure for
models, content classification, prompt-attack detection and PII recognition.
`write-env.ps1` also copies the deployed app's `admin-key` secret into
`APP_ADMIN_KEY` in the gitignored `.env`, so the local UI uses the same key. If the
secret cannot be read, the key is left unset: bind to loopback only, or set a key
before exposing the app beyond your machine.

## Concepts

| Term | Meaning |
| --- | --- |
| **Tenant** | One customer organisation sharing the platform (fictitious Contoso Retail, Fabrikam Finance). Owns its agents and policies and maps to its own APIM product and subscription key; APIM sets `x-tenant-id` from the key, so a tenant cannot call another tenant's agents. Adding a tenant in the UI creates app state only, not APIM resources. |
| **Agent** | Instructions, model and tools. Each agent has its own policy. |
| **Policy / version** | ACS manifest (`policy.json`: which points are on, what they inspect) plus Rego rules. Every save is a version; one is active. Publish pushes a version to Azure Agent Controls. |
| **Engine** — *who checks the rules* | `local`: this app evaluates the Rego, calling real Azure safety services. `hosted`: Azure Agent Controls evaluates `input`, `output`, `pre_tool_call`, `post_tool_call` (active version must be published); the other four points are checked locally. `hybrid`: both check those four points and the stricter verdict wins. |
| **Run mode** — *who drives the conversation* | `host-loop`: this app calls the model step by step. `foundry-agent`: the agent runs in Foundry (sync it first). Tools always execute in this app, so all eight hooks fire in both modes. |
| **Engine vs run mode** | Independent: any engine works with any run mode. In the Playground, *agent default* uses the run mode saved on the agent; the other choices override it for one run. |

The Overview tab shows the same explanations, and column headers have tooltips.

## Demo walkthrough

1. **Overview:** inspect the eight-point policy coverage for each seeded agent.
2. **Playground:** select Contoso support and ask `Where is order 1002?`. Inspect
   the real tool call and the `post_tool_call` contact-field transformation.
3. Ask for a refund of `5000` on order `1003`: `pre_tool_call` denies execution.
   A refund of `249` on order `1002` raises an approval instead.
4. **Approvals:** approve or reject the reviewed action. Approval executes only
   the bound tool action and evaluates its result; it does not resume a conversation.
5. **Policies:** edit the manifest/Rego, Validate, Evaluate a point against real
   annotators, Save as new version, then Activate. Existing versions remain available
   for rollback. The editor's Evaluate button always uses the **local** evaluator.
6. Publish the version to create real ARM `raiRegos` and `raiPolicies` resources.
   Select `hosted` and Save settings to use Unified Moderate at its four documented
   sources; lifecycle/model hooks remain locally enforced with the same policy.
   Hosted evaluation requires the **active** version to have been published.
7. Sync each desired agent to Foundry, then select `foundry-agent` mode. Function
   tools still execute in this host so they remain interceptable.
8. Select **Through APIM gateway** to repeat the run through the tenant product.
   A prompt-injection request can be rejected at APIM before any agent run exists.
9. **Monitoring:** filter tenant, point and verdict; correlate the trace ID with
   Application Insights using the [KQL examples](docs/monitoring.kql).

Try Fabrikam treasury for different financial thresholds and KB agent for an injected
instruction inside the `vendor-note` document. Model behavior and classifiers are
nondeterministic: a model might refuse an action without requesting a tool. Inspect
the timeline rather than treating an answer claiming refusal as proof of enforcement.

## Verification

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe scripts\smoke.py
# Against Azure, with APP_ADMIN_KEY set to the deployment key:
$uri = azd env get-value SERVICE_WEB_URI
.venv\Scripts\python.exe scripts\smoke.py --apim $uri
.venv\Scripts\python.exe -m scripts.verify_gateway $uri
```

Unit tests inject classifier signals to exercise deterministic host/policy behavior.
The smoke script uses real prompts, models and Azure annotators; it fails on engine
errors, missing key policy verdicts or incorrect APIM status codes. Azure calls incur
charges. State from smoke runs is demo state, not customer data.

## Documentation and references

- [Architecture, coverage and tenant boundaries](docs/architecture.md)
- [Operations, preview findings and limitations](docs/operations.md)
- [Application Insights queries](docs/monitoring.kql)
- [Microsoft Learn: Agent Controls overview](https://learn.microsoft.com/azure/foundry/agent-controls/overview)
- [Microsoft Learn: quickstart](https://learn.microsoft.com/azure/foundry/agent-controls/quickstart)
- [Microsoft announcement: managed Agent Controls](https://commandline.microsoft.com/introducing-agent-controls-an-enterprise-control-plane-for-agent-behavior/)
- [Microsoft engineering blog: Agent Hooks enforcement contract](https://commandline.microsoft.com/agent-hooks-framework-neutral-ai-governance-contract/)
- [Microsoft engineering blog: portable ACS governance](https://commandline.microsoft.com/agent-control-specification-runtime-governance/)
- [Agent Hooks](https://github.com/responsibleai/agent-hooks)
- [Agent Control Specification](https://github.com/responsibleai/agent-control-spec)
- [Foundry Agent Controls samples](https://github.com/microsoft-foundry/foundry-samples/tree/main/samples/cli/agent-controls)

The linked specifications and samples inform the wire shapes and manifest format.
This project supplies its own host, UI, local evaluator and deployment integration.
