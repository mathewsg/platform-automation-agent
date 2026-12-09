provider "azurerm" {
  subscription_id = var.subscription_id
  tenant_id       = var.tenant_id
  # Data storage deliberately disallows shared-key authentication.
  storage_use_azuread = true

  features {
    # Account infrastructure uses ARM; runtime connectivity is configured separately.
    storage {
      data_plane_available = false
    }
    key_vault {
      purge_soft_delete_on_destroy          = false
      purge_soft_deleted_secrets_on_destroy = false
    }
    cognitive_account {
      purge_soft_delete_on_destroy = false
    }
  }
}

provider "azapi" {
  subscription_id = var.subscription_id
  tenant_id       = var.tenant_id
}

data "azurerm_client_config" "deployer" {}

resource "random_string" "suffix" {
  length  = 6
  lower   = true
  upper   = false
  numeric = true
  special = false
}

locals {
  name = "${var.name_prefix}-${var.environment}-${random_string.suffix.result}"
  tags = merge(var.tags, {
    environment = var.environment
    application = "platform-automation-agent"
    managed_by  = "terraform"
  })
  work_queue_name   = "terraform-requests"
  state_table_name  = "AgentRuns"
  catalog_container = "agent-catalog"
}

resource "azurerm_resource_group" "agent" {
  name     = "rg-${local.name}"
  location = var.location
  tags     = local.tags
}

resource "azurerm_user_assigned_identity" "agent" {
  name                = "id-${local.name}"
  resource_group_name = azurerm_resource_group.agent.name
  location            = var.location
  tags                = local.tags
}

resource "azurerm_storage_account" "host" {
  name                            = "host${replace(local.name, "-", "")}"
  resource_group_name             = azurerm_resource_group.agent.name
  location                        = var.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  min_tls_version                 = "TLS1_2"
  shared_access_key_enabled       = true
  allow_nested_items_to_be_public = false
  public_network_access_enabled   = true
  tags                            = local.tags
}

resource "azurerm_storage_account" "agent" {
  name                            = "data${replace(local.name, "-", "")}"
  resource_group_name             = azurerm_resource_group.agent.name
  location                        = var.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  min_tls_version                 = "TLS1_2"
  shared_access_key_enabled       = false
  default_to_oauth_authentication = true
  allow_nested_items_to_be_public = false
  public_network_access_enabled   = true
  tags                            = local.tags
}

resource "azapi_resource" "catalog" {
  type      = "Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01"
  name      = local.catalog_container
  parent_id = "${azurerm_storage_account.agent.id}/blobServices/default"
  body = {
    properties = {
      publicAccess = "None"
    }
  }
}

resource "azapi_resource" "queue" {
  for_each  = toset([local.work_queue_name, "${local.work_queue_name}-poison"])
  type      = "Microsoft.Storage/storageAccounts/queueServices/queues@2023-05-01"
  name      = each.value
  parent_id = "${azurerm_storage_account.agent.id}/queueServices/default"
  body      = { properties = {} }
}

resource "azapi_resource" "state" {
  type      = "Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01"
  name      = local.state_table_name
  parent_id = "${azurerm_storage_account.agent.id}/tableServices/default"
  body      = { properties = {} }
}

resource "azurerm_role_assignment" "agent_storage" {
  for_each = toset([
    "Storage Blob Data Contributor",
    "Storage Queue Data Contributor",
    "Storage Table Data Contributor"
  ])
  scope                = azurerm_storage_account.agent.id
  role_definition_name = each.value
  principal_id         = azurerm_user_assigned_identity.agent.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_key_vault" "agent" {
  name                          = "kv-${local.name}"
  resource_group_name           = azurerm_resource_group.agent.name
  location                      = var.location
  tenant_id                     = var.tenant_id
  sku_name                      = "standard"
  rbac_authorization_enabled    = true
  public_network_access_enabled = true
  purge_protection_enabled      = true
  soft_delete_retention_days    = 90
  tags                          = local.tags
}

resource "azurerm_role_assignment" "deployer_secrets" {
  scope                = azurerm_key_vault.agent.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_client_config.deployer.object_id
}

resource "azurerm_role_assignment" "agent_secrets" {
  scope                = azurerm_key_vault.agent.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.agent.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_key_vault_secret" "github_token" {
  name             = "github-token"
  key_vault_id     = azurerm_key_vault.agent.id
  value_wo         = trimspace(file(pathexpand(var.github_token.token_file)))
  value_wo_version = var.github_token.token_version
  content_type     = "text/plain"
  tags             = local.tags
  depends_on       = [azurerm_role_assignment.deployer_secrets]
}

resource "azurerm_key_vault_secret" "azure_devops_token" {
  name             = "azure-devops-token"
  key_vault_id     = azurerm_key_vault.agent.id
  value_wo         = trimspace(file(pathexpand(var.azure_devops_token.token_file)))
  value_wo_version = var.azure_devops_token.token_version
  content_type     = "text/plain"
  tags             = local.tags
  depends_on       = [azurerm_role_assignment.deployer_secrets]
}

resource "azurerm_cognitive_account" "foundry" {
  name                          = "ai-${local.name}"
  resource_group_name           = azurerm_resource_group.agent.name
  location                      = var.location
  kind                          = "AIServices"
  sku_name                      = "S0"
  custom_subdomain_name         = "ai-${local.name}"
  project_management_enabled    = true
  local_auth_enabled            = false
  public_network_access_enabled = true
  identity {
    type = "SystemAssigned"
  }
  tags = local.tags
}

resource "azurerm_cognitive_account_project" "agent" {
  name                 = "terraform-agent"
  cognitive_account_id = azurerm_cognitive_account.foundry.id
  location             = var.location
  display_name         = "Platform Terraform Agent"
  description          = "Module-only Terraform composition; standard Azure Functions runtime."
  identity {
    type = "SystemAssigned"
  }
  tags = local.tags
}

resource "azurerm_cognitive_deployment" "planner" {
  name                   = var.model.deployment_name
  cognitive_account_id   = azurerm_cognitive_account.foundry.id
  version_upgrade_option = "NoAutoUpgrade"
  model {
    format  = "OpenAI"
    name    = var.model.name
    version = var.model.version
  }
  sku {
    name     = var.model.sku_name
    capacity = var.model.capacity
  }

  # Foundry rejects concurrent project/model updates on the same account.
  depends_on = [azurerm_cognitive_account_project.agent]
}

resource "azurerm_role_assignment" "inference" {
  scope                = azurerm_cognitive_account.foundry.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = azurerm_user_assigned_identity.agent.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_log_analytics_workspace" "agent" {
  name                = "log-${local.name}"
  resource_group_name = azurerm_resource_group.agent.name
  location            = var.location
  sku                 = "PerGB2018"
  retention_in_days   = var.log_retention_days
  tags                = local.tags
}

resource "azurerm_application_insights" "agent" {
  name                = "appi-${local.name}"
  resource_group_name = azurerm_resource_group.agent.name
  location            = var.location
  workspace_id        = azurerm_log_analytics_workspace.agent.id
  application_type    = "web"
  tags                = local.tags
}
