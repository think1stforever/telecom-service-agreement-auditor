variable "environment" {
  description = "Environment short name (dev/stage/prod). Used for resource naming and alert metadata."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group hosting the action group and alert rule."
  type        = string
}

variable "location" {
  description = "Azure region for the scheduled query alert rule (action groups are global and do not use this)."
  type        = string
}

variable "app_insights_id" {
  description = "Resource ID of the Application Insights instance the alert rule scopes to."
  type        = string
}

variable "alert_email_receivers" {
  description = "List of email addresses to notify on DLQ spike. When empty, the action group is created without email receivers so it can be wired manually in the portal later."
  type        = list(string)
  default     = []
}

variable "spike_threshold" {
  description = "Number of DLQ events within evaluation_window that triggers the alert."
  type        = number
}

variable "evaluation_window" {
  description = "ISO 8601 window over which dlq_event_sent records are counted (e.g. PT15M)."
  type        = string
  default     = "PT15M"
}

variable "evaluation_frequency" {
  description = "How often the alert query runs."
  type        = string
  default     = "PT5M"
}

variable "severity" {
  description = "Alert severity 0-4 (0 = critical)."
  type        = number
  default     = 2
}

variable "tags" {
  description = "Resource tags."
  type        = map(string)
  default     = {}
}

