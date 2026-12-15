// Registers the MCP server of a Connector Namespace (by default Outlook, as outlook-mail) on an existing AI Gateway.
// Its endpoint signs in with Microsoft Entra ID on-behalf-of (OBO): for each call, the gateway exchanges the caller's
// token for an Azure API Connections token (https://apihub.azure.com/Runtime.All) issued to the same user, so the
// connector sends mail as that user. The gateway signs in as the token exchange app with its user-assigned managed
// identity, which the gateway must already have. The template also assigns AI Gateway Tools User on the server to a
// user, so that user can call the tools.
// A deployment sends a PUT, which replaces the whole MCP server, so keep this template as its only source of truth.

@description('Name of the existing AI Gateway (Microsoft.ApiManagement/aigateways).')
param gatewayName string

@description('MCP server name. It becomes part of the endpoint URL and cannot be changed after creation.')
param serverName string = 'outlook-mail'

@description('Namespace of the backend. Its tools are published as <namespace>_<tool>.')
param namespace string = 'outlook'

@description('Display name of the MCP server.')
param displayName string = 'Outlook mail'

@description('Description of the MCP server.')
param serverDescription string = 'Office 365 Outlook tools of a Connector Namespace, called as the signed-in user with Microsoft Entra ID on-behalf-of.'

@description('MCP endpoint URL of the Connector Namespace\'s MCP server (mcpEndpointUrl).')
param backendUrl string

@description('Client ID of the token exchange app registration that the gateway signs in as.')
param tokenExchangeAppId string

@description('Client ID (not principal ID) of the gateway\'s user-assigned managed identity that signs in as that app.')
param gatewayIdentityClientId string

@description('Object ID of the user who gets AI Gateway Tools User on the MCP server. Empty skips the role assignment.')
param principalId string = ''

// AI Gateway Tools User: call the tools of an MCP server with a Microsoft Entra ID token.
var toolsUserRoleId = 'dce03f8d-857f-4e40-a90d-67770fa6ecd2'

#disable-next-line BCP081
resource gateway 'Microsoft.ApiManagement/aigateways@2026-11-01' existing = {
  name: gatewayName
}

#disable-next-line BCP081
resource workspace 'Microsoft.ApiManagement/aigateways/workspaces@2026-11-01' existing = {
  parent: gateway
  name: 'default'
}

#disable-next-line BCP081
resource toolServer 'Microsoft.ApiManagement/aigateways/workspaces/toolServers@2026-11-01' = {
  parent: workspace
  name: serverName
  properties: {
    displayName: displayName
    description: serverDescription
    toolServerType: 'mcp'
    accessState: 'active'
    // Connector Namespace MCP servers support only 2025-06-18. With another version, tool calls fail with 502.
    versions: [
      '2025-06-18'
    ]
    allowList: [ '*' ]
    endpoints: [
      {
        namespace: namespace
        kind: 'mcp'
        mode: 'failClosed'
        mcp: {
          endpoint: { url: backendUrl }
          transport: 'streamableHttp'
        }
        authentication: {
          oauth2: {
            grantType: 'tokenExchange'
            tokenExchange: {
              profile: 'entraOnBehalfOf'
              federatedClientApplication: {
                applicationId: tokenExchangeAppId
                appCredential: {
                  type: 'userAssignedManagedIdentity'
                  clientId: gatewayIdentityClientId
                }
              }
              // The delegated permission of Azure API Connections. The gateway rejects /.default.
              scopes: [ 'https://apihub.azure.com/Runtime.All' ]
            }
          }
        }
      }
    ]
  }
}

resource toolsUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(principalId)) {
  name: guid(toolServer.id, principalId, toolsUserRoleId)
  scope: toolServer
  properties: {
    principalId: principalId
    principalType: 'User'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', toolsUserRoleId)
  }
}

output toolServerId string = toolServer.id
output mcpEndpoint string = 'https://${gateway.properties.frontend.defaultHostname}/default/toolservers/${serverName}/mcp'
