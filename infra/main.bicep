targetScope = 'subscription'

@minLength(1)
@maxLength(40)
@description('azd environment name, used for resource naming and tags.')
param environmentName string

@description('Region for all resources. Must offer gpt-4.1-nano GlobalStandard and API Management Consumption.')
param location string

@description('Object id of the deploying user (azd sets AZURE_PRINCIPAL_ID); gets data-plane roles for local runs.')
param principalId string = ''

@allowed(['User', 'ServicePrincipal'])
param principalType string = 'User'

@description('Model deployed in Foundry. The cheapest tool-calling chat model is the default.')
param modelName string = 'gpt-4.1-nano'
param modelVersion string = '2025-04-14'
param modelCapacity int = 50

@secure()
@description('Key protecting the app UI/API (x-admin-key). Generated once by azd and kept in the azd environment.')
@metadata({ azd: { type: 'generate', config: { length: 32, noSpecial: true } } })
param appAdminKey string

@secure()
@description('Secret that APIM adds to backend calls; the app rejects gateway calls without it.')
@metadata({ azd: { type: 'generate', config: { length: 40, noSpecial: true } } })
param apimSharedSecret string

@description('Container image of the web service (set by azd after the first deploy).')
param webImage string = ''

@description('APIM publisher email (required by APIM; use a placeholder or your own address).')
param publisherEmail string = 'admin@contoso.example'

@description('Enable a Prompt Shields check inside the APIM gateway (defense in depth before the app).')
param gatewayPromptShield bool = true

var tags = { 'azd-env-name': environmentName, app: 'agenthooks-apim' }
var token = toLower(uniqueString(subscription().id, environmentName, location))

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

module monitoring 'modules/monitoring.bicep' = {
  scope: rg
  name: 'monitoring'
  params: { location: location, tags: tags, token: token }
}

module core 'modules/core.bicep' = {
  scope: rg
  name: 'core'
  params: {
    location: location
    tags: tags
    token: token
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
  }
}

module ai 'modules/ai.bicep' = {
  scope: rg
  name: 'ai'
  params: {
    location: location
    tags: tags
    token: token
    modelName: modelName
    modelVersion: modelVersion
    modelCapacity: modelCapacity
  }
}

var appName = 'ca-web-${token}'
var appUrl = 'https://${appName}.${core.outputs.containerAppsDefaultDomain}'

module apim 'modules/apim.bicep' = {
  scope: rg
  name: 'apim'
  params: {
    location: location
    tags: tags
    token: token
    publisherEmail: publisherEmail
    backendUrl: '${appUrl}/api/gateway'
    sharedSecret: apimSharedSecret
    appInsightsId: monitoring.outputs.appInsightsId
    appInsightsConnectionString: monitoring.outputs.appInsightsConnectionString
    aiServicesEndpoint: ai.outputs.aiServicesEndpoint
    gatewayPromptShield: gatewayPromptShield
  }
}

module roles 'modules/roles.bicep' = {
  scope: rg
  name: 'roles'
  params: {
    appPrincipalId: core.outputs.identityPrincipalId
    userPrincipalId: principalId
    userPrincipalType: principalType
    apimPrincipalId: apim.outputs.principalId
    contentSafetyPrincipalId: ai.outputs.contentSafetyPrincipalId
    aiServicesName: ai.outputs.aiServicesName
    contentSafetyName: ai.outputs.contentSafetyName
    storageName: core.outputs.storageName
    registryName: core.outputs.registryName
  }
}

module app 'modules/app.bicep' = {
  scope: rg
  name: 'app'
  dependsOn: [roles]
  params: {
    location: location
    tags: tags
    name: appName
    environmentId: core.outputs.containerAppsEnvironmentId
    identityId: core.outputs.identityId
    identityClientId: core.outputs.identityClientId
    registryServer: core.outputs.registryLoginServer
    apimName: apim.outputs.name
    image: webImage
    adminKey: appAdminKey
    sharedSecret: apimSharedSecret
    env: {
      FOUNDRY_PROJECT_ENDPOINT: ai.outputs.projectEndpoint
      AZURE_OPENAI_ENDPOINT: ai.outputs.openAiEndpoint
      MODEL_DEPLOYMENT: ai.outputs.modelDeployment
      CONTENT_SAFETY_ENDPOINT: ai.outputs.aiServicesEndpoint
      AGENT_CONTROLS_ENDPOINT: ai.outputs.contentSafetyEndpoint
      AGENT_CONTROLS_RESOURCE_ID: ai.outputs.contentSafetyId
      STORAGE_ACCOUNT_URL: core.outputs.storageBlobEndpoint
      APIM_GATEWAY_URL: apim.outputs.gatewayUrl
      APPLICATIONINSIGHTS_CONNECTION_STRING: monitoring.outputs.appInsightsConnectionString
      OTEL_SERVICE_NAME: 'agenthooks-web'
    }
  }
}

output AZURE_LOCATION string = location
output AZURE_RESOURCE_GROUP string = rg.name
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = core.outputs.registryLoginServer
output SERVICE_WEB_URI string = app.outputs.uri
output FOUNDRY_PROJECT_ENDPOINT string = ai.outputs.projectEndpoint
output AZURE_OPENAI_ENDPOINT string = ai.outputs.openAiEndpoint
output MODEL_DEPLOYMENT string = ai.outputs.modelDeployment
output CONTENT_SAFETY_ENDPOINT string = ai.outputs.aiServicesEndpoint
output AGENT_CONTROLS_ENDPOINT string = ai.outputs.contentSafetyEndpoint
output AGENT_CONTROLS_RESOURCE_ID string = ai.outputs.contentSafetyId
output APIM_GATEWAY_URL string = apim.outputs.gatewayUrl
output APIM_NAME string = apim.outputs.name
output APPLICATIONINSIGHTS_CONNECTION_STRING string = monitoring.outputs.appInsightsConnectionString
output APPLICATIONINSIGHTS_NAME string = monitoring.outputs.appInsightsName
output LOG_ANALYTICS_WORKSPACE_ID string = monitoring.outputs.logAnalyticsCustomerId
