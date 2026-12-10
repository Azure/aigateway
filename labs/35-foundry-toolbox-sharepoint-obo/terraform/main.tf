# Lab 35 with Terraform: creates the resource group rg-<environment_name>, a user-assigned managed identity, a gateway
# with no models that lists both of its identities, and a Foundry resource with a project and a model deployment for
# the agent. Then it registers the token exchange app and the toolbox app (entra.tf), creates a Connector Namespace with
# a per-user SharePoint MCP server (connector-namespace.tf), and registers that server as the gateway's sharepoint-docs
# MCP server with an on-behalf-of endpoint (tool-server.tf). After terraform apply, infra/create_agent.py creates the
# Foundry toolbox and the agent, like the azd hook of the Bicep track.
data "azapi_client_config" "current" {}

locals {
  suffix               = substr(sha1("${data.azapi_client_config.current.subscription_id}/${var.environment_name}/${var.location}"), 0, 6)
  tags                 = { "environment-name" = var.environment_name }
  base_name            = "aigw-lab35-${local.suffix}"
  tenant_id            = data.azapi_client_config.current.tenant_id
  principal_id         = var.principal_id != "" ? var.principal_id : data.azapi_client_config.current.object_id
  foundry_name         = "aigw${local.suffix}"
  project_name         = "sharepoint-agent"
  model_name           = "gpt-5-mini"
  model_version        = "2025-08-07"
  foundry_user_role_id = "53ca6127-db72-4b80-b1b0-d745d6d5456d"
  workspace_id         = "${azapi_resource.gateway.id}/workspaces/default"
  gateway_url          = "https://${azapi_resource.gateway.output.properties.frontend.defaultHostname}"
}

resource "azurerm_resource_group" "rg" {
  name     = "rg-${var.environment_name}"
  location = var.location
  tags     = local.tags
}

# The gateway signs in as the token exchange app with this identity.
resource "azurerm_user_assigned_identity" "gateway" {
  name                = "id-aigw-${local.suffix}-gateway"
  resource_group_name = azurerm_resource_group.rg.name
  location            = var.location
  tags                = local.tags
}

# The gateway, with its system-assigned identity and the gateway identity. The agent's model is in Foundry, so the
# gateway needs no model. It omits sku, so it gets the default SKU.
resource "azapi_resource" "gateway" {
  type      = "Microsoft.ApiManagement/aigateways@2026-11-01"
  name      = "aigw-${local.suffix}"
  parent_id = azurerm_resource_group.rg.id
  location  = var.location
  tags      = local.tags

  identity {
    type         = "SystemAssigned, UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.gateway.id]
  }

  body = {
    properties = {}
  }

  schema_validation_enabled = false
  response_export_values    = ["properties.frontend.defaultHostname"]

  # Activation can take longer than azapi's default 30 minutes in some regions.
  timeouts {
    create = "60m"
  }
}

# The Foundry resource of the agent. project_management_enabled turns on projects, and local auth is off.
resource "azurerm_cognitive_account" "foundry" {
  name                          = local.foundry_name
  resource_group_name           = azurerm_resource_group.rg.name
  location                      = var.location
  tags                          = local.tags
  kind                          = "AIServices"
  sku_name                      = "S0"
  custom_subdomain_name         = local.foundry_name
  local_auth_enabled            = false
  project_management_enabled    = true
  public_network_access_enabled = true

  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_cognitive_account_project" "project" {
  name                 = local.project_name
  cognitive_account_id = azurerm_cognitive_account.foundry.id
  location             = var.location
  tags                 = local.tags
  display_name         = local.project_name
  description          = "Lab 35: a Foundry agent that reads SharePoint as the signed-in user through Azure AI Gateway."

  identity {
    type = "SystemAssigned"
  }
}

# The Copilot harness runs on a model that the project deploys itself. After the project: the Foundry resource
# accepts one change at a time.
resource "azurerm_cognitive_deployment" "model" {
  name                 = local.model_name
  cognitive_account_id = azurerm_cognitive_account.foundry.id

  sku {
    name     = "GlobalStandard"
    capacity = 50
  }

  model {
    format  = "OpenAI"
    name    = local.model_name
    version = local.model_version
  }

  depends_on = [azurerm_cognitive_account_project.project]
}

# Foundry User for you, so that you can build and call the agent.
resource "azurerm_role_assignment" "foundry_user" {
  name               = uuidv5("url", "${azurerm_cognitive_account.foundry.id}/${local.principal_id}/${local.foundry_user_role_id}")
  scope              = azurerm_cognitive_account.foundry.id
  role_definition_id = "/subscriptions/${data.azapi_client_config.current.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/${local.foundry_user_role_id}"
  principal_id       = local.principal_id
  principal_type     = "User"
}
