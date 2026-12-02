variable "resource_group_name" {
  type        = string
  description = "Name of the Azure resource group."
}

variable "location" {
  type        = string
  description = "Azure region for all resources."
}

variable "function_app_name" {
  type        = string
  description = "Name of the Azure Function App."
}

variable "service_plan_id" {
  type        = string
  description = "Resource ID of the App Service Plan to host the function app."
}

variable "storage_account_name" {
  type        = string
  description = "Name of the storage account for the function app."
}

variable "storage_account_access_key" {
  type        = string
  sensitive   = true
  description = "Primary access key for the function app host storage account."
}

variable "key_vault_name" {
  type        = string
  description = "Name of the Key Vault (used in Key Vault reference strings)."
}



variable "anomaly_eventhub_conn" {
  type        = string
  description = "Connection string for publishing anomalies to the SA Event Hub."
  sensitive   = true
}

variable "anomaly_eventhub_name" {
  type        = string
  description = "Event Hub name for the published anomalies stream."
  default     = "sa-anomalies"
}

variable "app_insights_connection_string" {
  type        = string
  description = "Application Insights connection string for the SA function app."
  sensitive   = true
}

variable "app_insights_resource_id" {
  type        = string
  description = "Resource ID of the Application Insights instance (used for hidden-link tag)."
}

variable "sa_contracts_container" {
  type        = string
  description = "Blob container name for SA contract uploads."
  default     = "sa-contracts"
}

variable "sa_orderforms_container" {
  type        = string
  description = "Blob container name watched for incoming invoice and service order form files (blob trigger path: sa-orderforms/incoming/{name})."
  default     = "sa-orderforms"
}

variable "inventory_container" {
  type        = string
  description = "Blob container watched for incoming vendor inventory snapshot files (blob trigger path: <container>/incoming/csv/{vendor}/{name})."
}

variable "sof_eventhub_send_conn" {
  type        = string
  description = "Send connection string for the service-order-form Event Hub."
  sensitive   = true
}

variable "sof_eventhub_listen_conn" {
  type        = string
  description = "Listen connection string for the service-order-form Event Hub."
  sensitive   = true
}

variable "sof_eventhub_name" {
  type        = string
  description = "Event Hub name for the service-order-form stream."
  default     = "eh-sa-service-order-form"
}

variable "sof_analysis_eventhub_send_conn" {
  type        = string
  description = "Send connection string for the sof-analysis Event Hub."
  sensitive   = true
}

variable "sof_analysis_eventhub_listen_conn" {
  type        = string
  description = "Listen connection string for the sof-analysis Event Hub."
  sensitive   = true
}

variable "sof_analysis_eventhub_name" {
  type        = string
  description = "Event Hub name for the sof-analysis stream."
  default     = "eh-sa-sof-analysis"
}

variable "inventory_eventhub_send_conn" {
  type        = string
  description = "Send connection string for the inventory ingestion Event Hub."
  sensitive   = true
}

variable "inventory_eventhub_listen_conn" {
  type        = string
  description = "Listen connection string for the inventory ingestion Event Hub."
  sensitive   = true
}

variable "inventory_eventhub_name" {
  type        = string
  description = "Event Hub name for the vendor inventory ingestion stream."
}

variable "inventory_eventhub_consumer_group" {
  type        = string
  description = "Consumer group the inventory bridge function listens on; surfaced to the app as INVENTORY_EVENT_HUB_CONSUMER_GROUP so the binding stays in sync with the provisioned consumer group."
}

variable "usac_eventhub_send_conn" {
  type        = string
  description = "Send connection string for the USAC ingestion Event Hub."
  sensitive   = true
}

variable "usac_eventhub_listen_conn" {
  type        = string
  description = "Listen connection string for the USAC ingestion Event Hub."
  sensitive   = true
}

variable "usac_eventhub_name" {
  type        = string
  description = "Event Hub name for the USAC credit ingestion stream."
}

variable "usac_container" {
  type        = string
  description = "Blob container watched for incoming USAC credit files (blob trigger path: <container>/incoming/{name})."
}

variable "usac_eventhub_consumer_group" {
  type        = string
  description = "Consumer group the USAC bridge function listens on; surfaced to the app as USAC_EVENT_HUB_CONSUMER_GROUP."
}

variable "dlq_eventhub_send_conn" {
  type        = string
  description = "Send connection string for the SA DLQ Event Hub."
  sensitive   = true
}

variable "dlq_eventhub_name" {
  type        = string
  description = "Event Hub name for the SA DLQ stream."
  default     = "eh-sa-dlq"
}

variable "historical_enabled" {
  type        = bool
  description = "Enables the isolated historical line-item comparison surface."
  default     = false
}

variable "historical_outbox_enabled" {
  type        = bool
  description = "Enables publication of historical anomaly outbox events."
  default     = false
}

variable "historical_scan_schedule" {
  type        = string
  description = "NCRONTAB schedule for the feature-gated historical line-item scan."
  default     = "0 0 */6 * * *"
}

variable "historical_scan_batch_size" {
  type        = number
  description = "Maximum adjacent historical period pairs processed per timer invocation."
  default     = 100
}

variable "historical_stage_pairs_per_run" {
  type        = number
  description = "Maximum adjacent pairs staged for each durable historical request; one timer invocation may process multiple requests."
  default     = 1

  validation {
    condition     = var.historical_stage_pairs_per_run >= 1
    error_message = "historical_stage_pairs_per_run must be at least 1."
  }
}

variable "historical_coordination_container" {
  type        = string
  description = "Private Blob container holding the distributed historical-write lease."
  default     = "sa-hist-coordination"
}

variable "historical_stage_batch_size" {
  type        = number
  description = "Maximum durable historical staging requests processed per timer invocation."
  default     = 10
}

variable "historical_statement_timeout_seconds" {
  type        = number
  description = "Maximum Snowflake statement duration for historical timer work before durable retry."
  default     = 300

  validation {
    condition     = var.historical_statement_timeout_seconds >= 1 && var.historical_statement_timeout_seconds <= 300
    error_message = "historical_statement_timeout_seconds must be between 1 and 300 seconds."
  }
}

variable "historical_lock_timeout_seconds" {
  type        = number
  description = "Maximum Snowflake lock wait for historical timer work before durable retry."
  default     = 60

  validation {
    condition     = var.historical_lock_timeout_seconds >= 1 && var.historical_lock_timeout_seconds <= 900
    error_message = "historical_lock_timeout_seconds must be between 1 and 900 seconds."
  }
}

variable "historical_invocation_budget_seconds" {
  type        = number
  description = "Maximum historical timer work duration before the worker yields for cleanup."
  default     = 1200

  validation {
    condition     = var.historical_invocation_budget_seconds >= 1 && var.historical_invocation_budget_seconds <= 1500
    error_message = "historical_invocation_budget_seconds must be between 1 and 1500 seconds."
  }
}

variable "historical_pseudonym_key_secret_name" {
  type        = string
  description = "Key Vault secret containing the rotatable HMAC key for historical output pseudonyms."
  default     = "SA-HIST-PSEUDONYM-KEY"
}

variable "historical_pseudonym_previous_key_secret_name" {
  type        = string
  description = "Optional Key Vault secret containing the previous historical pseudonym HMAC key during rotation."
  default     = ""
}

variable "historical_aad_tenant_id" {
  type        = string
  description = "Microsoft Entra tenant ID accepted by the historical review endpoint."
}

variable "historical_aad_audience" {
  type        = string
  description = "Microsoft Entra access-token audience accepted by the historical review endpoint."
}

variable "aoai_account_name" {
  type        = string
  default     = "oai-telecom-audit"
  description = "Name of the shared Azure OpenAI account. Used to derive the endpoint as https://<name>.openai.azure.com/. The API key is stored in this environment's Key Vault."
}

variable "aoai_deployment_name" {
  type        = string
  default     = "gpt-4o"
  description = "Azure OpenAI deployment name consumed as an app setting."
}

variable "aoai_key_secret_name" {
  type        = string
  default     = "ai-api-key"
  description = "Name of the Key Vault secret holding the Azure OpenAI API key."
}

variable "tags" {
  type        = map(string)
  description = "Tags to apply to the function app."
  default     = {}
}

variable "user_assigned_identity_id" {
  type        = string
  description = "Resource ID of the user-assigned managed identity for the function app."
}

variable "user_assigned_identity_client_id" {
  type        = string
  description = "Client ID of the user-assigned managed identity (used for AZURE_CLIENT_ID)."
}

variable "snowflake_account" {
  type        = string
  description = "Snowflake account identifier."
}

variable "snowflake_database" {
  type        = string
  description = "Snowflake database name."
}

variable "snowflake_schema" {
  type        = string
  description = "Snowflake schema name."
}

variable "snowflake_role" {
  type        = string
  description = "Snowflake role for the function app."
}

variable "snowflake_warehouse" {
  type        = string
  description = "Snowflake warehouse name."
}

variable "snowflake_host" {
  type        = string
  description = "Snowflake regional host (e.g. <orgname>-<account>.west-us-2.azure.snowflakecomputing.com)."
}

variable "inventory_bridged_eventhub_send_conn" {
  type        = string
  sensitive   = true
  description = "Send connection string for the inventory-bridged downstream Event Hub (emitted after Snowflake MERGE)."
}

variable "inventory_bridged_eventhub_listen_conn" {
  type        = string
  sensitive   = true
  description = "Listen connection string for the inventory-bridged Event Hub (consumed by bridge_inventory_cosmos)."
}

variable "inventory_bridged_eventhub_name" {
  type        = string
  description = "Event Hub name for the inventory-bridged stream."
  default     = "eh-sa-inventory-bridged"
}

variable "inventory_bridged_eventhub_consumer_group" {
  type        = string
  description = "Consumer group for the inventory Cosmos bridge function."
  default     = "cg-inventory-cosmos-bridge"
}

variable "service_orders_cosmos_eventhub_consumer_group" {
  type        = string
  description = "Consumer group for the service-orders Cosmos bridge function."
  default     = "cg-service-orders-cosmos"
}

variable "contract_store_scan_enabled" {
  type        = bool
  description = "Whether to enable the Contract Store scanner. Keep disabled until environment-specific source settings and Blob RBAC are configured."
  default     = false
}

variable "contract_store_blob_account_name" {
  type        = string
  description = "Contract Store source Blob storage account name."
  default     = ""
}

variable "contract_store_blob_container_name" {
  type        = string
  description = "Contract Store source Blob container name."
  default     = ""
}

variable "contract_store_prefix" {
  type        = string
  description = "Contract Store source prefix scanned for Contract attachments."
  default     = ""
}

variable "contract_store_scan_schedule" {
  type        = string
  description = "NCRONTAB schedule for Contract Store PDF polling."
  default     = "0 0 */6 * * *"
}

variable "contract_store_scan_batch_size" {
  type        = number
  description = "Maximum Contract Store source blobs evaluated per timer invocation."
  default     = 100
}
