param location string
param tags object
param token string
param publisherEmail string
@secure()
param sharedSecret string
param appInsightsId string
param appInsightsConnectionString string
@description('Control plane app base URL: MCP tool server backend (/mcp/) and decision feed.')
param appUrl string
@description('Foundry project endpoint: backend of the agents API (Responses API with agent_reference).')
param foundryProjectEndpoint string
@description('Content Safety (Agent Controls) endpoint that serves hosted Unified Moderate.')
param agentControlsEndpoint string

@description('Tenants exposed through the gateway: one product + subscription each.')
param tenants array = [
  { id: 'contoso-retail', name: 'Contoso Retail', callsPerMinute: 60 }
  { id: 'fabrikam-finance', name: 'Fabrikam Finance', callsPerMinute: 30 }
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
    // Declared explicitly so a redeploy cannot re-enable the retired legacy portal or old protocols,
    // or leave network access to service defaults (the Consumption gateway is public by design).
    legacyPortalStatus: 'Disabled'
    publicNetworkAccess: 'Enabled'
    customProperties: {
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Protocols.Tls10': 'False'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Protocols.Tls11': 'False'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Backend.Protocols.Ssl30': 'False'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Backend.Protocols.Tls10': 'False'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Backend.Protocols.Tls11': 'False'
      'Microsoft.WindowsAzure.ApiManagement.Gateway.Protocols.Server.Http2': 'False'
    }
  }
}

resource secretNv 'Microsoft.ApiManagement/service/namedValues@2023-09-01-preview' = {
  parent: apim
  name: 'agenthooks-shared-secret'
  properties: { displayName: 'agenthooks-shared-secret', secret: true, value: sharedSecret }
}

resource appUrlNv 'Microsoft.ApiManagement/service/namedValues@2023-09-01-preview' = {
  parent: apim
  name: 'agenthooks-app-url'
  properties: { displayName: 'agenthooks-app-url', value: appUrl }
}

resource acsNv 'Microsoft.ApiManagement/service/namedValues@2023-09-01-preview' = {
  parent: apim
  name: 'agent-controls-endpoint'
  properties: { displayName: 'agent-controls-endpoint', value: agentControlsEndpoint }
}

// Per-tenant agent routing (base64 JSON {agent: {p: policy, v: version, f: foundry agent}}).
// Deployed empty; the control plane app writes it when a policy version is activated and published,
// and its reconciler restores it after an infra redeploy.
resource routingNv 'Microsoft.ApiManagement/service/namedValues@2023-09-01-preview' = [for t in tenants: {
  parent: apim
  name: 'agent-policies-${t.id}'
  properties: { displayName: 'agent-policies-${t.id}', value: 'e30=' }
}]

resource logger 'Microsoft.ApiManagement/service/loggers@2023-09-01-preview' = {
  parent: apim
  name: 'appinsights'
  properties: {
    loggerType: 'applicationInsights'
    resourceId: appInsightsId
    credentials: { connectionString: appInsightsConnectionString }
  }
}

// Requests, dependencies (Unified Moderate, Foundry, MCP backend) and the per-point decision
// traces (source "agent-controls") go to Application Insights, correlated with W3C trace context.
// Metadata only: no headers or bodies, no client IP, and the subscription-key query parameter is hidden.
resource diag 'Microsoft.ApiManagement/service/diagnostics@2023-09-01-preview' = {
  parent: apim
  name: 'applicationinsights'
  properties: {
    loggerId: logger.id
    alwaysLog: 'allErrors'
    httpCorrelationProtocol: 'W3C'
    verbosity: 'information'
    logClientIp: false
    sampling: { samplingType: 'fixed', percentage: 100 }
    frontend: {
      request: { headers: [], body: { bytes: 0 }, dataMasking: { queryParams: [{ value: 'subscription-key', mode: 'Hide' }] } }
      response: { headers: [], body: { bytes: 0 } }
    }
    backend: {
      request: { headers: [], body: { bytes: 0 } }
      response: { headers: [], body: { bytes: 0 } }
    }
  }
}

// Shared fragment: one hosted Unified Moderate evaluation (included 2x by each enforcing policy).
// Consumption policies are limited to 16 KB, so it is a fragment rather than inlined text.
resource moderateFragment 'Microsoft.ApiManagement/service/policyFragments@2023-09-01-preview' = {
  parent: apim
  name: 'agent-controls-moderate'
  dependsOn: [secretNv, appUrlNv, acsNv]
  properties: {
    description: 'Evaluate one intervention point with hosted Agent Controls (Unified Moderate) and log the decision.'
    format: 'rawxml'
    value: '<fragment>${loadTextContent('../policies/moderate.xml')}</fragment>'
  }
}

// ---- Agents API: the agent host. input (inbound) and output (outbound) are enforced here.
resource agentsApi 'Microsoft.ApiManagement/service/apis@2023-09-01-preview' = {
  parent: apim
  name: 'agents'
  properties: {
    displayName: 'Governed agents'
    path: 'agents'
    protocols: ['https']
    serviceUrl: foundryProjectEndpoint
    subscriptionRequired: true
    subscriptionKeyParameterNames: { header: 'Ocp-Apim-Subscription-Key', query: 'subscription-key' }
  }
}

// API-level policy declared explicitly (pass-through) so no earlier API-wide policy survives a redeploy.
resource agentsApiPolicy 'Microsoft.ApiManagement/service/apis/policies@2023-09-01-preview' = {
  parent: agentsApi
  name: 'policy'
  properties: {
    format: 'rawxml'
    value: '<policies><inbound><base /></inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>'
  }
}

resource opInvoke 'Microsoft.ApiManagement/service/apis/operations@2023-09-01-preview' = {
  parent: agentsApi
  name: 'invoke'
  properties: {
    displayName: 'Invoke an agent of the calling tenant'
    method: 'POST'
    urlTemplate: '/invoke'
    description: 'Body: {"agent": "support-agent", "message": "...", "previous_response_id": "optional"}'
  }
}

resource opInvokePolicy 'Microsoft.ApiManagement/service/apis/operations/policies@2023-09-01-preview' = {
  parent: opInvoke
  name: 'policy'
  dependsOn: [secretNv, appUrlNv, acsNv, moderateFragment]
  properties: {
    format: 'rawxml'
    value: replace(loadTextContent('../policies/agents-invoke.xml'), '<!--MODERATE-->', '<include-fragment fragment-id="agent-controls-moderate" />')
  }
}

resource opList 'Microsoft.ApiManagement/service/apis/operations@2023-09-01-preview' = {
  parent: agentsApi
  name: 'list-agents'
  properties: {
    displayName: 'List the calling tenant agents'
    method: 'GET'
    urlTemplate: '/agents'
  }
}

resource opListPolicy 'Microsoft.ApiManagement/service/apis/operations/policies@2023-09-01-preview' = {
  parent: opList
  name: 'policy'
  properties: { format: 'rawxml', value: loadTextContent('../policies/agents-list.xml') }
}

// ---- MCP API: the tool server behind the gateway. pre_tool_call / post_tool_call are enforced here.
resource mcpApi 'Microsoft.ApiManagement/service/apis@2023-09-01-preview' = {
  parent: apim
  name: 'mcp'
  properties: {
    displayName: 'Governed MCP tools'
    path: 'mcp'
    protocols: ['https']
    serviceUrl: appUrl
    subscriptionRequired: true
    subscriptionKeyParameterNames: { header: 'Ocp-Apim-Subscription-Key', query: 'subscription-key' }
  }
}

var mcpMethods = ['POST', 'GET', 'DELETE']

resource mcpOps 'Microsoft.ApiManagement/service/apis/operations@2023-09-01-preview' = [for m in mcpMethods: {
  parent: mcpApi
  name: 'mcp-${toLower(m)}'
  properties: {
    displayName: 'MCP ${m}'
    method: m
    urlTemplate: '/{agent}'
    templateParameters: [{ name: 'agent', type: 'string', required: true }]
  }
}]

resource mcpPolicy 'Microsoft.ApiManagement/service/apis/policies@2023-09-01-preview' = {
  parent: mcpApi
  name: 'policy'
  dependsOn: [secretNv, appUrlNv, acsNv, moderateFragment]
  properties: {
    format: 'rawxml'
    value: replace(loadTextContent('../policies/mcp.xml'), '<!--MODERATE-->', '<include-fragment fragment-id="agent-controls-moderate" />')
  }
}

// ---- Tenants: one product + subscription key each. The product decides the tenant.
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

resource productPolicies 'Microsoft.ApiManagement/service/products/policies@2023-09-01-preview' = [for (t, i) in tenants: {
  parent: products[i]
  name: 'policy'
  dependsOn: [routingNv]
  properties: {
    format: 'rawxml'
    value: replace(replace(loadTextContent('../policies/product.xml'), '__TENANT__', t.id), '__RPM__', string(t.callsPerMinute))
  }
}]

resource productAgents 'Microsoft.ApiManagement/service/products/apis@2023-09-01-preview' = [for (t, i) in tenants: {
  parent: products[i]
  name: agentsApi.name
}]

resource productMcp 'Microsoft.ApiManagement/service/products/apis@2023-09-01-preview' = [for (t, i) in tenants: {
  parent: products[i]
  name: mcpApi.name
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
output id string = apim.id
output gatewayUrl string = apim.properties.gatewayUrl
output principalId string = apim.identity.principalId
output tenantIds array = [for t in tenants: t.id]
