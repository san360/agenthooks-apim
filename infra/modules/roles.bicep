param appPrincipalId string
param userPrincipalId string = ''
@allowed(['User', 'ServicePrincipal'])
param userPrincipalType string = 'User'
param apimPrincipalId string
param apimName string
param aiServicesName string
param contentSafetyName string
param storageName string
param registryName string
param appInsightsName string

var r = {
  cogUser: 'a97b65f3-24c7-4388-baec-2e87135dc908'
  aiUser: '53ca6127-db72-4b80-b1b0-d745d6d5456d'
  cogContributor: '25fbc0a9-bd7c-42a3-aa1a-3b75d497ee68'
  blobContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
  apimContributor: '312a565d-c81f-4fd8-895a-4e21e48d571c'
  reader: 'acdd72a7-3374-422d-9f1c-ff6f4be3bbd2'
}

resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: aiServicesName }
resource contentSafety 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: contentSafetyName }
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = { name: storageName }
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: registryName }
resource apim 'Microsoft.ApiManagement/service@2023-09-01-preview' existing = { name: apimName }
resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = { name: appInsightsName }

// Principals that run the control plane app: the container app identity, and the developer for local runs.
var runners = concat(
  [{ id: appPrincipalId, type: 'ServicePrincipal' }],
  empty(userPrincipalId) ? [] : [{ id: userPrincipalId, type: userPrincipalType }]
)

// Foundry: create / update the prompt agents (AI User) and their per-agent MCP tool connections (Contributor).
var foundryRoles = [r.aiUser, r.cogUser, r.cogContributor]

resource foundryAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for item in flatten(map(runners, p => map(foundryRoles, role => { p: p, role: role }))): {
  scope: foundry
  name: guid(foundry.id, item.p.id, item.role)
  properties: {
    principalId: item.p.id
    principalType: item.p.type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', item.role)
  }
}]

// Agent Controls: publish raiRegos / raiPolicies (Contributor); User lets a developer probe Unified Moderate.
var csRoles = [r.cogContributor, r.cogUser]

resource csAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for item in flatten(map(runners, p => map(csRoles, role => { p: p, role: role }))): {
  scope: contentSafety
  name: guid(contentSafety.id, item.p.id, item.role)
  properties: {
    principalId: item.p.id
    principalType: item.p.type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', item.role)
  }
}]

resource blobAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for p in runners: {
  scope: storage
  name: guid(storage.id, p.id, r.blobContributor)
  properties: {
    principalId: p.id
    principalType: p.type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', r.blobContributor)
  }
}]

resource acrAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, appPrincipalId, r.acrPull)
  properties: {
    principalId: appPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', r.acrPull)
  }
}

// The app updates the per-tenant routing named values when a policy is activated and published.
resource appApimAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: apim
  name: guid(apim.id, appPrincipalId, r.apimContributor)
  properties: {
    principalId: appPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', r.apimContributor)
  }
}

// The Monitoring tab reads decision history from Application Insights (query API, read only).
resource appAppiAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: appInsights
  name: guid(appInsights.id, appPrincipalId, r.reader)
  properties: {
    principalId: appPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', r.reader)
  }
}

// APIM (data plane) evaluates every point with hosted Unified Moderate ...
resource apimAcsAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: contentSafety
  name: guid(contentSafety.id, apimPrincipalId, r.cogUser)
  properties: {
    principalId: apimPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', r.cogUser)
  }
}

// ... and invokes the Foundry agents (Responses API with agent_reference).
resource apimFoundryAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: foundry
  name: guid(foundry.id, apimPrincipalId, r.aiUser)
  properties: {
    principalId: apimPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', r.aiUser)
  }
}
