# Creates a Connector Namespace (Microsoft.Web/connectorGateways) with an Office 365 Outlook MCP server that signs
# every user in with their own account (per-user authentication, OnBehalfOfUser). Each user creates their own Outlook
# connection on first use, so the namespace holds no shared connection and no credentials.
# A per-user MCP server accepts a call only when two access policies match: one for the calling application (the
# token exchange app that Azure AI Gateway signs in as) and one for the user or a group the user belongs to.
# Connector Namespaces have no Terraform schema yet, so azapi sends the bodies as they are.
resource "azapi_resource" "connector_namespace" {
  type      = "Microsoft.Web/connectorGateways@2026-05-01-preview"
  name      = "cn-aigw-${local.suffix}"
  parent_id = azurerm_resource_group.rg.id
  location  = var.location
  tags      = local.tags

  body = {
    properties = {}
  }

  schema_validation_enabled = false
}

# Terraform sends a PUT, which replaces the whole MCP server, so keep this configuration as its only source of truth.
resource "azapi_resource" "outlook_mcp" {
  type      = "Microsoft.Web/connectorGateways/mcpserverconfigs@2026-05-01-preview"
  name      = "outlook-mail"
  parent_id = azapi_resource.connector_namespace.id

  body = {
    properties = {
      description = "Outlook mail for the signed-in user, on their behalf and with their own consent."
      # Per-user authentication: the server calls Outlook with the caller's own connection.
      authenticationMode = "OnBehalfOfUser"
      # Only Microsoft Entra ID tokens: no API keys.
      disableApiKeyAuth = true
      state             = "Enabled"
      settings = {
        enableConsentElicitation = false
      }
      policies = []
      connectors = [
        {
          name        = "office365"
          displayName = "Office 365 Outlook"
          description = "Send and read email as the signed-in user."
          operations = [
            {
              name        = "SendEmailV2"
              toolName    = "send_email"
              displayName = "Send an email (V2)"
              description = "Sends an email from the signed-in user's own mailbox."
              annotations = {
                destructiveHint = false
                idempotentHint  = false
                openWorldHint   = true
                readOnlyHint    = false
              }
              agentParameters = [
                {
                  name       = "emailMessage"
                  isRequired = true
                  schema = {
                    type        = "object"
                    description = "The email to send."
                    properties = {
                      To = {
                        type        = "string"
                        format      = "email"
                        description = "Email addresses of the recipients, separated by semicolons, like someone@contoso.com."
                        required    = true
                      }
                      Subject = {
                        type        = "string"
                        description = "Subject of the email."
                        required    = true
                      }
                      Body = {
                        type        = "string"
                        format      = "html"
                        description = "Body of the email, as HTML or plain text."
                        required    = true
                      }
                      Importance = {
                        type        = "string"
                        description = "Importance of the email."
                        enum        = ["Low", "Normal", "High"]
                        default     = "Normal"
                      }
                    }
                  }
                },
              ]
              userParameters = []
            },
            {
              name        = "GetEmailsV3"
              toolName    = "list_my_emails"
              displayName = "Get emails (V3)"
              description = "Lists emails in the signed-in user's own mailbox (default folder: Inbox), newest first."
              annotations = {
                destructiveHint = false
                idempotentHint  = true
                openWorldHint   = true
                readOnlyHint    = true
              }
              agentParameters = [
                {
                  name = "folderPath"
                  schema = {
                    type        = "string"
                    description = "Mail folder to read (default: Inbox)."
                    default     = "Inbox"
                  }
                },
                {
                  name = "subjectFilter"
                  schema = {
                    type        = "string"
                    description = "Text to look for in the subject line."
                  }
                },
                {
                  name = "fetchOnlyUnread"
                  schema = {
                    type        = "boolean"
                    description = "Return only unread emails."
                    default     = false
                  }
                },
                {
                  name = "top"
                  schema = {
                    type        = "integer"
                    format      = "int32"
                    description = "Number of emails to return (default: 10, max: 1000)."
                    default     = 10
                  }
                },
              ]
              userParameters = []
            },
          ]
        },
      ]
    }
  }

  schema_validation_enabled = false
  response_export_values    = ["properties.mcpEndpointUrl"]
}

# The calling application: Azure AI Gateway signs in as the token exchange app.
resource "azapi_resource" "app_policy" {
  type      = "Microsoft.Web/connectorGateways/mcpserverconfigs/accessPolicies@2026-05-01-preview"
  name      = "app-${azuread_application.token_exchange.client_id}"
  parent_id = azapi_resource.outlook_mcp.id

  body = {
    properties = {
      principalType = "Application"
      principal = {
        type = "ActiveDirectory"
        identity = {
          clientId = azuread_application.token_exchange.client_id
          tenantId = local.tenant_id
        }
      }
    }
  }

  schema_validation_enabled = false
}

# The user who may call the tools. For a group, set principalType to Group and use the group's object ID.
resource "azapi_resource" "user_policy" {
  type      = "Microsoft.Web/connectorGateways/mcpserverconfigs/accessPolicies@2026-05-01-preview"
  name      = "user-${local.principal_id}"
  parent_id = azapi_resource.outlook_mcp.id

  body = {
    properties = {
      principalType = "User"
      principal = {
        type = "ActiveDirectory"
        identity = {
          objectId = local.principal_id
          tenantId = local.tenant_id
        }
      }
    }
  }

  schema_validation_enabled = false
}
