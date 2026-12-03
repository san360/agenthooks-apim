// Reads the image the container app is running, so `azd provision` keeps it (azd upsert pattern).
// A separate module: a reference to the app from the module that deploys it would be a cycle.
param name string
@description('azd sets SERVICE_WEB_RESOURCE_EXISTS when the app already exists.')
param exists bool

resource existingApp 'Microsoft.App/containerApps@2024-03-01' existing = if (exists) {
  name: name
}

output image string = exists ? existingApp!.properties.template.containers[0].image : ''
