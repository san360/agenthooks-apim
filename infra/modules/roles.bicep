param appPrincipalId string
param userPrincipalId string = ''
@allowed(['User', 'ServicePrincipal'])
param userPrincipalType string = 'User'
param apimPrincipalId string
param contentSafetyPrincipalId string
param aiServicesName string
param contentSafetyName string
param storageName string
param registryName string

var r = {
  openAiUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
  cogUser: 'a97b65f3-24c7-4388-baec-2e87135dc908'
  aiUser: '53ca6127-db72-4b80-b1b0-d745d6d5456d'
  cogContributor: '25fbc0a9-bd7c-42a3-aa1a-3b75d497ee68'
  blobContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
}

resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: aiServicesName }
resource contentSafety 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: contentSafetyName }
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = { name: storageName }
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: registryName }

// Principals that run the app: the container app identity, and the developer for local runs.
var runners = concat(
  [{ id: appPrincipalId, type: 'ServicePrincipal' }],
  empty(userPrincipalId) ? [] : [{ id: userPrincipalId, type: userPrincipalType }]
)

// Foundry: model calls, agents, Content Safety + Language annotators.
var foundryRoles = [r.openAiUser, r.cogUser, r.aiUser]

resource foundryAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for item in flatten(map(runners, p => map(foundryRoles, role => { p: p, role: role }))): {
  scope: foundry
  name: guid(foundry.id, item.p.id, item.role)
  properties: {
    principalId: item.p.id
    principalType: item.p.type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', item.role)
  }
}]

// Agent Controls: publish raiRegos / raiPolicies (Contributor) and call Unified Moderate (User).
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

// APIM gateway calls Prompt Shields with its managed identity.
resource apimAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: foundry
  name: guid(foundry.id, apimPrincipalId, r.cogUser)
  properties: {
    principalId: apimPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', r.cogUser)
  }
}

// The Agent Controls serving identity may call the model for LLM-judge annotators.
resource csServingAssign 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: foundry
  name: guid(foundry.id, contentSafetyPrincipalId, r.openAiUser)
  properties: {
    principalId: contentSafetyPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', r.openAiUser)
  }
}
