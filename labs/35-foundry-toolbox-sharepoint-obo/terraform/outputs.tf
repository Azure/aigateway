# The same values as the azd outputs of the Bicep track. infra/create_agent.py reads FOUNDRY_PROJECT_ENDPOINT,
# AZURE_AI_PROJECT_ID, TOOLBOX_APP_ID, and MCP_ENDPOINT.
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

output "toolbox_app_id" {
  value = azuread_application.toolbox.client_id
}

output "gateway_identity_client_id" {
  value = azurerm_user_assigned_identity.gateway.client_id
}

output "azure_ai_account_name" {
  value = azurerm_cognitive_account.foundry.name
}

output "azure_ai_project_name" {
  value = azurerm_cognitive_account_project.project.name
}

output "azure_ai_project_id" {
  value = azurerm_cognitive_account_project.project.id
}

output "foundry_project_endpoint" {
  value = "https://${azurerm_cognitive_account.foundry.custom_subdomain_name}.services.ai.azure.com/api/projects/${azurerm_cognitive_account_project.project.name}"
}

output "azure_ai_model_deployment_name" {
  value = azurerm_cognitive_deployment.model.name
}
