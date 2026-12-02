output "function_app_name" {
  value       = azurerm_linux_function_app.sa.name
  description = "Name of the deployed function app."
}

output "function_app_hostname" {
  value       = azurerm_linux_function_app.sa.default_hostname
  description = "Default hostname of the function app."
}

output "function_app_id" {
  value       = azurerm_linux_function_app.sa.id
  description = "Resource ID of the function app."
}
