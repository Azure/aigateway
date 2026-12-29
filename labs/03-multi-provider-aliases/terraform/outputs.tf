output "azure_resource_group" {
  value = azurerm_resource_group.rg.name
}

output "ai_gateway_name" {
  value = module.base.gateway_name
}

output "ai_gateway_id" {
  value = module.base.gateway_id
}

output "ai_gateway_url" {
  value = module.base.gateway_url
}

output "ai_gateway_provider" {
  value = module.base.provider_name
}

output "ai_gateway_backend_model" {
  value = module.base.model_name
}

output "ai_gateway_model" {
  value = module.base.alias_name
}

output "foundry_account_name" {
  value = module.base.foundry_name
}

output "provider_name" {
  value = azapi_resource.model_provider.name
}

output "provider_fast_model" {
  value = azapi_resource.model[local.fast_model_name].name
}

output "provider_smart_model" {
  value = azapi_resource.model[local.smart_model_name].name
}

output "provider_call_url" {
  value = "${module.base.gateway_url}/default/models/${local.route}"
}
