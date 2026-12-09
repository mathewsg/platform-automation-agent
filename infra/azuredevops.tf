provider "azuredevops" {
  org_service_url = var.azure_devops_organization_url
  tenant_id       = var.tenant_id
  use_cli         = true
}

data "azuredevops_project" "requests" {
  name = var.azure_devops_project
}

resource "azuredevops_service_principal_entitlement" "agent" {
  origin_id            = azurerm_user_assigned_identity.agent.principal_id
  account_license_type = "stakeholder"
}

resource "azuredevops_group" "agent" {
  scope        = data.azuredevops_project.requests.id
  display_name = "Terraform agent ${local.name}"
  description  = "Read and update work-item requests; no repository or pipeline administration."
  members      = [azuredevops_service_principal_entitlement.agent.descriptor]
}

resource "azuredevops_project_permissions" "agent" {
  project_id = data.azuredevops_project.requests.id
  principal  = azuredevops_group.agent.id
  permissions = {
    GENERIC_READ = "Allow"
  }
}

resource "azuredevops_area_permissions" "agent" {
  project_id = data.azuredevops_project.requests.id
  principal  = azuredevops_group.agent.id
  path       = "/"
  permissions = {
    GENERIC_READ           = "Allow"
    WORK_ITEM_READ         = "Allow"
    WORK_ITEM_WRITE        = "Allow"
    WORK_ITEM_SAVE_COMMENT = "Allow"
  }
}
