mock_provider "azurerm" {
  # This optional/computed field is empty on an app created without a ZIP.
  # Keep that value known during plans; explicit configured ZIP paths still win.
  mock_resource "azurerm_linux_function_app" {
    override_during = plan
    defaults = {
      id              = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/mock/providers/Microsoft.Web/sites/mock"
      zip_deploy_file = ""
    }
  }

  mock_data "azurerm_client_config" {
    defaults = {
      object_id       = "00000000-0000-0000-0000-000000000001"
      subscription_id = "00000000-0000-0000-0000-000000000000"
      tenant_id       = "00000000-0000-0000-0000-000000000000"
    }
  }
}

mock_provider "azapi" {}
mock_provider "archive" {}
mock_provider "random" {}

variables {
  subscription_id               = "00000000-0000-0000-0000-000000000000"
  tenant_id                     = "00000000-0000-0000-0000-000000000000"
  location                      = "swedencentral"
  azure_devops_organization_url = "https://dev.azure.com/example"
  azure_devops_project          = "Example"
  module_directories            = ["modules/*"]
  allowed_target_repositories   = ["example/workloads"]
  model = {
    name     = "fixture"
    version  = "fixture"
    sku_name = "Standard"
    capacity = 1
  }
  deployment_profiles = {
    dev = {
      subscription_id = "00000000-0000-0000-0000-000000000000"
      location        = "swedencentral"
    }
  }
  github_token = {
    token_file = "tests/fixtures/github-pat.txt"
  }
  azure_devops_token = {
    token_file = "tests/fixtures/azure-devops-pat.txt"
  }
}

run "bootstrap_configures_publishing_without_uploading_code" {
  command = plan
  variables {
    function_bootstrap_only = true
  }
  assert {
    condition     = azurerm_linux_function_app.agent.zip_deploy_file == null || azurerm_linux_function_app.agent.zip_deploy_file == ""
    error_message = "Bootstrap must not invoke inline ZIP publishing before SCM authentication is enabled."
  }
  assert {
    condition     = azapi_update_resource.scm_publishing_auth.body.properties.allow && !azurerm_linux_function_app.agent.ftp_publish_basic_authentication_enabled
    error_message = "Bootstrap must explicitly enable SCM publishing while keeping FTP credentials disabled."
  }
  assert {
    condition     = !output.application_deployment_enabled && output.deployed_package_hash == null
    error_message = "Bootstrap outputs must not imply that application code was deployed."
  }
}

run "publishing_selects_a_revisioned_package" {
  command = plan
  variables {
    function_bootstrap_only = false
    deployment_revision     = 1
  }
  assert {
    condition     = endswith(azurerm_linux_function_app.agent.zip_deploy_file, "-r1.zip") && output.application_deployment_enabled
    error_message = "The publishing phase must request the revisioned ZIP."
  }
}

run "legacy_revision_preserves_the_original_filename" {
  command = plan
  variables {
    function_bootstrap_only = false
    deployment_revision     = 0
  }
  assert {
    condition     = endswith(azurerm_linux_function_app.agent.zip_deploy_file, "agent-${output.deployed_package_hash}.zip")
    error_message = "Revision zero must preserve the recorded legacy ZIP path during authentication-only recovery."
  }
}

run "reject_negative_deployment_revision" {
  command = plan
  variables {
    deployment_revision = -1
  }
  expect_failures = [var.deployment_revision]
}

run "reject_fractional_deployment_revision" {
  command = plan
  variables {
    deployment_revision = 1.5
  }
  expect_failures = [var.deployment_revision]
}
