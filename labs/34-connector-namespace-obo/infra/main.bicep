// Lab 34 with azd: "azd up" creates the resource group rg-<environment name> and the quick start's gateway and
// Foundry model (without an API key). It attaches a user-assigned identity to the gateway, registers the token
// exchange app in Microsoft Entra ID, and creates a Connector Namespace with a per-user Office 365 Outlook MCP server.
// Then it registers that server as the outlook-mail MCP server of the gateway with an on-behalf-of endpoint, and
// assigns AI Gateway Models User on the workspace and AI Gateway Tools User on the server to you.
targetScope = 'subscription'

@description('azd environment name. The resource group is rg-<environmentName>.')
@minLength(1)
@maxLength(60)
param environmentName string

@description('Region for every resource. Pick one where AI Gateway, Connector Namespaces, and the lab\'s Foundry model are available. List them with az provider show --namespace Microsoft.ApiManagement.')
@metadata({ azd: { type: 'location' } })
param location string

@description('Object ID of the user who runs the agent. azd sets AZURE_PRINCIPAL_ID to the signed-in user.')
param principalId string = ''

var suffix = take(uniqueString(subscription().id, environmentName, location), 6)
var tags = { 'azd-env-name': environmentName }

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

// The quick start's template: a gateway and a Foundry model behind an alias, with no API key.
module base '../../quickstart/infra/resources.bicep' = {
  name: 'aigw-base'
  scope: rg
  params: {
    location: location
    tags: tags
    gatewayName: 'aigw-${suffix}'
    foundryName: 'aigw${suffix}'
    createApiKey: false
  }
}

// The identity, the token exchange app, and the Connector Namespace with its Outlook MCP server.
module backend 'backend.bicep' = {
  name: 'aigw-backend'
  scope: rg
  params: {
    suffix: suffix
    location: location
    tags: tags
    principalId: principalId
  }
}

// Lab 12's template: attaches the user-assigned identity and keeps the system-assigned identity.
module gatewayIdentity '../../12-backend-identity/infra/gateway-identity.bicep' = {
  name: 'aigw-gateway-identity'
  scope: rg
  params: {
    gatewayName: base.outputs.gatewayName
    location: location
    tags: tags
    identityId: backend.outputs.gatewayIdentityId
  }
}

module toolServer 'obo-tool-server.bicep' = {
  name: 'aigw-obo-tool-server'
  scope: rg
  params: {
    gatewayName: gatewayIdentity.outputs.gatewayName
    backendUrl: backend.outputs.connectorMcpUrl
    tokenExchangeAppId: backend.outputs.tokenExchangeAppId
    gatewayIdentityClientId: backend.outputs.gatewayIdentityClientId
    principalId: principalId
  }
}

// Lab 11's template: AI Gateway Models User on the default workspace, so your agent calls the model with your token.
module modelsUser '../../11-entra-rbac/infra/role-assignment.bicep' = if (!empty(principalId)) {
  name: 'aigw-models-user'
  scope: rg
  params: {
    gatewayName: base.outputs.gatewayName
    principalId: principalId
    role: 'models'
    scope: 'workspace'
  }
}

output AZURE_RESOURCE_GROUP string = rg.name
output AI_GATEWAY_NAME string = base.outputs.gatewayName
output AI_GATEWAY_ID string = base.outputs.gatewayId
output AI_GATEWAY_URL string = base.outputs.gatewayUrl
output AI_GATEWAY_MODEL string = base.outputs.aliasName
output MCP_SERVER string = 'outlook-mail'
output MCP_ENDPOINT string = toolServer.outputs.mcpEndpoint
output CONNECTOR_NAMESPACE string = backend.outputs.namespaceName
output CONNECTOR_MCP_URL string = backend.outputs.connectorMcpUrl
output TOKEN_EXCHANGE_APP_ID string = backend.outputs.tokenExchangeAppId
output GATEWAY_IDENTITY_CLIENT_ID string = backend.outputs.gatewayIdentityClientId
