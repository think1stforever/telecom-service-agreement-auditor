output "function_app_name" {
  value       = module.sa_function_app.function_app_name
  description = "Name of the deployed SA Function App."
}

output "resource_group_name" {
  value       = data.azurerm_resource_group.sa.name
  description = "Name of the resource group containing the SA resources."
}

output "function_app_hostname" {
  value       = module.sa_function_app.function_app_hostname
  description = "Default hostname of the SA Function App."
}


output "eventhub_namespace_id" {
  value       = azurerm_eventhub_namespace.sa.id
  description = "Resource ID of the SA Event Hub namespace."
}

output "storage_account_id" {
  value       = azurerm_storage_account.sa_func.id
  description = "Resource ID of the SA storage account."
}
