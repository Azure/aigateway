# Publishes an identity-counted cost limit with an optional Entra claims override.
locals {
  alias_name = "${module.base.model_name}-budget"

  # Your own object ID unless you pass another one; an empty string adds no Entra override.
  entra_object_id = var.entra_object_id == null ? data.azapi_client_config.current.object_id : var.entra_object_id

  # All validated claim conditions must match the authenticated principal.
  entra_overrides = local.entra_object_id == "" ? [] : [
    {
      claims = [
        { name = "tid", value = data.azapi_client_config.current.tenant_id },
        { name = "oid", value = local.entra_object_id },
      ]
      amount = var.entra_amount
    }
  ]
}

resource "azapi_resource" "budget_alias" {
  type      = "Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01"
  name      = local.alias_name
  parent_id = module.base.workspace_id

  body = {
    properties = {
      aliasName = local.alias_name
      backendModels = [
        { resourceId = module.base.model_id }
      ]
      policies = [
        {
          type = "costLimit"
          # A stable ID: changing the amount on a later apply keeps the spend accumulated so far.
          id     = uuidv5("url", "${module.base.gateway_id}/${local.alias_name}/costLimit")
          amount = var.budget_amount
          period = var.period
          # Overrides need per-caller counters, so the configuration always counts by caller identity.
          counterKey = ["identity"]
          overrides  = local.entra_overrides
        }
      ]
    }
  }

  schema_validation_enabled = false
}
