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

output "deployed_package_hash" {
  value = local.package_hash
}
