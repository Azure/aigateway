# Lab 26 with Terraform: creates the resource group rg-<environment_name>, the quick start's gateway, Foundry account,
# gpt-5-mini model, default alias, and managed identity, then deploys text-embedding-3-small in the same Foundry
# account and publishes it through the gateway with its own alias and token limit (embeddings.tf).
# No runtime key is created.
data "azapi_client_config" "current" {}

locals {
  suffix = substr(sha1("${data.azapi_client_config.current.subscription_id}/${var.environment_name}/${var.location}"), 0, 6)
  tags   = { "environment-name" = var.environment_name }
}

resource "azurerm_resource_group" "rg" {
  name     = "rg-${var.environment_name}"
  location = var.location
  tags     = local.tags
}

# The quick start's module: a gateway, gpt-5-mini behind the default alias, and no runtime key.
module "base" {
  source         = "../../quickstart/terraform/resources"
  create_api_key = false

  subscription_id     = data.azapi_client_config.current.subscription_id
  resource_group_name = azurerm_resource_group.rg.name
  resource_group_id   = azurerm_resource_group.rg.id
  location            = var.location
  tags                = local.tags
  gateway_name        = "aigw-${local.suffix}"
  foundry_name        = "aigw${local.suffix}"
}
