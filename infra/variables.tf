variable "subscription_id" {
  type        = string
  description = "Azure subscription for the agent platform."
}

variable "tenant_id" {
  type        = string
  description = "Entra tenant shared by the Azure subscription and Azure DevOps organization."
}

variable "location" {
  type        = string
  description = "Azure region supporting Linux Elastic Premium Functions and the selected model."
}

variable "name_prefix" {
  type        = string
  default     = "tfagent"
  description = "Short lowercase resource prefix."
  validation {
    condition     = can(regex("^[a-z][a-z0-9]{2,7}$", var.name_prefix))
    error_message = "Use 3-8 lowercase letters/digits, starting with a letter."
  }
}

variable "environment" {
  type        = string
  default     = "dev"
  description = "Short environment name."
  validation {
    condition     = can(regex("^[a-z][a-z0-9]{1,4}$", var.environment))
    error_message = "Use 2-5 lowercase letters/digits, starting with a letter."
  }
}

variable "function_plan_sku" {
  type        = string
  default     = "EP1"
  description = "Linux Elastic Premium tier. Premium has an ongoing baseline cost."
  validation {
    condition     = contains(["EP1", "EP2", "EP3"], var.function_plan_sku)
    error_message = "Choose EP1, EP2, or EP3."
  }
}

variable "maximum_function_instances" {
  type        = number
  default     = 3
  description = "Maximum Elastic Premium workers."
  validation {
    condition     = var.maximum_function_instances >= 1 && var.maximum_function_instances <= 20 && floor(var.maximum_function_instances) == var.maximum_function_instances
    error_message = "Choose an integer from 1 to 20."
  }
}

variable "model" {
  description = "Model/version/placement and quota approved for the selected Azure region. Capacity units are model-specific."
  type = object({
    name            = string
    version         = string
    sku_name        = string
    capacity        = number
    deployment_name = optional(string, "terraform-planner")
  })
  validation {
    condition     = contains(["Standard", "GlobalStandard", "DataZoneStandard"], var.model.sku_name) && var.model.capacity >= 1 && floor(var.model.capacity) == var.model.capacity
    error_message = "Select a supported standard placement and positive capacity; confirm model availability/quota separately."
  }
}

variable "azure_devops_organization_url" {
  type        = string
  description = "Existing Azure DevOps Services organization connected to tenant_id."
  validation {
    condition     = can(regex("^https://dev\\.azure\\.com/[A-Za-z0-9_.-]+/?$", var.azure_devops_organization_url))
    error_message = "Use https://dev.azure.com/your-organization."
  }
}

variable "azure_devops_project" {
  type        = string
  description = "Existing Azure DevOps project containing requests."
}

variable "work_item_type" {
  type        = string
  default     = "Task"
  description = "Work-item type queried by the poller."
}

variable "ready_tag" {
  type        = string
  default     = "Terraform-Ready"
  description = "Explicit opt-in tag. Removed after publication, rejection, or final failure."
}

variable "request_field" {
  type        = string
  default     = "System.Description"
  description = "Text/HTML field containing the documented JSON request."
}

variable "poll_schedule" {
  type        = string
  default     = "0 */2 * * * *"
  description = "Six-field Azure Functions NCRONTAB schedule, in UTC."
}

variable "module_commit" {
  type        = string
  description = "Approved full commit SHA in mathewsg/plat-terraform-modules."
  validation {
    condition     = can(regex("^[0-9a-fA-F]{40}$", var.module_commit))
    error_message = "Use a full 40-character commit SHA, not a branch or tag."
  }
}

variable "module_directories" {
  type        = set(string)
  description = "Verified reusable-module directories at module_commit; use . for the repository root. Do not list examples/tests."
  validation {
    condition = length(var.module_directories) > 0 && alltrue([
      for directory in var.module_directories :
      directory == "." || (can(regex("^[A-Za-z0-9_-]+(/[A-Za-z0-9_.-]+)*$", directory)) && !strcontains(directory, ".."))
    ])
    error_message = "List at least one approved relative module directory without traversal."
  }
}

variable "allowed_target_repositories" {
  type        = set(string)
  description = "Exact GitHub owner/repository allowlist for generated workload PRs."
  validation {
    condition = length(var.allowed_target_repositories) > 0 && alltrue([
      for repository in var.allowed_target_repositories :
      can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repository)) && lower(repository) != "mathewsg/plat-terraform-modules"
    ])
    error_message = "Use owner/repository entries and never include the approved module repository."
  }
}

variable "deployment_profiles" {
  description = "Administrator-controlled workload defaults. These subscriptions are never deployment targets for the agent runtime."
  type = map(object({
    subscription_id = string
    location        = string
    tags            = optional(map(string), {})
    azurerm_version = optional(string, "~> 4.0")
  }))
  validation {
    condition     = length(var.deployment_profiles) > 0
    error_message = "Configure at least one deployment profile."
  }
}

variable "github_catalog_app" {
  description = "Read-only module-reader GitHub App. The PEM is read locally into a write-only Key Vault argument, not persisted as a Terraform secret value."
  type = object({
    app_id           = number
    installation_id  = number
    private_key_file = string
    key_version      = optional(number, 1)
  })
  validation {
    condition     = var.github_catalog_app.app_id > 0 && floor(var.github_catalog_app.app_id) == var.github_catalog_app.app_id && var.github_catalog_app.installation_id > 0 && floor(var.github_catalog_app.installation_id) == var.github_catalog_app.installation_id && fileexists(pathexpand(var.github_catalog_app.private_key_file))
    error_message = "Supply positive App/installation IDs and an existing private-key PEM file."
  }
}

variable "github_publisher_app" {
  description = "Separate GitHub App with Contents/PR write access only to approved workload repositories. Increment key_version when rotating its PEM."
  type = object({
    app_id           = number
    installation_id  = number
    private_key_file = string
    key_version      = optional(number, 1)
  })
  validation {
    condition     = var.github_publisher_app.app_id > 0 && floor(var.github_publisher_app.app_id) == var.github_publisher_app.app_id && var.github_publisher_app.installation_id > 0 && floor(var.github_publisher_app.installation_id) == var.github_publisher_app.installation_id && fileexists(pathexpand(var.github_publisher_app.private_key_file))
    error_message = "Supply positive App/installation IDs and an existing private-key PEM file."
  }
}

variable "log_retention_days" {
  type        = number
  default     = 30
  description = "Log Analytics retention."
}

variable "tags" {
  type        = map(string)
  default     = {}
  description = "Additional resource tags."
}
