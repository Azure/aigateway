// Registers the token exchange app of the on-behalf-of chain with the Microsoft Graph Bicep extension
// (bicepconfig.json). The gateway signs in as this app to exchange the user's token for a token to Azure API
// Connections, the API of Connector Namespaces. The app:
//   - exposes FederationApp.Access, pre-authorized for Azure AI Gateway, at api://<client ID>;
//   - holds tenant-wide consent for the delegated Runtime.All permission of Azure API Connections;
//   - trusts the gateway's user-assigned managed identity through a federated credential, so it needs no secret.
// The extension creates or updates the application by its uniqueName and never deletes it: the lab's Clean up does.
extension microsoftGraphV1

@description('Prefix of the application name.')
param baseName string

@description('Principal (object) ID of the gateway\'s user-assigned managed identity, the subject of the federated credential.')
param gatewayIdentityPrincipalId string

@description('Object ID of the owner of the application. The default is the user or service principal that deploys.')
param ownerObjectId string = deployer().objectId

var tenantId = tenant().tenantId
var aiGatewayAppId = '18550318-e177-4205-a743-6816d6fcdc3f'
// Azure API Connections: the audience (https://apihub.azure.com) of the tokens that Connector Namespaces accept.
var apiConnectionsAppId = 'fe053c5f-3692-4f14-aef2-ee34fc081cae'
var owners = { relationships: [ ownerObjectId ] }

var tokenExchangeName = '${baseName}-token-exchange'
var federationScopeId = guid(tenantId, tokenExchangeName, 'FederationApp.Access')

// The service principals of Azure AI Gateway and Azure API Connections in your tenant: created when they're
// missing, left as they are otherwise.
resource aiGatewaySp 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: aiGatewayAppId
}

resource apiConnectionsSp 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: apiConnectionsAppId
}

var runtimeAllScopeId = filter(apiConnectionsSp.oauth2PermissionScopes, s => s.value == 'Runtime.All')[0].id

resource tokenExchangeApp 'Microsoft.Graph/applications@v1.0' = {
  uniqueName: tokenExchangeName
  displayName: tokenExchangeName
  signInAudience: 'AzureADMyOrg'
  owners: owners
  api: {
    requestedAccessTokenVersion: 2
    oauth2PermissionScopes: [
      {
        id: federationScopeId
        value: 'FederationApp.Access'
        type: 'User'
        isEnabled: true
        adminConsentDisplayName: 'Exchange user tokens through Azure AI Gateway'
        adminConsentDescription: 'Allows Azure AI Gateway to exchange the signed-in user\'s token through this app.'
        userConsentDisplayName: 'Let Azure AI Gateway act on your behalf'
        userConsentDescription: 'Allows Azure AI Gateway to call connector tools on your behalf.'
      }
    ]
    // Azure AI Gateway can request FederationApp.Access without a consent prompt.
    preAuthorizedApplications: [
      {
        appId: aiGatewaySp.appId
        delegatedPermissionIds: [ federationScopeId ]
      }
    ]
  }
  requiredResourceAccess: [
    {
      // Azure API Connections › Runtime.All (delegated): call connectors as the signed-in user.
      resourceAppId: apiConnectionsAppId
      resourceAccess: [
        {
          id: runtimeAllScopeId
          type: 'Scope'
        }
      ]
    }
  ]

  // The gateway's user-assigned identity signs in as this app. The subject is the identity's principal ID.
  resource gatewayCredential 'federatedIdentityCredentials@v1.0' = {
    name: '${tokenExchangeApp.uniqueName}/ai-gateway'
    description: 'Azure AI Gateway user-assigned managed identity'
    audiences: [ 'api://AzureADTokenExchange' ]
    issuer: '${environment().authentication.loginEndpoint}${tenantId}/v2.0'
    subject: gatewayIdentityPrincipalId
  }
}

resource tokenExchangeSp 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: tokenExchangeApp.appId
  owners: owners
}

// The gateway addresses the token exchange app as api://<client ID>. With another URI, tool calls fail with 502.
module tokenExchangeUri '../../33-copilot-obo-mcp/infra/app-identifier-uri.bicep' = {
  name: 'aigw-token-exchange-uri'
  params: {
    uniqueName: tokenExchangeApp.uniqueName
    displayName: tokenExchangeApp.displayName
    appId: tokenExchangeApp.appId
  }
}

// Tenant-wide admin consent: the token exchange app may call Azure API Connections as any user of the tenant.
resource runtimeConsent 'Microsoft.Graph/oauth2PermissionGrants@v1.0' = {
  clientId: tokenExchangeSp.id
  resourceId: apiConnectionsSp.id
  consentType: 'AllPrincipals'
  scope: 'Runtime.All'
}

output tokenExchangeAppId string = tokenExchangeUri.outputs.appId
output tokenExchangeObjectId string = tokenExchangeApp.id
