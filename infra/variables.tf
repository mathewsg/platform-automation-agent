variable "subscription_id" {
  type        = string
  description = "Azure subscription for the agent platform."
}

variable "tenant_id" {
  type        = string
  description = "Entra tenant for the Azure subscription hosting the agent."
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

variable "function_bootstrap_only" {
  type        = bool
  default     = true
  description = "Fresh deployments first create the Function App and explicitly enable SCM publishing without uploading code. Set false after bootstrap and keep false thereafter."
}

variable "deployment_revision" {
  type        = number
  default     = 1
  description = "Increment to retry publishing identical source. Revision 0 preserves the pre-revision ZIP filename for recovery of an existing failed deployment."
  validation {
    condition     = var.deployment_revision >= 0 && floor(var.deployment_revision) == var.deployment_revision
    error_message = "deployment_revision must be a nonnegative integer."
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
  description = "Existing Azure DevOps Services organization. The DevOps PAT must be scoped to this organization."
  validation {
    condition     = can(regex("^https://dev\\.azure\\.com/[A-Za-z0-9_.-]+/?$", var.azure_devops_organization_url))
    error_message = "Use https://dev.azure.com/your-organization."
  }
}

variable "azure_devops_project" {
  type        = string
  description = "Existing Azure DevOps project containing requests."
}

variable "azure_devops_token" {
  description = "Separate organization-scoped Azure DevOps PAT in a local file, with Work Items read/write and project access. Uses a write-only Key Vault argument; increment token_version on rotation."
  type = object({
    token_file    = string
    token_version = optional(number, 1)
  })
  validation {
    condition     = var.azure_devops_token.token_version >= 1 && floor(var.azure_devops_token.token_version) == var.azure_devops_token.token_version && can(regex("^[^[:space:]]+$", trimspace(file(pathexpand(var.azure_devops_token.token_file)))))
    error_message = "Supply an existing file containing one nonempty Azure DevOps PAT and a positive integer token_version."
  }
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
  default     = null
  description = "Optional full commit SHA override. If null, resolve module_branch once per new request and persist that SHA for retries."
  validation {
    condition     = var.module_commit == null ? true : can(regex("^[0-9a-fA-F]{40}$", var.module_commit))
    error_message = "Use null for branch tracking or a full 40-character commit SHA."
  }
}

variable "module_branch" {
  type        = string
  default     = "main"
  nullable    = false
  description = "Approved module-repository branch to resolve for new requests when module_commit is null. Newly merged commits are automatically trusted."
  validation {
    condition     = length(trimspace(var.module_branch)) > 0 && var.module_branch == trimspace(var.module_branch)
    error_message = "Supply a nonempty branch name without surrounding whitespace."
  }
}

variable "module_directories" {
  type        = set(string)
  description = "Approved directories or trailing /* selectors at the request's resolved commit. Wildcards discover immediate child modules, excluding example/test/hidden folders; use . for the repository root."
  validation {
    condition = length(var.module_directories) > 0 && alltrue([
      for directory in var.module_directories :
      directory == "." || (can(regex("^[A-Za-z0-9_-]+(/[A-Za-z0-9_.-]+)*(/[*])?$", directory)) && !strcontains(directory, ".."))
    ])
    error_message = "List at least one approved relative directory or trailing /* selector without traversal; recursive or embedded wildcards are not supported."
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

variable "github_token" {
  description = "One fine-grained PAT in a local file, selecting the module repository and approved targets with Contents/Pull requests read-write. File contents use a write-only Key Vault argument; increment token_version on rotation."
  type = object({
    token_file    = string
    token_version = optional(number, 1)
  })
  validation {
    condition     = var.github_token.token_version >= 1 && floor(var.github_token.token_version) == var.github_token.token_version && can(regex("^[^[:space:]]+$", trimspace(file(pathexpand(var.github_token.token_file)))))
    error_message = "Supply an existing file containing one nonempty PAT and a positive integer token_version."
  }
}

variable "log_retention_days" {
  type        = number
  default     = 30
  description = "Log Analytics retention."
}

variable "enable_run_usage_workbook" {
  type        = bool
  default     = true
  description = "Deploy an Application Insights workbook that shows per-run Foundry token usage and function outcomes."
}

variable "tags" {
  type        = map(string)
  default     = {}
  description = "Additional resource tags."
}
