# Provider versions are pinned, so every lab plans the same way. AI Gateway resources and the Connector Namespace go
# through azapi; the resource group, the identity, the Foundry resource, its project and model deployment, and role
# assignments use azurerm. azuread registers the token exchange app and the toolbox app in Microsoft Entra ID (the
# Bicep track uses the Microsoft Graph Bicep extension), and time waits for new directory objects to replicate.
terraform {
  required_version = ">= 1.9"

  required_providers {
    azapi = {
      source  = "Azure/azapi"
      version = "2.10.0"
    }
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "5.12.0"
    }
    azuread = {
      source  = "hashicorp/azuread"
      version = "3.10.0"
    }
    time = {
      source  = "hashicorp/time"
      version = "0.14.2"
    }
  }
}

# The providers sign in with your Azure CLI session; azapi and azurerm use the subscription in ARM_SUBSCRIPTION_ID,
# and azuread uses the session's tenant.
provider "azapi" {}

provider "azurerm" {
  features {
    # Like azd down --purge: purge the Foundry resource, so that you can deploy the lab again with the same name.
    cognitive_account {
      purge_soft_delete_on_destroy = true
    }
    # Delete the resource group even when it holds resources that you added outside Terraform.
    resource_group {
      prevent_deletion_if_contains_resources = false
    }
  }
}

provider "azuread" {}
