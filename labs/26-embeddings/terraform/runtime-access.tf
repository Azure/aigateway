variable "principal_id" {
  description = "Object ID of the runtime caller. Defaults to the current Terraform identity."
  type        = string
  default     = null
}

variable "principal_type" {
  description = "Runtime caller type. Set ServicePrincipal for an application or managed identity."
  type        = string
  default     = "User"
  validation {
    condition     = contains(["User", "Group", "ServicePrincipal"], var.principal_type)
    error_message = "Use User, Group, or ServicePrincipal."
  }
}

locals {
  runtime_principal_id = coalesce(var.principal_id, data.azapi_client_config.current.object_id)
  models_user_role_id  = "a6b68e3d-a1f0-4c60-8678-237c050cf4ea"
}

resource "azurerm_role_assignment" "runtime_caller" {
  for_each = {
    base = "${module.base.gateway_id}/workspaces/default/aliases/${module.base.alias_name}"
    lab  = azapi_resource.embeddings_alias.id
  }
  name                             = uuidv5("url", "${each.value}/${local.runtime_principal_id}/${local.models_user_role_id}")
  scope                            = each.value
  role_definition_id               = "/subscriptions/${data.azapi_client_config.current.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/${local.models_user_role_id}"
  principal_id                     = local.runtime_principal_id
  principal_type                   = var.principal_type
  skip_service_principal_aad_check = var.principal_type == "ServicePrincipal"
}
