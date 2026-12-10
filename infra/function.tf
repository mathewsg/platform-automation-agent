locals {
  app_directory = "${path.module}/../app"
  app_files = sort([
    for filename in fileset(local.app_directory, "**") : filename
    if(endswith(filename, ".py") || contains(["host.json", "requirements.txt"], filename))
    && !startswith(filename, ".") && !strcontains(filename, "/.")
  ])
  package_hash = sha256(join("", [
    for filename in local.app_files : "${filename}:${filesha256("${local.app_directory}/${filename}")};"
  ]))
  package_revision_suffix = var.deployment_revision == 0 ? "" : "-r${var.deployment_revision}"
}

data "archive_file" "function" {
  type        = "zip"
  output_path = "${path.module}/.terraform/agent-${local.package_hash}${local.package_revision_suffix}.zip"
  dynamic "source" {
    for_each = toset(local.app_files)
    content {
      filename = source.value
      content  = file("${local.app_directory}/${source.value}")
    }
  }
}

resource "azurerm_service_plan" "agent" {
  name                         = "plan-${local.name}"
  resource_group_name          = azurerm_resource_group.agent.name
  location                     = var.location
  os_type                      = "Linux"
  sku_name                     = var.function_plan_sku
  maximum_elastic_worker_count = var.maximum_function_instances
  tags                         = local.tags
}

resource "azurerm_linux_function_app" "agent" {
  name                                           = "fa-${local.name}"
  resource_group_name                            = azurerm_resource_group.agent.name
  location                                       = var.location
  service_plan_id                                = azurerm_service_plan.agent.id
  storage_account_name                           = azurerm_storage_account.host.name
  storage_account_access_key                     = azurerm_storage_account.host.primary_access_key
  functions_extension_version                    = "~4"
  https_only                                     = true
  public_network_access_enabled                  = true
  builtin_logging_enabled                        = false
  ftp_publish_basic_authentication_enabled       = false
  webdeploy_publish_basic_authentication_enabled = true
  key_vault_reference_identity_id                = azurerm_user_assigned_identity.agent.id
  zip_deploy_file                                = var.function_bootstrap_only ? null : data.archive_file.function.output_path
  tags                                           = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.agent.id]
  }

  site_config {
    always_on                              = true
    ftps_state                             = "Disabled"
    minimum_tls_version                    = "1.2"
    use_32_bit_worker                      = false
    application_insights_connection_string = azurerm_application_insights.agent.connection_string
    app_scale_limit                        = var.maximum_function_instances
    application_stack {
      python_version = "3.12"
    }
  }

  app_settings = {
    FUNCTIONS_WORKER_RUNTIME       = "python"
    SCM_DO_BUILD_DURING_DEPLOYMENT = "true"
    ENABLE_ORYX_BUILD              = "true"
    REQUESTS_CA_BUNDLE             = "/etc/ssl/certs/ca-certificates.crt"
    SSL_CERT_FILE                  = "/etc/ssl/certs/ca-certificates.crt"
    AZURE_CLIENT_ID                = azurerm_user_assigned_identity.agent.client_id
    POLL_SCHEDULE                  = var.poll_schedule
    ADO_ORGANIZATION_URL           = trimsuffix(var.azure_devops_organization_url, "/")
    ADO_PROJECT                    = var.azure_devops_project
    ADO_TOKEN                      = "@Microsoft.KeyVault(SecretUri=${azurerm_key_vault_secret.azure_devops_token.id})"
    ADO_READY_TAG                  = var.ready_tag
    ADO_WORK_ITEM_TYPE             = var.work_item_type
    ADO_REQUEST_FIELD              = var.request_field
    MODULE_COMMIT                  = var.module_commit == null ? "" : lower(var.module_commit)
    MODULE_BRANCH                  = var.module_branch
    MODULE_DIRECTORIES_JSON        = jsonencode(sort(tolist(var.module_directories)))
    ALLOWED_REPOSITORIES_JSON      = jsonencode(sort(tolist(var.allowed_target_repositories)))
    DEPLOYMENT_PROFILES_JSON       = jsonencode(var.deployment_profiles)
    GITHUB_TOKEN                   = "@Microsoft.KeyVault(SecretUri=${azurerm_key_vault_secret.github_token.id})"
    FOUNDRY_ENDPOINT               = "https://${azurerm_cognitive_account.foundry.custom_subdomain_name}.openai.azure.com/openai/v1"
    FOUNDRY_MODEL_DEPLOYMENT       = azurerm_cognitive_deployment.planner.name
    AGENT_BLOB_ENDPOINT            = azurerm_storage_account.agent.primary_blob_endpoint
    AGENT_QUEUE_ENDPOINT           = azurerm_storage_account.agent.primary_queue_endpoint
    AGENT_TABLE_ENDPOINT           = azurerm_storage_account.agent.primary_table_endpoint
    WORK_QUEUE_NAME                = local.work_queue_name
    STATE_TABLE_NAME               = local.state_table_name
    CATALOG_CONTAINER_NAME         = local.catalog_container
    AgentStorage__queueServiceUri  = azurerm_storage_account.agent.primary_queue_endpoint
    AgentStorage__credential       = "managedidentity"
    AgentStorage__clientId         = azurerm_user_assigned_identity.agent.client_id
  }

  depends_on = [
    azurerm_role_assignment.agent_storage,
    azurerm_role_assignment.agent_secrets,
    azurerm_role_assignment.inference,
    azapi_resource.catalog,
    azapi_resource.queue,
    azapi_resource.state
  ]
}

# The provider's create path does not explicitly enable SCM when its flag is true.
# Bootstrap must finish this ARM update before the second apply uploads the ZIP.
resource "azapi_update_resource" "scm_publishing_auth" {
  type        = "Microsoft.Web/sites/basicPublishingCredentialsPolicies@2023-12-01"
  resource_id = "${azurerm_linux_function_app.agent.id}/basicPublishingCredentialsPolicies/scm"
  body = {
    properties = {
      allow = true
    }
  }
}
