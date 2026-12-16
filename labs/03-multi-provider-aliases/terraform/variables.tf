variable "environment_name" {
  description = "Names the resource group rg-<environment_name> and seeds the unique resource names."
  type        = string
  default     = "aigw-lab03-tf"
}

variable "location" {
  description = "Region for every resource. Pick one where AI Gateway and the lab's Foundry models are available."
  type        = string
  default     = "eastus2"
}

variable "provider_name" {
  description = "Name of the custom provider. It's part of the resource ID, so you can't change it later."
  type        = string
  default     = "anthropic"
}

variable "provider_display_name" {
  description = "Display name of the provider in the portal."
  type        = string
  default     = "Anthropic"
}

variable "endpoint_url" {
  description = "Base URL of the provider's API, without the path that the models add."
  type        = string
  default     = "https://api.anthropic.com"
}

variable "auth_header_name" {
  description = "Header that carries the key: x-api-key for Anthropic, Authorization for the others."
  type        = string
  default     = "x-api-key"
}

variable "auth_scheme" {
  description = "Scheme that goes before the key in the header: empty for Anthropic, Bearer for the others."
  type        = string
  default     = ""

  validation {
    condition     = contains(["", "Bearer"], var.auth_scheme)
    error_message = "auth_scheme takes an empty string or Bearer."
  }
}

# Ephemeral and sensitive: Terraform passes the key to the provider's write-only sensitive_body, and never writes it
# to the state, the saved plan, or the output.
variable "provider_api_key" {
  description = "The provider's API key or access token, which the gateway sends in auth_header_name."
  type        = string
  sensitive   = true
  ephemeral   = true
}

variable "provider_path" {
  description = "Path that the gateway appends to endpoint_url: /v1/messages, /v1/chat/completions, or /chat/completions."
  type        = string
  default     = "/v1/messages"
}

variable "fast_model" {
  description = "A fast model that your key can call, with the provider's own model ID."
  type        = string
  default     = "claude-haiku-5-5"
}

variable "smart_model" {
  description = "A bigger model that your key can call, with the provider's own model ID."
  type        = string
  default     = "claude-sonnet-5-5"
}

variable "support_chat_model" {
  description = "The backend model behind support-chat: empty for fast_model, or smart_model as the model ID or the resource name."
  type        = string
  default     = ""

  validation {
    condition = contains([
      "", var.fast_model, var.smart_model,
      trim(replace(lower(var.fast_model), "/[^a-z0-9-]+/", "-"), "-"),
      trim(replace(lower(var.smart_model), "/[^a-z0-9-]+/", "-"), "-"),
    ], var.support_chat_model)
    error_message = "support_chat_model takes an empty string, fast_model, or smart_model."
  }
}

variable "support_chat_tokens_per_minute" {
  description = "Per-caller tokens per minute for support-chat."
  type        = number
  default     = 20000

  validation {
    condition     = var.support_chat_tokens_per_minute >= 1
    error_message = "The token limit must be at least 1."
  }
}

variable "batch_chat_tokens_per_minute" {
  description = "Per-caller tokens per minute for batch-chat."
  type        = number
  default     = 2000

  validation {
    condition     = var.batch_chat_tokens_per_minute >= 1
    error_message = "The token limit must be at least 1."
  }
}
