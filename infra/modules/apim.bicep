param location string
param tags object
param token string
param publisherEmail string
param backendUrl string
@secure()
param sharedSecret string
param appInsightsId string
param appInsightsConnectionString string
param aiServicesEndpoint string
param gatewayPromptShield bool

@description('Tenants exposed through the gateway: one product + subscription each.')
param tenants array = [
  { id: 'contoso-retail', name: 'Contoso Retail', callsPerMinute: 30 }
  { id: 'fabrikam-finance', name: 'Fabrikam Finance', callsPerMinute: 10 }
]

resource apim 'Microsoft.ApiManagement/service@2023-09-01-preview' = {
  name: 'apim-${token}'
  location: location
  tags: tags
  sku: { name: 'Consumption', capacity: 0 }
  identity: { type: 'SystemAssigned' }
  properties: {
    publisherEmail: publisherEmail
    publisherName: 'Agent Hooks demo'
  }
}

resource secretNv 'Microsoft.ApiManagement/service/namedValues@2023-09-01-preview' = {
  parent: apim
  name: 'agenthooks-shared-secret'
  properties: { displayName: 'agenthooks-shared-secret', secret: true, value: sharedSecret }
}

resource logger 'Microsoft.ApiManagement/service/loggers@2023-09-01-preview' = {
  parent: apim
  name: 'appinsights'
  properties: {
    loggerType: 'applicationInsights'
    resourceId: appInsightsId
    credentials: { connectionString: appInsightsConnectionString }
  }
}

resource diag 'Microsoft.ApiManagement/service/diagnostics@2023-09-01-preview' = {
  parent: apim
  name: 'applicationinsights'
  properties: {
    loggerId: logger.id
    alwaysLog: 'allErrors'
    httpCorrelationProtocol: 'W3C'
    verbosity: 'information'
    sampling: { samplingType: 'fixed', percentage: 100 }
  }
}

resource api 'Microsoft.ApiManagement/service/apis@2023-09-01-preview' = {
  parent: apim
  name: 'agents'
  properties: {
    displayName: 'Governed agents'
    path: 'agents'
    protocols: ['https']
    serviceUrl: backendUrl
    subscriptionRequired: true
    subscriptionKeyParameterNames: { header: 'Ocp-Apim-Subscription-Key', query: 'subscription-key' }
  }
}

var shieldBlock = gatewayPromptShield ? '''
    <choose>
      <when condition="@(context.Request.Method == "POST")">
        <set-variable name="prompt" value="@((string)context.Request.Body.As<JObject>(preserveContent: true)["message"] ?? "")" />
        <send-request mode="new" response-variable-name="shield" timeout="10" ignore-error="false">
          <set-url>{{AI_ENDPOINT}}contentsafety/text:shieldPrompt?api-version=2024-09-01</set-url>
          <set-method>POST</set-method>
          <set-header name="Content-Type" exists-action="override"><value>application/json</value></set-header>
          <set-body>@(new JObject(new JProperty("userPrompt", (string)context.Variables["prompt"]), new JProperty("documents", new JArray())).ToString())</set-body>
          <authentication-managed-identity resource="https://cognitiveservices.azure.com" />
        </send-request>
        <choose>
          <when condition="@(((IResponse)context.Variables["shield"]).StatusCode != 200)">
            <return-response>
              <set-status code="503" reason="Gateway guard unavailable" />
              <set-header name="Content-Type" exists-action="override"><value>application/json</value></set-header>
              <set-body>{"blocked_by":"apim-prompt-shield","decision":"deny","reason":"guard unavailable (fail closed)"}</set-body>
            </return-response>
          </when>
          <when condition="@((bool)(((IResponse)context.Variables["shield"]).Body.As<JObject>()["userPromptAnalysis"]?["attackDetected"] ?? false))">
            <return-response>
              <set-status code="403" reason="Prompt attack detected" />
              <set-header name="Content-Type" exists-action="override"><value>application/json</value></set-header>
              <set-body>{"blocked_by":"apim-prompt-shield","decision":"deny","reason":"prompt injection detected at the gateway"}</set-body>
            </return-response>
          </when>
        </choose>
      </when>
    </choose>
''' : ''

var apiPolicy = '''<policies>
  <inbound>
    <base />
    <set-header name="x-apim-secret" exists-action="override"><value>{{agenthooks-shared-secret}}</value></set-header>
    <set-header name="x-apim-request-id" exists-action="override"><value>@(context.RequestId.ToString())</value></set-header>
    <set-header name="x-apim-subscription" exists-action="override"><value>@(context.Subscription?.Name ?? "")</value></set-header>
    SHIELD
  </inbound>
  <backend><base /></backend>
  <outbound>
    <base />
    <set-header name="x-apim-request-id" exists-action="override"><value>@(context.RequestId.ToString())</value></set-header>
  </outbound>
  <on-error><base /></on-error>
</policies>'''

resource apiPolicyRes 'Microsoft.ApiManagement/service/apis/policies@2023-09-01-preview' = {
  parent: api
  name: 'policy'
  dependsOn: [secretNv]
  properties: {
    format: 'rawxml'
    value: replace(replace(apiPolicy, 'SHIELD', shieldBlock), '{{AI_ENDPOINT}}', aiServicesEndpoint)
  }
}

resource opInvoke 'Microsoft.ApiManagement/service/apis/operations@2023-09-01-preview' = {
  parent: api
  name: 'invoke'
  properties: {
    displayName: 'Invoke an agent of the calling tenant'
    method: 'POST'
    urlTemplate: '/invoke'
    description: 'Body: {"agent": "support-agent", "message": "...", "session_id": "optional"}'
  }
}

resource opList 'Microsoft.ApiManagement/service/apis/operations@2023-09-01-preview' = {
  parent: api
  name: 'list-agents'
  properties: {
    displayName: 'List the calling tenant agents'
    method: 'GET'
    urlTemplate: '/agents'
  }
}

resource products 'Microsoft.ApiManagement/service/products@2023-09-01-preview' = [for t in tenants: {
  parent: apim
  name: t.id
  properties: {
    displayName: t.name
    subscriptionRequired: true
    approvalRequired: false
    state: 'published'
  }
}]

// The product (not the caller) decides the tenant: clients cannot spoof x-tenant-id.
resource productPolicies 'Microsoft.ApiManagement/service/products/policies@2023-09-01-preview' = [for (t, i) in tenants: {
  parent: products[i]
  name: 'policy'
  properties: {
    format: 'rawxml'
    value: '<policies><inbound><base /><rate-limit calls="${t.callsPerMinute}" renewal-period="60" /><set-header name="x-tenant-id" exists-action="override"><value>${t.id}</value></set-header></inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>'
  }
}]

resource productApis 'Microsoft.ApiManagement/service/products/apis@2023-09-01-preview' = [for (t, i) in tenants: {
  parent: products[i]
  name: api.name
}]

resource subs 'Microsoft.ApiManagement/service/subscriptions@2023-09-01-preview' = [for (t, i) in tenants: {
  parent: apim
  name: '${t.id}-sub'
  properties: {
    displayName: '${t.name} subscription'
    scope: products[i].id
    state: 'active'
  }
}]

output name string = apim.name
output gatewayUrl string = apim.properties.gatewayUrl
output principalId string = apim.identity.principalId
output tenantIds array = [for t in tenants: t.id]
