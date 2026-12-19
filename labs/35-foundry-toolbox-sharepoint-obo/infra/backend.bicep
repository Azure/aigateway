// The connector side of lab 35, in one resource group: the gateway's user-assigned managed identity, lab 34's token
// exchange app registration, the toolbox's client app registration (toolbox-app.bicep), and a Connector Namespace with
// a per-user SharePoint MCP server (connector-namespace.bicep). It doesn't touch the gateway or Foundry: you attach
// the identity and register the MCP server yourself, or main.bicep does it for you with azd. Deploy it on its own with:
//   az deployment group create --resource-group <resource group> --template-file infra/backend.bicep \
//     --parameters siteUrl=<SharePoint site address>
targetScope = 'resourceGroup'

@description('Suffix of the resource and app registration names. The default is unique to the resource group.')
@minLength(3)
@maxLength(13)
param suffix string = take(uniqueString(resourceGroup().id), 6)

@description('Region of the identity and the Connector Namespace.')
param location string = resourceGroup().location

@description('Tags of the Azure resources.')
param tags object = {}

@description('Address of the SharePoint site that the tools read and write, like https://contoso.sharepoint.com/sites/Policies.')
param siteUrl string

@description('Object ID of the user who may call the SharePoint tools. The default is the user who deploys. Empty skips the user access policy.')
param principalId string = deployer().objectId

// The gateway signs in as the token exchange app with this identity.
resource gatewayIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-aigw-${suffix}-gateway'
  location: location
  tags: tags
}

// Lab 34's template: the token exchange app, trusted by the identity through a federated credential.
module entra '../../34-connector-namespace-obo/infra/entra.bicep' = {
  name: 'aigw-entra'
  params: {
    baseName: 'aigw-lab35-${suffix}'
    gatewayIdentityPrincipalId: gatewayIdentity.properties.principalId
  }
}

// The app that the Foundry toolbox signs users in with to call the gateway.
module toolboxApp 'toolbox-app.bicep' = {
  name: 'aigw-toolbox-app'
  params: {
    appName: 'aigw-lab35-${suffix}-foundry-toolbox'
  }
}

module connectors 'connector-namespace.bicep' = {
  name: 'aigw-connector-namespace'
  params: {
    namespaceName: 'cn-aigw-${suffix}'
    location: location
    tags: tags
    siteUrl: siteUrl
    tokenExchangeAppId: entra.outputs.tokenExchangeAppId
    allowedPrincipals: empty(principalId) ? [] : [ principalId ]
  }
}

output gatewayIdentityId string = gatewayIdentity.id
output gatewayIdentityClientId string = gatewayIdentity.properties.clientId
output tokenExchangeAppId string = entra.outputs.tokenExchangeAppId
output toolboxAppId string = toolboxApp.outputs.appId
output namespaceName string = connectors.outputs.namespaceName
output connectorMcpUrl string = connectors.outputs.mcpEndpointUrl
