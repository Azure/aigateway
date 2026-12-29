# Creates a Connector Namespace (Microsoft.Web/connectorGateways) with a SharePoint MCP server that signs every user in
# with their own account (per-user authentication, OnBehalfOfUser). Each user creates their own SharePoint connection
# on first use, so the namespace holds no shared connection and no credentials, and every tool sees only what that
# user can see in SharePoint. The site address is a fixed user parameter: the agent can't point the tools at another
# site.
# A per-user MCP server accepts a call only when two access policies match: one for the calling application (the
# token exchange app that Azure AI Gateway signs in as) and one for the user or a group the user belongs to.
# Connector Namespaces have no Terraform schema yet, so azapi sends the bodies as they are.
locals {
  # The site address of every operation: set by the configuration, hidden from the agent.
  site_parameter = {
    name         = "dataset"
    displayName  = "Site Address"
    value        = var.site_url
    displayValue = var.site_url
    isRequired   = true
    schema       = { type = "string" }
  }
}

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
resource "azapi_resource" "sharepoint_mcp" {
  type      = "Microsoft.Web/connectorGateways/mcpserverconfigs@2026-05-01-preview"
  name      = "sharepoint-docs"
  parent_id = azapi_resource.connector_namespace.id

  body = {
    properties = {
      description = "SharePoint documents of one site for the signed-in user, on their behalf and with their own consent."
      # Per-user authentication: the server calls SharePoint with the caller's own connection.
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
          name        = "sharepointonline"
          displayName = "SharePoint"
          description = "Find, read, and create documents in one SharePoint site as the signed-in user."
          operations = [
            {
              name        = "GetFileItems"
              toolName    = "list_documents"
              displayName = "Get files (properties only)"
              description = "Lists the files and folders of a document library in the site, with their names, paths, and who changed them last."
              annotations = {
                destructiveHint = false
                idempotentHint  = true
                openWorldHint   = true
                readOnlyHint    = true
              }
              agentParameters = [
                {
                  name       = "table"
                  isRequired = true
                  schema = {
                    type        = "string"
                    description = "Display name of the document library, like Documents."
                    default     = "Documents"
                  }
                },
                {
                  name = "folderPath"
                  schema = {
                    type        = "string"
                    description = "Folder inside the library to list, like /Shared Documents/Policies. Leave empty to list the whole library."
                  }
                },
                {
                  name = "viewScopeOption"
                  schema = {
                    type        = "string"
                    description = "Set to RecursiveAll to include the files in every subfolder. Leave empty for the current folder only."
                  }
                },
              ]
              userParameters = [local.site_parameter]
            },
            {
              name        = "GetFileContentByPath"
              toolName    = "read_document"
              displayName = "Get file content using path"
              description = "Reads the content of a file in the site from its path."
              annotations = {
                destructiveHint = false
                idempotentHint  = true
                openWorldHint   = true
                readOnlyHint    = true
              }
              agentParameters = [
                {
                  name       = "path"
                  isRequired = true
                  schema = {
                    type        = "string"
                    description = "Site-relative path of the file, like /Shared Documents/travel-policy.txt. Text files (.txt) come back as text."
                  }
                },
              ]
              userParameters = [local.site_parameter]
            },
            {
              name        = "CreateFile"
              toolName    = "create_document"
              displayName = "Create file"
              description = "Creates a file in a document library of the site, as the signed-in user."
              annotations = {
                destructiveHint = false
                idempotentHint  = false
                openWorldHint   = true
                readOnlyHint    = false
              }
              agentParameters = [
                {
                  name       = "folderPath"
                  isRequired = true
                  schema = {
                    type        = "string"
                    description = "Library and folder of the new file, starting with the library, like Shared Documents."
                    default     = "Shared Documents"
                  }
                },
                {
                  name       = "name"
                  isRequired = true
                  schema = {
                    type        = "string"
                    description = "File name with its extension, like trip-summary.txt. Use .txt for text so that read_document can return it as text."
                  }
                },
                {
                  name       = "body"
                  isRequired = true
                  schema = {
                    type        = "string"
                    description = "Content of the file, base64-encoded. Encode the text as UTF-8, then base64."
                  }
                },
              ]
              userParameters = [local.site_parameter]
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
  parent_id = azapi_resource.sharepoint_mcp.id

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
  parent_id = azapi_resource.sharepoint_mcp.id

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
