// Creates a Connector Namespace (Microsoft.Web/connectorGateways) with a SharePoint MCP server that signs every user
// in with their own account (per-user authentication, OnBehalfOfUser). Each user creates their own SharePoint
// connection on first use, so the namespace holds no shared connection and no credentials, and every tool sees only
// what that user can see in SharePoint.
// The site address is a fixed user parameter: the agent can't point the tools at another site.
// A per-user MCP server accepts a call only when two access policies match: one for the calling application (the
// token exchange app that Azure AI Gateway signs in as) and one for the user or a group the user belongs to.
// A deployment sends a PUT, which replaces the whole MCP server, so keep this template as its only source of truth.

@description('Connector Namespace name.')
param namespaceName string

@description('Region of the Connector Namespace.')
param location string = resourceGroup().location

@description('Tags of the Connector Namespace.')
param tags object = {}

@description('MCP server name. It becomes part of the MCP endpoint URL.')
param serverName string = 'sharepoint-docs'

@description('Address of the SharePoint site that the tools read and write, like https://contoso.sharepoint.com/sites/Policies.')
param siteUrl string

@description('Client ID of the token exchange app that Azure AI Gateway signs in as: the caller that the application policy allows.')
param tokenExchangeAppId string

@description('Object IDs of the users or groups that may call the tools. Each gets an access policy.')
param allowedPrincipals array = []

@description('Type of the principals in allowedPrincipals: User or Group.')
@allowed([ 'User', 'Group' ])
param allowedPrincipalType string = 'User'

var tenantId = tenant().tenantId

// The site address of every operation: set by the template, hidden from the agent.
var siteParameter = {
  name: 'dataset'
  displayName: 'Site Address'
  value: siteUrl
  displayValue: siteUrl
  isRequired: true
  schema: {
    type: 'string'
  }
}

#disable-next-line BCP081
resource namespace 'Microsoft.Web/connectorGateways@2026-05-01-preview' = {
  name: namespaceName
  location: location
  tags: tags
  properties: {}
}

#disable-next-line BCP081
resource mcpServer 'Microsoft.Web/connectorGateways/mcpserverconfigs@2026-05-01-preview' = {
  parent: namespace
  name: serverName
  properties: {
    description: 'SharePoint documents of one site for the signed-in user, on their behalf and with their own consent.'
    // Per-user authentication: the server calls SharePoint with the caller's own connection.
    authenticationMode: 'OnBehalfOfUser'
    // Only Microsoft Entra ID tokens: no API keys.
    disableApiKeyAuth: true
    state: 'Enabled'
    settings: {
      enableConsentElicitation: false
    }
    policies: []
    connectors: [
      {
        name: 'sharepointonline'
        displayName: 'SharePoint'
        description: 'Find, read, and create documents in one SharePoint site as the signed-in user.'
        operations: [
          {
            name: 'GetFileItems'
            toolName: 'list_documents'
            displayName: 'Get files (properties only)'
            description: 'Lists the files and folders of a document library in the site, with their names, paths, and who changed them last.'
            annotations: {
              destructiveHint: false
              idempotentHint: true
              openWorldHint: true
              readOnlyHint: true
            }
            agentParameters: [
              {
                name: 'table'
                isRequired: true
                schema: {
                  type: 'string'
                  description: 'Display name of the document library, like Documents.'
                  default: 'Documents'
                }
              }
              {
                name: 'folderPath'
                schema: {
                  type: 'string'
                  description: 'Folder inside the library to list, like /Shared Documents/Policies. Leave empty to list the whole library.'
                }
              }
              {
                name: 'viewScopeOption'
                schema: {
                  type: 'string'
                  description: 'Set to RecursiveAll to include the files in every subfolder. Leave empty for the current folder only.'
                }
              }
            ]
            userParameters: [ siteParameter ]
          }
          {
            name: 'GetFileContentByPath'
            toolName: 'read_document'
            displayName: 'Get file content using path'
            description: 'Reads the content of a file in the site from its path.'
            annotations: {
              destructiveHint: false
              idempotentHint: true
              openWorldHint: true
              readOnlyHint: true
            }
            agentParameters: [
              {
                name: 'path'
                isRequired: true
                schema: {
                  type: 'string'
                  description: 'Site-relative path of the file, like /Shared Documents/travel-policy.txt. Text files (.txt) come back as text.'
                }
              }
            ]
            userParameters: [ siteParameter ]
          }
          {
            name: 'CreateFile'
            toolName: 'create_document'
            displayName: 'Create file'
            description: 'Creates a file in a document library of the site, as the signed-in user.'
            annotations: {
              destructiveHint: false
              idempotentHint: false
              openWorldHint: true
              readOnlyHint: false
            }
            agentParameters: [
              {
                name: 'folderPath'
                isRequired: true
                schema: {
                  type: 'string'
                  description: 'Library and folder of the new file, starting with the library, like Shared Documents.'
                  default: 'Shared Documents'
                }
              }
              {
                name: 'name'
                isRequired: true
                schema: {
                  type: 'string'
                  description: 'File name with its extension, like trip-summary.txt. Use .txt for text so that read_document can return it as text.'
                }
              }
              {
                name: 'body'
                isRequired: true
                schema: {
                  type: 'string'
                  description: 'Content of the file, base64-encoded. Encode the text as UTF-8, then base64.'
                }
              }
            ]
            userParameters: [ siteParameter ]
          }
        ]
      }
    ]
  }
}

// The calling application: Azure AI Gateway signs in as the token exchange app.
#disable-next-line BCP081
resource appPolicy 'Microsoft.Web/connectorGateways/mcpserverconfigs/accessPolicies@2026-05-01-preview' = {
  parent: mcpServer
  name: 'app-${tokenExchangeAppId}'
  properties: {
    principalType: 'Application'
    principal: {
      type: 'ActiveDirectory'
      identity: {
        clientId: tokenExchangeAppId
        tenantId: tenantId
      }
    }
  }
}

// The users (or groups) who may call the tools.
#disable-next-line BCP081
resource userPolicies 'Microsoft.Web/connectorGateways/mcpserverconfigs/accessPolicies@2026-05-01-preview' = [
  for principal in allowedPrincipals: {
    parent: mcpServer
    name: '${toLower(allowedPrincipalType)}-${principal}'
    properties: {
      principalType: allowedPrincipalType
      principal: {
        type: 'ActiveDirectory'
        identity: {
          objectId: principal
          tenantId: tenantId
        }
      }
    }
  }
]

output namespaceName string = namespace.name
output namespaceId string = namespace.id
output serverName string = mcpServer.name
output mcpEndpointUrl string = mcpServer.properties.mcpEndpointUrl
