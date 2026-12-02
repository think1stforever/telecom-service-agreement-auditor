output "action_group_id" {
  description = "Resource ID of the DLQ action group, for chaining additional alerts."
  value       = azurerm_monitor_action_group.sa_dlq.id
}

output "alert_rule_id" {
  description = "Resource ID of the DLQ spike alert rule."
  value       = azurerm_monitor_scheduled_query_rules_alert_v2.sa_dlq_spike.id
}

