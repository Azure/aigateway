// The connector side of lab 34, in one resource group: the gateway's user-assigned managed identity, the token
// exchange app registration (entra.bicep), and a Connector Namespace with a per-user Office 365 Outlook MCP server
// (connector-namespace.bicep). It doesn't touch the gateway: you attach the identity and register the MCP server
// yourself, or main.bicep does it for you with azd. Deploy it on its own with:
//   az deployment group create --resource-group <resource group> --template-file infra/backend.bicep
targetScope = 'resourceGroup'

@description('Suffix of the resource and app registration names. The default is unique to the resource group.')
@minLength(3)
@maxLength(13)
param suffix string = take(uniqueString(resourceGroup().id), 6)

@description('Region of the identity and the Connector Namespace.')
param location string = resourceGroup().location

@description('Tags of the Azure resources.')
param tags object = {}

@description('Object ID of the user who may send mail through the MCP server. The default is the user who deploys. Empty skips the user access policy.')
param principalId string = deployer().objectId

// The gateway signs in as the token exchange app with this identity.
resource gatewayIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-aigw-${suffix}-gateway'
  location: location
  tags: tags
}

module entra 'entra.bicep' = {
  name: 'aigw-entra'
  params: {
    baseName: 'aigw-lab34-${suffix}'
    gatewayIdentityPrincipalId: gatewayIdentity.properties.principalId
  }
}

module connectors 'connector-namespace.bicep' = {
  name: 'aigw-connector-namespace'
  params: {
    namespaceName: 'cn-aigw-${suffix}'
    location: location
    tags: tags
    tokenExchangeAppId: entra.outputs.tokenExchangeAppId
    allowedPrincipals: empty(principalId) ? [] : [ principalId ]
  }
}

output gatewayIdentityId string = gatewayIdentity.id
output gatewayIdentityClientId string = gatewayIdentity.properties.clientId
output tokenExchangeAppId string = entra.outputs.tokenExchangeAppId
output namespaceName string = connectors.outputs.namespaceName
output connectorMcpUrl string = connectors.outputs.mcpEndpointUrl
