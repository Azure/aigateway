# Lab 34 with Terraform: creates the resource group rg-<environment_name>, a user-assigned managed identity, and the
# quick start's gateway and Foundry model (without an API key) with a gateway that lists both of its identities. Then
# it registers the token exchange app (entra.tf), creates a Connector Namespace with a per-user Office 365 Outlook MCP
# server (connector-namespace.tf), and registers that server as the gateway's outlook-mail MCP server with an
# on-behalf-of endpoint, with the runtime roles for you (tool-server.tf).
#
# The quick start's module declares the gateway with only its system-assigned identity, and the gateway keeps only
# the identities that its identity block lists. So, like lab 12, this lab declares the module's resources itself.
data "azapi_client_config" "current" {}

locals {
  suffix               = substr(sha1("${data.azapi_client_config.current.subscription_id}/${var.environment_name}/${var.location}"), 0, 6)
  tags                 = { "environment-name" = var.environment_name }
  base_name            = "aigw-lab34-${local.suffix}"
  tenant_id            = data.azapi_client_config.current.tenant_id
  principal_id         = var.principal_id != "" ? var.principal_id : data.azapi_client_config.current.object_id
  foundry_name         = "aigw${local.suffix}"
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

# The gateway, with its system-assigned identity and the gateway identity. It omits sku, so it gets the default SKU.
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

# A Foundry account with one model deployment. Local auth is off: only Entra identities can call it.
resource "azurerm_cognitive_account" "foundry" {
  name                  = local.foundry_name
  resource_group_name   = azurerm_resource_group.rg.name
  location              = var.location
  tags                  = local.tags
  kind                  = "AIServices"
  sku_name              = "S0"
  custom_subdomain_name = local.foundry_name
  local_auth_enabled    = false
}

resource "azurerm_cognitive_deployment" "model" {
  name                 = local.model_name
  cognitive_account_id = azurerm_cognitive_account.foundry.id

  sku {
    name     = "GlobalStandard"
    capacity = 10
  }

  model {
    format  = "OpenAI"
    name    = local.model_name
    version = local.model_version
  }
}

# The model provider calls Foundry with the gateway's system-assigned identity, which needs Foundry User.
resource "azurerm_role_assignment" "gateway_foundry_user" {
  name                             = uuidv5("url", "${azurerm_cognitive_account.foundry.id}/${azapi_resource.gateway.id}/${local.foundry_user_role_id}")
  scope                            = azurerm_cognitive_account.foundry.id
  role_definition_id               = "/subscriptions/${data.azapi_client_config.current.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/${local.foundry_user_role_id}"
  principal_id                     = azapi_resource.gateway.identity[0].principal_id
  principal_type                   = "ServicePrincipal"
  skip_service_principal_aad_check = true
}

resource "azapi_resource" "provider" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/modelProviders@2026-11-01"
  name      = "foundry-models"
  parent_id = local.workspace_id

  body = {
    properties = {
      modelProviderType = "Foundry"
      displayName       = "Foundry models"
      foundry = {
        endpoint = {
          url = "https://${local.foundry_name}.cognitiveservices.azure.com/"
        }
        resourceIds = [azurerm_cognitive_account.foundry.id]
      }
      authentication = {
        managedIdentity = {
          resource = "https://cognitiveservices.azure.com/"
        }
      }
    }
  }

  schema_validation_enabled = false
  depends_on                = [azurerm_role_assignment.gateway_foundry_user]
}

# The deployment as a backend model of the provider, and an alias that apps send in the "model" field.
resource "azapi_resource" "model" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/modelProviders/models@2026-11-01"
  name      = local.model_name
  parent_id = azapi_resource.provider.id

  body = {
    properties = {
      displayName = local.model_name
      supportedEndpoints = [
        "/openai/v1/chat/completions",
        "/openai/v1/responses",
      ]
      deployment = {
        resourceId   = azurerm_cognitive_deployment.model.id
        modelName    = local.model_name
        modelVersion = local.model_version
      }
    }
  }

  schema_validation_enabled = false
}

resource "azapi_resource" "alias" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01"
  name      = local.model_name
  parent_id = local.workspace_id

  body = {
    properties = {
      aliasName = local.model_name
      backendModels = [
        {
          resourceId = azapi_resource.model.id
        },
      ]
    }
  }

  schema_validation_enabled = false
}
