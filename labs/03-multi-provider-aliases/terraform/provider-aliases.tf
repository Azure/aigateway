# Adds a model provider to the gateway as a custom provider, registers two of its models, and publishes them behind
# three callable aliases: support-chat and batch-chat, each with its own per-caller token limit, and
# <provider>/<smart model>. The defaults add Anthropic; the lab's provider panels list the values for OpenAI, AWS
# Bedrock, Vertex AI, the Gemini API, and Hugging Face.

# Write-only arguments, such as sensitive_body, need Terraform 1.11 or later.
terraform {
  required_version = ">= 1.11"
}

locals {
  # Resource names may only contain lowercase letters, digits, and hyphens, so gpt-6.2-sol becomes gpt-6-2-sol and
  # openai/gpt-oss-20b becomes openai-gpt-oss-20b. modelName keeps the provider's real model ID.
  fast_model_name  = trim(replace(lower(var.fast_model), "/[^a-z0-9-]+/", "-"), "-")
  smart_model_name = trim(replace(lower(var.smart_model), "/[^a-z0-9-]+/", "-"), "-")
  models = {
    (local.fast_model_name)  = var.fast_model
    (local.smart_model_name) = var.smart_model
  }
  support_chat_model = contains([var.smart_model, local.smart_model_name], var.support_chat_model) ? local.smart_model_name : local.fast_model_name

  # The callable name goes in aliasName and can contain "/". The resource name can't, so it uses "-" instead.
  aliases = {
    "support-chat" = {
      alias_name        = "support-chat"
      model             = local.support_chat_model
      tokens_per_minute = var.support_chat_tokens_per_minute
    }
    "batch-chat" = {
      alias_name        = "batch-chat"
      model             = local.fast_model_name
      tokens_per_minute = var.batch_chat_tokens_per_minute
    }
    "${var.provider_name}-${local.smart_model_name}" = {
      alias_name        = "${var.provider_name}/${local.smart_model_name}"
      model             = local.smart_model_name
      tokens_per_minute = 0
    }
  }

  # Anthropic Messages models answer on the gateway's Anthropic route, and the others on its OpenAI route.
  route = endswith(var.provider_path, "/messages") ? "anthropic/v1/messages" : "openai/v1/chat/completions"
}

# A custom provider takes exactly one header. Anthropic expects the raw key in x-api-key; the others expect
# "Bearer <key>" in Authorization. The header goes in sensitive_body, which is write-only: Terraform sends it on every
# create and update, because reads hide its value, and never stores it in the state.
resource "azapi_resource" "model_provider" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/modelProviders@2026-11-01"
  name      = var.provider_name
  parent_id = module.base.workspace_id

  body = {
    properties = {
      modelProviderType = "Custom"
      displayName       = var.provider_display_name
      description       = "${var.provider_display_name} models, with the key in the ${var.auth_header_name} header."
      custom = {
        endpoint = {
          url = var.endpoint_url
        }
      }
    }
  }

  sensitive_body = {
    properties = {
      authentication = {
        headers = [
          {
            name  = var.auth_header_name
            value = var.auth_scheme == "" ? var.provider_api_key : "${var.auth_scheme} ${var.provider_api_key}"
          }
        ]
      }
    }
  }

  schema_validation_enabled = false
}

# Custom providers list the provider path in supportedEndpoints and leave out apiFormat. The gateway infers the API
# format from the path: Anthropic Messages for /messages, OpenAI Chat Completions for /chat/completions.
resource "azapi_resource" "model" {
  for_each = local.models

  type      = "Microsoft.ApiManagement/aigateways/workspaces/modelProviders/models@2026-11-01"
  name      = each.key
  parent_id = azapi_resource.model_provider.id

  body = {
    properties = {
      displayName        = each.value
      supportedEndpoints = [var.provider_path]
      deployment = {
        modelName = each.value
      }
    }
  }

  schema_validation_enabled = false
}

resource "azapi_resource" "alias" {
  for_each = local.aliases

  type      = "Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01"
  name      = each.key
  parent_id = module.base.workspace_id

  body = {
    properties = {
      aliasName = each.value.alias_name
      backendModels = [
        { resourceId = azapi_resource.model[each.value.model].id }
      ]
      policies = [
        for count in(each.value.tokens_per_minute > 0 ? [each.value.tokens_per_minute] : []) : {
          type       = "tokenLimit"
          count      = count
          period     = "minute"
          counterKey = ["identity"]
        }
      ]
    }
  }

  schema_validation_enabled = false
}
