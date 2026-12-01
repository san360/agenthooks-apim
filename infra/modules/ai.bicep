param location string
param tags object
param token string
param modelName string
param modelVersion string
param modelCapacity int

// Foundry resource (AI Services) + project + cheapest model deployment.
// Also serves the classifier annotators: Content Safety text:analyze, Prompt Shields, Language PII.
resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: 'aif-${token}'
  location: location
  tags: tags
  kind: 'AIServices'
  sku: { name: 'S0' }
  identity: { type: 'SystemAssigned' }
  properties: {
    customSubDomainName: 'aif-${token}'
    allowProjectManagement: true
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: foundry
  name: 'agenthooks'
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: {
    displayName: 'Agent Hooks demo'
    description: 'Multi-tenant agents governed by Agent Hooks policies'
  }
}

resource deployment 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: modelName
  dependsOn: [project] // account-level operations must not overlap
  sku: { name: 'GlobalStandard', capacity: modelCapacity }
  properties: {
    model: { format: 'OpenAI', name: modelName, version: modelVersion }
    versionUpgradeOption: 'OnceNewDefaultVersionAvailable'
  }
}

// Content Safety account that serves Foundry Agent Controls (raiPolicies / raiRegos and
// the Unified Moderate API). The Agent Controls preview must be enabled on it separately.
resource contentSafety 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: 'cs-${token}'
  location: location
  tags: tags
  kind: 'ContentSafety'
  sku: { name: 'S0' }
  identity: { type: 'SystemAssigned' }
  properties: {
    customSubDomainName: 'cs-${token}'
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

output aiServicesName string = foundry.name
output aiServicesEndpoint string = 'https://${foundry.properties.customSubDomainName}.cognitiveservices.azure.com/'
output openAiEndpoint string = 'https://${foundry.properties.customSubDomainName}.openai.azure.com/'
output projectEndpoint string = 'https://${foundry.properties.customSubDomainName}.services.ai.azure.com/api/projects/${project.name}'
output modelDeployment string = deployment.name
output contentSafetyName string = contentSafety.name
output contentSafetyId string = contentSafety.id
output contentSafetyEndpoint string = 'https://${contentSafety.properties.customSubDomainName}.cognitiveservices.azure.com'
output contentSafetyPrincipalId string = contentSafety.identity.principalId
