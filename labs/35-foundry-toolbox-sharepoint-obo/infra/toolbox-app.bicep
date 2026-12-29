// Registers the toolbox's client app in Microsoft Entra ID with the Microsoft Graph Bicep extension
// (bicepconfig.json). The Foundry toolbox's OAuth 2.0 connection signs each user in with this app and gets a token for
// Azure AI Gateway (scope Data.All) issued to that user, then calls the gateway's MCP server with it. The app holds
// tenant-wide consent for Data.All, and for openid and offline_access, so users get no Microsoft Entra consent prompt.
// The extension creates or updates the app by its uniqueName and never deletes it: the lab's Clean up does.
// It can't create client secrets or read the connection's redirect URI, so the lab adds both after the deployment.
// This declaration leaves out the redirect URIs, so a new deployment keeps the ones you added.
extension microsoftGraphV1

@description('Unique name and display name of the application.')
param appName string

@description('Object ID of the owner of the application. The default is the user or service principal that deploys.')
param ownerObjectId string = deployer().objectId

var aiGatewayAppId = '18550318-e177-4205-a743-6816d6fcdc3f'
var graphAppId = '00000003-0000-0000-c000-000000000000'
var owners = { relationships: [ ownerObjectId ] }

// Azure AI Gateway's service principal in your tenant: created when it's missing, left as it is otherwise.
resource aiGatewaySp 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: aiGatewayAppId
}

resource graphSp 'Microsoft.Graph/servicePrincipals@v1.0' existing = {
  appId: graphAppId
}

var dataAllScopeId = filter(aiGatewaySp.oauth2PermissionScopes, s => s.value == 'Data.All')[0].id
var signInScopes = map(
  filter(graphSp.oauth2PermissionScopes, s => contains([ 'openid', 'offline_access' ], s.value)),
  s => { id: s.id, type: 'Scope' }
)

resource toolboxApp 'Microsoft.Graph/applications@v1.0' = {
  uniqueName: appName
  displayName: appName
  signInAudience: 'AzureADMyOrg'
  owners: owners
  requiredResourceAccess: [
    {
      resourceAppId: aiGatewayAppId
      resourceAccess: [
        {
          id: dataAllScopeId
          type: 'Scope'
        }
      ]
    }
    {
      // openid and offline_access let the toolbox sign the user in and refresh the token.
      resourceAppId: graphAppId
      resourceAccess: signInScopes
    }
  ]
}

resource toolboxSp 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: toolboxApp.appId
  owners: owners
}

resource gatewayConsent 'Microsoft.Graph/oauth2PermissionGrants@v1.0' = {
  clientId: toolboxSp.id
  resourceId: aiGatewaySp.id
  consentType: 'AllPrincipals'
  scope: 'Data.All'
}

resource signInConsent 'Microsoft.Graph/oauth2PermissionGrants@v1.0' = {
  clientId: toolboxSp.id
  resourceId: graphSp.id
  consentType: 'AllPrincipals'
  scope: 'openid offline_access'
}

output appId string = toolboxApp.appId
output objectId string = toolboxApp.id
