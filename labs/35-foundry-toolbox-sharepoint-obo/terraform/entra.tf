# Registers the two apps of the on-behalf-of chain in Microsoft Entra ID.
#
# The token exchange app, as in lab 34: the gateway signs in as this app to exchange the user's token for a token to
# Azure API Connections, the API of Connector Namespaces. It exposes FederationApp.Access, pre-authorized for Azure AI
# Gateway, at api://<client ID>; holds tenant-wide consent for the delegated Runtime.All permission of Azure API
# Connections; and trusts the gateway identity through a federated credential, so it needs no secret.
#
# The toolbox app: the Foundry toolbox's OAuth 2.0 connection signs each user in with this app and gets a token for
# Azure AI Gateway (scope Data.All) issued to that user. It holds tenant-wide consent for Data.All, openid, and
# offline_access, so users get no Microsoft Entra consent prompt. infra/create_agent.py adds its client secret and the
# connection's redirect URI after terraform apply, so Terraform ignores both.
#
# terraform destroy deletes the applications, which then stay in the tenant's deleted items for 30 days: the lab's
# Clean up purges them.
data "azuread_client_config" "current" {}

locals {
  ai_gateway_app_id      = "18550318-e177-4205-a743-6816d6fcdc3f"
  api_connections_app_id = "fe053c5f-3692-4f14-aef2-ee34fc081cae"
  graph_app_id           = "00000003-0000-0000-c000-000000000000"
  owners                 = [data.azuread_client_config.current.object_id]
  exchange_scope_id      = uuidv5("url", "${local.tenant_id}/${local.base_name}-token-exchange/FederationApp.Access")
}

# The service principals of Azure AI Gateway, Azure API Connections (the audience https://apihub.azure.com of the
# tokens that Connector Namespaces accept), and Microsoft Graph. The lab's Terraform track creates the first two with
# the Azure CLI when they're missing: Terraform only reads them, so terraform destroy never deletes them.
data "azuread_service_principal" "ai_gateway" {
  client_id = local.ai_gateway_app_id
}

data "azuread_service_principal" "api_connections" {
  client_id = local.api_connections_app_id
}

data "azuread_service_principal" "graph" {
  client_id = local.graph_app_id
}

resource "azuread_application" "token_exchange" {
  display_name     = "${local.base_name}-token-exchange"
  sign_in_audience = "AzureADMyOrg"
  owners           = local.owners

  api {
    requested_access_token_version = 2

    oauth2_permission_scope {
      id                         = local.exchange_scope_id
      value                      = "FederationApp.Access"
      type                       = "User"
      enabled                    = true
      admin_consent_display_name = "Exchange user tokens through Azure AI Gateway"
      admin_consent_description  = "Allows Azure AI Gateway to exchange the signed-in user's token through this app."
      user_consent_display_name  = "Let Azure AI Gateway act on your behalf"
      user_consent_description   = "Allows Azure AI Gateway to call connector tools on your behalf."
    }
  }

  # Azure API Connections › Runtime.All (delegated): call connectors as the signed-in user.
  required_resource_access {
    resource_app_id = local.api_connections_app_id

    resource_access {
      id   = data.azuread_service_principal.api_connections.oauth2_permission_scope_ids["Runtime.All"]
      type = "Scope"
    }
  }

  # azuread_application_identifier_uri manages the URI, which needs the client ID.
  lifecycle {
    ignore_changes = [identifier_uris]
  }
}

# The gateway addresses the token exchange app as api://<client ID>. With another URI, tool calls fail with 502.
resource "azuread_application_identifier_uri" "token_exchange" {
  application_id = azuread_application.token_exchange.id
  identifier_uri = "api://${azuread_application.token_exchange.client_id}"
}

resource "azuread_service_principal" "token_exchange" {
  client_id = azuread_application.token_exchange.client_id
  owners    = local.owners
}

# The gateway identity signs in as the token exchange app. The subject is the identity's principal ID.
resource "azuread_application_federated_identity_credential" "gateway" {
  application_id = azuread_application.token_exchange.id
  display_name   = "ai-gateway"
  description    = "Azure AI Gateway user-assigned managed identity"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://login.microsoftonline.com/${local.tenant_id}/v2.0"
  subject        = azurerm_user_assigned_identity.gateway.principal_id
}

# Azure AI Gateway can request FederationApp.Access without a consent prompt.
resource "azuread_application_pre_authorized" "ai_gateway" {
  application_id       = azuread_application.token_exchange.id
  authorized_client_id = data.azuread_service_principal.ai_gateway.client_id
  permission_ids       = [local.exchange_scope_id]
}

# The app that the Foundry toolbox signs users in with to call the gateway.
resource "azuread_application" "toolbox" {
  display_name     = "${local.base_name}-foundry-toolbox"
  sign_in_audience = "AzureADMyOrg"
  owners           = local.owners

  # Azure AI Gateway › Data.All (delegated): call the gateway as the signed-in user.
  required_resource_access {
    resource_app_id = local.ai_gateway_app_id

    resource_access {
      id   = data.azuread_service_principal.ai_gateway.oauth2_permission_scope_ids["Data.All"]
      type = "Scope"
    }
  }

  # Microsoft Graph › openid and offline_access: sign the user in and refresh the token.
  required_resource_access {
    resource_app_id = local.graph_app_id

    resource_access {
      id   = data.azuread_service_principal.graph.oauth2_permission_scope_ids["openid"]
      type = "Scope"
    }

    resource_access {
      id   = data.azuread_service_principal.graph.oauth2_permission_scope_ids["offline_access"]
      type = "Scope"
    }
  }

  # create_agent.py adds the client secret of the toolbox's connection and its redirect URI.
  lifecycle {
    ignore_changes = [password, web]
  }
}

resource "azuread_service_principal" "toolbox" {
  client_id = azuread_application.toolbox.client_id
  owners    = local.owners
}

# Directory writes replicate eventually: give the new service principals time before the grants reference them.
resource "time_sleep" "entra_replication" {
  create_duration = "30s"

  depends_on = [azuread_service_principal.token_exchange, azuread_service_principal.toolbox]
}

# Tenant-wide admin consent: the token exchange app may call Azure API Connections as any user of the tenant.
resource "azuread_service_principal_delegated_permission_grant" "token_exchange" {
  service_principal_object_id          = azuread_service_principal.token_exchange.object_id
  resource_service_principal_object_id = data.azuread_service_principal.api_connections.object_id
  claim_values                         = ["Runtime.All"]

  depends_on = [time_sleep.entra_replication]
}

# Tenant-wide admin consent: the toolbox app may call Azure AI Gateway as any user of the tenant.
resource "azuread_service_principal_delegated_permission_grant" "toolbox_gateway" {
  service_principal_object_id          = azuread_service_principal.toolbox.object_id
  resource_service_principal_object_id = data.azuread_service_principal.ai_gateway.object_id
  claim_values                         = ["Data.All"]

  depends_on = [time_sleep.entra_replication]
}

resource "azuread_service_principal_delegated_permission_grant" "toolbox_sign_in" {
  service_principal_object_id          = azuread_service_principal.toolbox.object_id
  resource_service_principal_object_id = data.azuread_service_principal.graph.object_id
  claim_values                         = ["openid", "offline_access"]

  depends_on = [time_sleep.entra_replication]
}
