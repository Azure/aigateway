variable "environment_name" {
  description = "Names the resource group rg-<environment_name> and seeds the unique resource names."
  type        = string
  default     = "aigw-lab34-tf"
}

variable "location" {
  description = "Region for every resource. Pick one where AI Gateway, Connector Namespaces, and the lab's Foundry model are available."
  type        = string
  default     = "eastus2"
}

variable "principal_id" {
  description = "Object ID of the user who runs the agent: the Outlook server's user access policy and the gateway's runtime roles. Empty uses the signed-in user."
  type        = string
  default     = ""

  validation {
    condition     = var.principal_id == "" || can(regex("^[0-9a-fA-F-]{36}$", var.principal_id))
    error_message = "The principal ID must be empty or a user's object ID (a GUID)."
  }
}
