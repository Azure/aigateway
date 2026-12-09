output "azure_resource_group" {
  value = azurerm_resource_group.rg.name
}

output "ai_gateway_name" {
  value = azapi_resource.gateway.name
}

output "ai_gateway_id" {
  value = azapi_resource.gateway.id
}

output "ai_gateway_url" {
  value = local.gateway_url
}

output "ai_gateway_model" {
  value = azapi_resource.alias.name
}

output "mcp_server" {
  value = azapi_resource.tool_server.name
}

output "mcp_endpoint" {
  value = "${local.gateway_url}/default/toolservers/${azapi_resource.tool_server.name}/mcp"
}

output "connector_namespace" {
  value = azapi_resource.connector_namespace.name
}

output "connector_mcp_url" {
  value = local.connector_mcp_url
}

output "token_exchange_app_id" {
  value = azuread_application.token_exchange.client_id
}

output "gateway_identity_client_id" {
  value = azurerm_user_assigned_identity.gateway.client_id
}
