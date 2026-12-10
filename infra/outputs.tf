output "resource_group_name" {
  value = azurerm_resource_group.agent.name
}

output "function_app_name" {
  value = azurerm_linux_function_app.agent.name
}

output "managed_identity_principal_id" {
  value = azurerm_user_assigned_identity.agent.principal_id
}

output "key_vault_name" {
  value = azurerm_key_vault.agent.name
}

output "agent_storage_account_name" {
  value = azurerm_storage_account.agent.name
}

output "application_insights_name" {
  value = azurerm_application_insights.agent.name
}

output "run_usage_workbook_id" {
  description = "Application Insights workbook ID for run/token dashboards; null when disabled."
  value       = var.enable_run_usage_workbook ? azurerm_application_insights_workbook.run_usage[0].id : null
}

output "run_usage_workbook_name" {
  description = "Workbook resource name (GUID) for run/token dashboards; null when disabled."
  value       = var.enable_run_usage_workbook ? azurerm_application_insights_workbook.run_usage[0].name : null
}

output "deployed_package_hash" {
  description = "Requested source hash when publishing is enabled; null during bootstrap. This is not a runtime health check."
  value       = var.function_bootstrap_only ? null : local.package_hash
}

output "application_deployment_enabled" {
  description = "False means infrastructure-only bootstrap; no application ZIP was requested in that phase."
  value       = !var.function_bootstrap_only
}
