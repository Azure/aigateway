# Registers the SharePoint MCP server of the Connector Namespace as the gateway's sharepoint-docs MCP server. Its
# endpoint signs in with Microsoft Entra ID on-behalf-of: for each call, the gateway exchanges the caller's token for
# an Azure API Connections token (https://apihub.azure.com/Runtime.All) issued to the same user, so the connector reads
# and writes SharePoint as that user. It signs in as the token exchange app with the gateway identity. Then it assigns
# you AI Gateway Tools User on the server, so the toolbox calls the tools with your token.
locals {
  tools_user_role_id = "dce03f8d-857f-4e40-a90d-67770fa6ecd2"
  connector_mcp_url  = azapi_resource.sharepoint_mcp.output.properties.mcpEndpointUrl
}

# Terraform sends a PUT, which replaces the whole MCP server, so keep this configuration as its only source of truth.
resource "azapi_resource" "tool_server" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/toolServers@2026-11-01"
  name      = "sharepoint-docs"
  parent_id = local.workspace_id

  body = {
    properties = {
      displayName    = "SharePoint"
      description    = "SharePoint tools of a Connector Namespace, called as the signed-in user with Microsoft Entra ID on-behalf-of."
      toolServerType = "mcp"
      accessState    = "active"
      # Connector Namespace MCP servers support only 2025-06-18. With another version, tool calls fail with 502.
      versions  = ["2025-06-18"]
      allowList = ["*"]
      endpoints = [
        {
          namespace = "sharepoint"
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
