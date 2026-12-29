// Publishes one Microsoft Foundry model deployment through an existing AI Gateway:
// grants the gateway's managed identity the Foundry User role on the account, creates a Foundry model
// provider that authenticates with that identity, registers the deployment as a backend model, publishes a
// callable alias for it. Named-key creation is an explicit option for dedicated key-client exercises.
// Mirrors the Foundry provider and model registration in infra/ai-gateway/main.bicep of the reference sample.
// The lab's main.bicep calls it with azd, and other labs call it as a module. You can also deploy it on its own
// to a gateway you already have with "az deployment group create".
targetScope = 'resourceGroup'

@description('Name of the existing AI Gateway (Microsoft.ApiManagement/aigateways) in this resource group.')
param gatewayName string

@description('Resource ID of the Foundry (Azure AI Services) or Azure OpenAI account. It can be in another resource group or subscription.')
param foundryAccountId string

@description('Name of the model deployment in that account, for example gpt-5-mini.')
param deploymentName string

@description('Version of the deployed model, for example 2025-08-07. Optional.')
param modelVersion string = ''

@description('Name of the model provider to create in the gateway.')
param providerName string = 'foundry-models'

@description('Callable alias that clients send in the request "model" field.')
param aliasName string = deploymentName

@description('Name of the runtime API key to create for the first app.')
param apiKeyName string = 'app-first-call'

@description('Display name of the runtime API key.')
param apiKeyDisplayName string = 'First call app key'

@description('Create a named key only after a gateway Owner enables key-based access. Does not enable key-based access.')
param createApiKey bool = false

@description('Tokens per minute that each caller identity can use on this model.')
@minValue(1)
param tokensPerMinute int = 10000

var foundryAccountName = last(split(foundryAccountId, '/'))
var foundrySubscriptionId = split(foundryAccountId, '/')[2]
var foundryResourceGroup = split(foundryAccountId, '/')[4]
var deploymentId = '${foundryAccountId}/deployments/${deploymentName}'

#disable-next-line BCP081
resource aiGateway 'Microsoft.ApiManagement/aigateways@2026-11-01' existing = {
  name: gatewayName
}

#disable-next-line BCP081
resource defaultWorkspace 'Microsoft.ApiManagement/aigateways/workspaces@2026-11-01' existing = {
  parent: aiGateway
  name: 'default'
}

resource foundryAccount 'Microsoft.CognitiveServices/accounts@2025-04-01-preview' existing = {
  scope: resourceGroup(foundrySubscriptionId, foundryResourceGroup)
  name: foundryAccountName
}

var foundryEndpoint = foundryAccount.properties.endpoint
var normalizedFoundryEndpoint = endsWith(foundryEndpoint, '/') ? foundryEndpoint : '${foundryEndpoint}/'

module foundryUserRole './foundry-user-role.bicep' = {
  name: take('foundry-user-${uniqueString(aiGateway.id, foundryAccountId)}', 64)
  scope: resourceGroup(foundrySubscriptionId, foundryResourceGroup)
  params: {
    foundryAccountName: foundryAccountName
    gatewayPrincipalId: aiGateway.identity.principalId
    gatewayResourceId: aiGateway.id
  }
}

#disable-next-line BCP081
resource foundryProvider 'Microsoft.ApiManagement/aigateways/workspaces/modelProviders@2026-11-01' = {
  parent: defaultWorkspace
  name: providerName
  dependsOn: [
    foundryUserRole
  ]
  properties: {
    modelProviderType: 'Foundry'
    displayName: 'Foundry models'
    description: 'Managed-identity Foundry provider created by the first-model-call lab.'
    foundry: {
      endpoint: {
        url: normalizedFoundryEndpoint
      }
      resourceIds: [
        foundryAccountId
      ]
    }
    authentication: {
      managedIdentity: {
        resource: 'https://cognitiveservices.azure.com/'
      }
    }
  }
}

#disable-next-line BCP081
resource model 'Microsoft.ApiManagement/aigateways/workspaces/modelProviders/models@2026-11-01' = {
  parent: foundryProvider
  name: deploymentName
  properties: {
    displayName: deploymentName
    description: 'Foundry deployment ${deploymentName} published through AI Gateway.'
    supportedEndpoints: [
      '/openai/v1/chat/completions'
      '/openai/v1/responses'
    ]
    deployment: {
      resourceId: deploymentId
      modelName: deploymentName
      modelVersion: empty(modelVersion) ? null : modelVersion
    }
    policies: [
      {
        type: 'tokenLimit'
        period: 'minute'
        count: tokensPerMinute
        counterKey: [
          'identity'
        ]
      }
    ]
  }
}

#disable-next-line BCP081
resource alias 'Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01' = {
  parent: defaultWorkspace
  name: aliasName
  properties: {
    backendModels: [
      { resourceId: model.id }
    ]
  }
}

#disable-next-line BCP081
resource runtimeApiKey 'Microsoft.ApiManagement/aigateways/apiKeys@2026-11-01' = if (createApiKey) {
  parent: aiGateway
  name: apiKeyName
  properties: {
    displayName: apiKeyDisplayName
  }
}

output providerName string = foundryProvider.name
output modelName string = model.name
output aliasName string = alias.name
output apiKeyName string = createApiKey ? runtimeApiKey!.name : ''
output gatewayUrl string = 'https://${aiGateway.properties.frontend.defaultHostname}'
output modelEndpoint string = 'https://${aiGateway.properties.frontend.defaultHostname}/default/models/openai/v1'
output foundryUserRoleAssignmentName string = foundryUserRole.outputs.roleAssignmentName
