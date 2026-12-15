// Creates a Connector Namespace (Microsoft.Web/connectorGateways) with an Office 365 Outlook MCP server that signs
// every user in with their own account (per-user authentication, OnBehalfOfUser). Each user creates their own Outlook
// connection on first use, so the namespace holds no shared connection and no credentials.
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
param serverName string = 'outlook-mail'

@description('Client ID of the token exchange app that Azure AI Gateway signs in as: the caller that the application policy allows.')
param tokenExchangeAppId string

@description('Object IDs of the users or groups that may send mail through the server. Each gets an access policy.')
param allowedPrincipals array = []

@description('Type of the principals in allowedPrincipals: User or Group.')
@allowed([ 'User', 'Group' ])
param allowedPrincipalType string = 'User'

var tenantId = tenant().tenantId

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
    description: 'Outlook mail for the signed-in user, on their behalf and with their own consent.'
    // Per-user authentication: the server calls Outlook with the caller's own connection.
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
        name: 'office365'
        displayName: 'Office 365 Outlook'
        description: 'Send and read email as the signed-in user.'
        operations: [
          {
            name: 'SendEmailV2'
            toolName: 'send_email'
            displayName: 'Send an email (V2)'
            description: 'Sends an email from the signed-in user\'s own mailbox.'
            annotations: {
              destructiveHint: false
              idempotentHint: false
              openWorldHint: true
              readOnlyHint: false
            }
            agentParameters: [
              {
                name: 'emailMessage'
                isRequired: true
                schema: {
                  type: 'object'
                  description: 'The email to send.'
                  properties: {
                    To: {
                      type: 'string'
                      format: 'email'
                      description: 'Email addresses of the recipients, separated by semicolons, like someone@contoso.com.'
                      required: true
                    }
                    Subject: {
                      type: 'string'
                      description: 'Subject of the email.'
                      required: true
                    }
                    Body: {
                      type: 'string'
                      format: 'html'
                      description: 'Body of the email, as HTML or plain text.'
                      required: true
                    }
                    Importance: {
                      type: 'string'
                      description: 'Importance of the email.'
                      enum: [ 'Low', 'Normal', 'High' ]
                      default: 'Normal'
                    }
                  }
                }
              }
            ]
            userParameters: []
          }
          {
            name: 'GetEmailsV3'
            toolName: 'list_my_emails'
            displayName: 'Get emails (V3)'
            description: 'Lists emails in the signed-in user\'s own mailbox (default folder: Inbox), newest first.'
            annotations: {
              destructiveHint: false
              idempotentHint: true
              openWorldHint: true
              readOnlyHint: true
            }
            agentParameters: [
              {
                name: 'folderPath'
                schema: {
                  type: 'string'
                  description: 'Mail folder to read (default: Inbox).'
                  default: 'Inbox'
                }
              }
              {
                name: 'subjectFilter'
                schema: {
                  type: 'string'
                  description: 'Text to look for in the subject line.'
                }
              }
              {
                name: 'fetchOnlyUnread'
                schema: {
                  type: 'boolean'
                  description: 'Return only unread emails.'
                  default: false
                }
              }
              {
                name: 'top'
                schema: {
                  type: 'integer'
                  format: 'int32'
                  description: 'Number of emails to return (default: 10, max: 1000).'
                  default: 10
                }
              }
            ]
            userParameters: []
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
