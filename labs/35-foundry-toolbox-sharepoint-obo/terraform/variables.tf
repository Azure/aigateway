variable "environment_name" {
  description = "Names the resource group rg-<environment_name> and seeds the unique resource names."
  type        = string
  default     = "aigw-lab35-tf"
}

variable "location" {
  description = "Region for every resource. Pick one where AI Gateway, Connector Namespaces, the Copilot harness, and the lab's model are available."
  type        = string
  default     = "swedencentral"
}

variable "site_url" {
  description = "Address of the SharePoint site that the agent reads and writes, like https://contoso.sharepoint.com/sites/Policies."
  type        = string

  validation {
    condition     = can(regex("^https://[^/]+\\.sharepoint\\.com(/.*)?$", var.site_url))
    error_message = "The site address must look like https://<tenant>.sharepoint.com or https://<tenant>.sharepoint.com/sites/<site>."
  }
}

variable "principal_id" {
  description = "Object ID of the user who runs the agent: the SharePoint server's user access policy, AI Gateway Tools User, and Foundry User. Empty uses the signed-in user."
  type        = string
  default     = ""

  validation {
    condition     = var.principal_id == "" || can(regex("^[0-9a-fA-F-]{36}$", var.principal_id))
    error_message = "The principal ID must be empty or a user's object ID (a GUID)."
  }
}
