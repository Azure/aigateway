// Lab 35 with azd: "azd up" creates the resource group rg-<environment name>, a gateway with no models, and a Foundry
// resource with a project and a model deployment for the agent. It attaches a user-assigned identity to the gateway,
// registers the token exchange app and the toolbox's client app in Microsoft Entra ID, and creates a Connector
// Namespace with a per-user SharePoint MCP server. Then it registers that server as the sharepoint-docs MCP server of the
// gateway with an on-behalf-of endpoint, and assigns AI Gateway Tools User on the server and Foundry User on the
// Foundry resource to you.
targetScope = 'subscription'

@description('azd environment name. The resource group is rg-<environmentName>.')
@minLength(1)
@maxLength(60)
param environmentName string

@description('Region for every resource. Pick one where AI Gateway, Connector Namespaces, the Copilot harness, and the lab\'s model are available, like swedencentral.')
@metadata({ azd: { type: 'location' } })
param location string

@description('Address of the SharePoint site that the agent reads and writes, like https://contoso.sharepoint.com/sites/Policies.')
param siteUrl string

@description('Object ID of the user who runs the agent. azd sets AZURE_PRINCIPAL_ID to the signed-in user.')
param principalId string = ''

var suffix = take(uniqueString(subscription().id, environmentName, location), 6)
var tags = { 'azd-env-name': environmentName }

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

// Lab 01's template: a gateway. The agent's model is in Foundry, so the gateway needs no model.
module gateway '../../01-provision-gateway/infra/gateway.bicep' = {
  name: 'aigw-gateway'
  scope: rg
  params: {
    gatewayName: 'aigw-${suffix}'
    location: location
    tags: tags
  }
}

module foundry 'foundry.bicep' = {
  name: 'aigw-foundry'
  scope: rg
  params: {
    accountName: 'aigw${suffix}'
    location: location
    tags: tags
    principalId: principalId
  }
}

// The identity, the two app registrations, and the Connector Namespace with its SharePoint MCP server.
module backend 'backend.bicep' = {
  name: 'aigw-backend'
  scope: rg
  params: {
    suffix: suffix
    location: location
    tags: tags
    siteUrl: siteUrl
    principalId: principalId
  }
}

// Lab 12's template: attaches the user-assigned identity and keeps the system-assigned identity.
module gatewayIdentity '../../12-backend-identity/infra/gateway-identity.bicep' = {
  name: 'aigw-gateway-identity'
  scope: rg
  params: {
    gatewayName: gateway.outputs.gatewayName
    location: location
    tags: tags
    identityId: backend.outputs.gatewayIdentityId
  }
}

// Lab 34's template: the sharepoint-docs MCP server of the gateway, with an on-behalf-of endpoint.
module toolServer '../../34-connector-namespace-obo/infra/obo-tool-server.bicep' = {
  name: 'aigw-obo-tool-server'
  scope: rg
  params: {
    gatewayName: gatewayIdentity.outputs.gatewayName
    serverName: 'sharepoint-docs'
    namespace: 'sharepoint'
    displayName: 'SharePoint'
    serverDescription: 'SharePoint tools of a Connector Namespace, called as the signed-in user with Microsoft Entra ID on-behalf-of.'
    backendUrl: backend.outputs.connectorMcpUrl
    tokenExchangeAppId: backend.outputs.tokenExchangeAppId
    gatewayIdentityClientId: backend.outputs.gatewayIdentityClientId
    principalId: principalId
  }
}

output AZURE_RESOURCE_GROUP string = rg.name
output AI_GATEWAY_NAME string = gateway.outputs.gatewayName
output AI_GATEWAY_ID string = gateway.outputs.gatewayId
output AI_GATEWAY_URL string = gateway.outputs.gatewayUrl
output MCP_SERVER string = 'sharepoint-docs'
output MCP_ENDPOINT string = toolServer.outputs.mcpEndpoint
output CONNECTOR_NAMESPACE string = backend.outputs.namespaceName
output CONNECTOR_MCP_URL string = backend.outputs.connectorMcpUrl
output TOKEN_EXCHANGE_APP_ID string = backend.outputs.tokenExchangeAppId
output TOOLBOX_APP_ID string = backend.outputs.toolboxAppId
output GATEWAY_IDENTITY_CLIENT_ID string = backend.outputs.gatewayIdentityClientId
output AZURE_AI_ACCOUNT_NAME string = foundry.outputs.accountName
output AZURE_AI_PROJECT_NAME string = foundry.outputs.projectName
output AZURE_AI_PROJECT_ID string = foundry.outputs.projectId
output FOUNDRY_PROJECT_ENDPOINT string = foundry.outputs.projectEndpoint
output AZURE_AI_MODEL_DEPLOYMENT_NAME string = foundry.outputs.modelDeploymentName
