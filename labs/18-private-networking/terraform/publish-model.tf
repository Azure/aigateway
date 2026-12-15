# Lab 02's publishing steps for the lab's Foundry deployment: the Foundry User role for the gateway's managed
# identity, the foundry-private model provider, the gpt-5-mini backend model with a token limit, the private-chat
# alias that apps send in the "model" field, and alias-scoped Entra access for the caller. No runtime key is created.
locals {
  foundry_user_role_id = "53ca6127-db72-4b80-b1b0-d745d6d5456d"
  workspace_id         = "${module.gateway.gateway_id}/workspaces/default"
}

# The gateway calls Foundry with its own identity, so it needs the Foundry User role on the account.
resource "azurerm_role_assignment" "foundry_user" {
  name                             = uuidv5("url", "${azurerm_cognitive_account.foundry.id}/${module.gateway.gateway_id}/${local.foundry_user_role_id}")
  scope                            = azurerm_cognitive_account.foundry.id
  role_definition_id               = "/subscriptions/${data.azapi_client_config.current.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/${local.foundry_user_role_id}"
  principal_id                     = module.gateway.principal_id
  principal_type                   = "ServicePrincipal"
  skip_service_principal_aad_check = true
}

resource "azapi_resource" "provider" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/modelProviders@2026-11-01"
  name      = "foundry-private"
  parent_id = local.workspace_id

  body = {
    properties = {
      modelProviderType = "Foundry"
      displayName       = "Foundry models"
      description       = "Managed-identity Foundry provider created by the first-model-call lab."
      foundry = {
        endpoint = {
          url = "${trimsuffix(azurerm_cognitive_account.foundry.endpoint, "/")}/"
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
  depends_on                = [azurerm_role_assignment.foundry_user]
}

resource "azapi_resource" "model" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/modelProviders/models@2026-11-01"
  name      = azurerm_cognitive_deployment.model.name
  parent_id = azapi_resource.provider.id

  body = {
    properties = {
      displayName = azurerm_cognitive_deployment.model.name
      description = "Foundry deployment ${azurerm_cognitive_deployment.model.name} published through AI Gateway."
      supportedEndpoints = [
        "/openai/v1/chat/completions",
        "/openai/v1/responses",
      ]
      deployment = {
        resourceId   = azurerm_cognitive_deployment.model.id
        modelName    = azurerm_cognitive_deployment.model.name
        modelVersion = "2025-08-07"
      }
      policies = [
        {
          type       = "tokenLimit"
          period     = "minute"
          count      = 10000
          counterKey = ["identity"]
        }
      ]
    }
  }

  schema_validation_enabled = false
}

resource "azapi_resource" "alias" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01"
  name      = "private-chat"
  parent_id = local.workspace_id

  body = {
    properties = {
      backendModels = [
        { resourceId = azapi_resource.model.id }
      ]
    }
  }

  schema_validation_enabled = false
}

resource "azurerm_role_assignment" "runtime_caller" {
  name                             = uuidv5("url", "${azapi_resource.alias.id}/${coalesce(var.principal_id, data.azapi_client_config.current.object_id)}/a6b68e3d-a1f0-4c60-8678-237c050cf4ea")
  scope                            = azapi_resource.alias.id
  role_definition_id               = "/subscriptions/${data.azapi_client_config.current.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/a6b68e3d-a1f0-4c60-8678-237c050cf4ea"
  principal_id                     = coalesce(var.principal_id, data.azapi_client_config.current.object_id)
  principal_type                   = var.principal_type
  skip_service_principal_aad_check = var.principal_type == "ServicePrincipal"
}
