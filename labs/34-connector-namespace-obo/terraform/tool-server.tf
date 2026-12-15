# Registers the Outlook MCP server of the Connector Namespace as the gateway's outlook-mail MCP server. Its endpoint
# signs in with Microsoft Entra ID on-behalf-of: for each call, the gateway exchanges the caller's token for an Azure
# API Connections token (https://apihub.azure.com/Runtime.All) issued to the same user, so the connector sends mail as
# that user. It signs in as the token exchange app with the gateway identity. Then it assigns you AI Gateway Tools
# User on the server and AI Gateway Models User on the default workspace, so your agent calls both with your token.
locals {
  tools_user_role_id  = "dce03f8d-857f-4e40-a90d-67770fa6ecd2"
  models_user_role_id = "a6b68e3d-a1f0-4c60-8678-237c050cf4ea"
  connector_mcp_url   = azapi_resource.outlook_mcp.output.properties.mcpEndpointUrl
}

# Terraform sends a PUT, which replaces the whole MCP server, so keep this configuration as its only source of truth.
resource "azapi_resource" "tool_server" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/toolServers@2026-11-01"
  name      = "outlook-mail"
  parent_id = local.workspace_id

  body = {
    properties = {
      displayName    = "Outlook mail"
      description    = "Office 365 Outlook tools of a Connector Namespace, called as the signed-in user with Microsoft Entra ID on-behalf-of."
      toolServerType = "mcp"
      accessState    = "active"
      # Connector Namespace MCP servers support only 2025-06-18. With another version, tool calls fail with 502.
      versions  = ["2025-06-18"]
      allowList = ["*"]
      endpoints = [
        {
          namespace = "outlook"
          kind      = "mcp"
          mode      = "failClosed"
          mcp = {
            endpoint  = { url = local.connector_mcp_url }
            transport = "streamableHttp"
          }
          authentication = {
            oauth2 = {
              grantType = "tokenExchange"
              tokenExchange = {
                profile = "entraOnBehalfOf"
                federatedClientApplication = {
                  applicationId = azuread_application.token_exchange.client_id
                  appCredential = {
                    type = "userAssignedManagedIdentity"
                    # The client ID, not the principal ID.
                    clientId = azurerm_user_assigned_identity.gateway.client_id
                  }
                }
                # The delegated permission of Azure API Connections. The gateway rejects /.default.
                scopes = ["https://apihub.azure.com/Runtime.All"]
              }
            }
          }
        },
      ]
    }
  }

  schema_validation_enabled = false

  depends_on = [
    azuread_application_identifier_uri.token_exchange,
    azuread_application_federated_identity_credential.gateway,
    azuread_application_pre_authorized.ai_gateway,
    azuread_service_principal_delegated_permission_grant.token_exchange,
    azapi_resource.app_policy,
    azapi_resource.user_policy,
  ]
}

resource "azurerm_role_assignment" "tools_user" {
  name               = uuidv5("url", "${azapi_resource.tool_server.id}/${local.principal_id}/${local.tools_user_role_id}")
  scope              = azapi_resource.tool_server.id
  role_definition_id = "/subscriptions/${data.azapi_client_config.current.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/${local.tools_user_role_id}"
  principal_id       = local.principal_id
  principal_type     = "User"
}

resource "azurerm_role_assignment" "models_user" {
  name               = uuidv5("url", "${local.workspace_id}/${local.principal_id}/${local.models_user_role_id}")
  scope              = local.workspace_id
  role_definition_id = "/subscriptions/${data.azapi_client_config.current.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/${local.models_user_role_id}"
  principal_id       = local.principal_id
  principal_type     = "User"
}
