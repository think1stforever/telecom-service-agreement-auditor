resource "azurerm_monitor_action_group" "sa_dlq" {
  name                = "ag-sa-dlq-${var.environment}"
  resource_group_name = var.resource_group_name
  short_name          = "sadlq${substr(var.environment, 0, 3)}"
  tags                = var.tags

  dynamic "email_receiver" {
    for_each = toset(var.alert_email_receivers)
    content {
      name                    = "email-${replace(email_receiver.value, "@", "-at-")}"
      email_address           = email_receiver.value
      use_common_alert_schema = true
    }
  }
}

resource "azurerm_monitor_scheduled_query_rules_alert_v2" "sa_dlq_spike" {
  name                = "alert-sa-dlq-spike-${var.environment}"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags

  evaluation_frequency = var.evaluation_frequency
  window_duration      = var.evaluation_window
  scopes               = [var.app_insights_id]
  severity             = var.severity

  criteria {
    query                   = <<-KQL
      traces
      | where customDimensions["event"] == "dlq_event_sent"
         or message startswith "dlq_event_sent"
      | project
          timestamp,
          source_pipeline = tostring(customDimensions["source_pipeline"]),
          original_hub    = tostring(customDimensions["original_hub"]),
          failure_reason  = tostring(customDimensions["failure_reason"])
    KQL
    time_aggregation_method = "Count"
    threshold               = var.spike_threshold
    operator                = "GreaterThan"

    dimension {
      name     = "source_pipeline"
      operator = "Include"
      values   = ["*"]
    }

    failing_periods {
      minimum_failing_periods_to_trigger_alert = 1
      number_of_evaluation_periods             = 1
    }
  }

  auto_mitigation_enabled          = true
  workspace_alerts_storage_enabled = false
  description                      = "Fires when more than ${var.spike_threshold} dlq_event_sent records appear in App Insights within ${var.evaluation_window} for ${var.environment}."
  display_name                     = "SA DLQ spike (${var.environment})"
  enabled                          = true

  action {
    action_groups = [azurerm_monitor_action_group.sa_dlq.id]
  }
}

