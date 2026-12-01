param location string
param tags object
param name string
param environmentId string
param identityId string
param identityClientId string
param registryServer string
param apimName string
param image string = ''
@secure()
param adminKey string
@secure()
param sharedSecret string
param env object


var plainEnv = [for item in items(env): { name: item.key, value: string(item.value) }]

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: name
  location: location
  tags: union(tags, { 'azd-service-name': 'web' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    managedEnvironmentId: environmentId
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8000
        transport: 'auto'
        allowInsecure: false
      }
      registries: [{ server: registryServer, identity: identityId }]
      secrets: [
        { name: 'admin-key', value: adminKey }
        { name: 'apim-shared-secret', value: sharedSecret }
        // Tenant -> APIM subscription key, used only by the UI "call through APIM" helper.
        {
          name: 'apim-tenant-keys'
          value: string({
            'contoso-retail': listSecrets(resourceId('Microsoft.ApiManagement/service/subscriptions', apimName, 'contoso-retail-sub'), '2023-09-01-preview').primaryKey
            'fabrikam-finance': listSecrets(resourceId('Microsoft.ApiManagement/service/subscriptions', apimName, 'fabrikam-finance-sub'), '2023-09-01-preview').primaryKey
          })
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'web'
          image: empty(image) ? 'mcr.microsoft.com/k8se/quickstart:latest' : image
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: concat(plainEnv, [
            { name: 'AZURE_CLIENT_ID', value: identityClientId }
            { name: 'APP_ADMIN_KEY', secretRef: 'admin-key' }
            { name: 'APIM_SHARED_SECRET', secretRef: 'apim-shared-secret' }
            { name: 'APIM_TENANT_KEYS', secretRef: 'apim-tenant-keys' }
          ])
        }
      ]
      // State lives in blob storage, but approvals are in memory: keep one replica.
      scale: { minReplicas: 1, maxReplicas: 1 }
    }
  }
}

output uri string = 'https://${app.properties.configuration.ingress.fqdn}'
