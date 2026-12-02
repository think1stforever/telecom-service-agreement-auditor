variable "subscription_id" {
  description = "Azure subscription ID for this environment."
  type        = string
}

variable "tenant_id" {
  description = "Azure tenant ID."
  type        = string
}

variable "location" {
  description = "Azure region for this environment."
  type        = string
  default     = "westus2"
}

variable "resource_group_name" {
  description = "Name of the Azure resource group for SA resources."
  type        = string
}

variable "key_vault_name" {
  description = "Name of the Azure Key Vault holding SA secrets."
  type        = string
}

variable "key_vault_resource_group_name" {
  description = "Resource group containing the Key Vault (may differ from the SA resource group)."
  type        = string
}

variable "eventhub_namespace_name" {
  description = "Name of the Azure Event Hub namespace for SA."
  type        = string
}

variable "storage_account_name" {
  description = "Name of the storage account used by the SA function app."
  type        = string
}

variable "eh_storage_account_name" {
  description = "Name of the dedicated Event Hub checkpoint storage account."
  type        = string
}

variable "function_app_name" {
  description = "Name of the SA Azure Function App."
  type        = string
}

variable "ase_subscription_id" {
  description = "Subscription ID where the ASE resides (if different from the main subscription)."
  type        = string
  default     = null
}

variable "ase_resource_group_name" {
  description = "Resource group containing the App Service Environment."
  type        = string
}

variable "ase_name" {
  description = "Name of the App Service Environment."
  type        = string
}

variable "app_service_plan_sku" {
  description = "SKU for the App Service Plan in the ASE."
  type        = string
  default     = "I1v2"
}



variable "tags" {
  description = "Common tags applied to all resources."
  type        = map(string)
  default     = {}
}

variable "user_assigned_identity_id" {
  description = "Resource ID of the user-assigned managed identity for the function app."
  type        = string
}

variable "contract_store_blob_container_resource_id" {
  description = "Optional Contract Store Blob container resource ID for granting the Function App UMI Storage Blob Data Reader. Leave blank when managed outside this root."
  type        = string
  default     = ""
}

variable "contract_store_scan_enabled" {
  description = "Enable the Contract Store scanner only after Contract Store source settings and Blob RBAC are configured for this environment."
  type        = bool
  default     = false
}

variable "contract_store_blob_account_name" {
  description = "Contract Store source Blob storage account name."
  type        = string
  default     = ""
}

variable "contract_store_blob_container_name" {
  description = "Contract Store source Blob container name."
  type        = string
  default     = ""
}

variable "contract_store_prefix" {
  description = "Contract Store source prefix scanned for Contract attachments."
  type        = string
  default     = ""
}

variable "contract_store_scan_schedule" {
  description = "NCRONTAB schedule for Contract Store PDF polling."
  type        = string
  default     = "0 0 */6 * * *"
}

variable "contract_store_scan_batch_size" {
  description = "Maximum Contract Store source blobs evaluated per timer invocation."
  type        = number
  default     = 100
}

variable "historical_enabled" {
  description = "Enable the feature-gated historical line-item timer after historical source staging and grants are ready."
  type        = bool
  default     = false
}

variable "historical_outbox_enabled" {
  description = "Keep historical anomaly publication disabled while Dev E2E validates scanner output."
  type        = bool
  default     = false
}

variable "historical_scan_schedule" {
  description = "NCRONTAB schedule for the feature-gated historical line-item scan."
  type        = string
  default     = "0 */1 * * * *"
}

variable "historical_scan_batch_size" {
  description = "Maximum adjacent historical period pairs processed per timer invocation."
  type        = number
  default     = 100
}

variable "historical_stage_pairs_per_run" {
  description = "Maximum adjacent pairs staged for each durable Dev E2E request; one timer invocation may process multiple requests."
  type        = number
  default     = 4
}

variable "historical_invocation_budget_seconds" {
  description = "Maximum historical timer work duration before yielding for cleanup."
  type        = number
  default     = 1200
}

variable "historical_pseudonym_previous_key_secret_name" {
  description = "Optional Key Vault secret containing the previous historical pseudonym HMAC key during rotation."
  type        = string
  default     = ""
}

variable "vnet_name" {
  description = "Name of the virtual network for private endpoints."
  type        = string
}

variable "vnet_resource_group_name" {
  description = "Resource group containing the virtual network."
  type        = string
}

variable "subnet_name" {
  description = "Name of the subnet for private endpoints."
  type        = string
}
variable "dlq_alert_email_receivers" {
  description = "Email addresses to notify on DLQ spike alerts. Empty list creates the action group with no receivers (wire manually in portal later)."
  type        = list(string)
  default     = []
}

# --- APIM Variables ---

variable "apim_resource_group_name" {
  description = "Resource group containing the shared APIM instance."
  type        = string
}

variable "project_name" {
  description = "Project name for resource naming (e.g. 'telecom-audit')."
  type        = string
  default     = "telecom-audit"
}

variable "enterprise_application" {
  description = "Enterprise application client ID used as the JWT audience in APIM policies."
  type        = string
}


variable "service_base_url" {
  description = "Base URL for the SA Function App backend (ASE internal hostname + /api)."
  type        = string
}

variable "notification_service_principal_id" {
  description = "Optional object (principal) ID of the notification service principal granted Blob Contributor on USAC/inventory containers. Leave blank when unused."
  type        = string
  default     = ""
}

variable "cosmosdb_account_name" {
  description = "Name of the existing Azure Cosmos DB account hosting the telecom_audit database."
  type        = string
}

variable "cosmosdb_resource_group_name" {
  description = "Optional resource group containing the Cosmos DB account. Defaults to key_vault_resource_group_name when null."
  type        = string
  default     = null
}

variable "snowflake_account" {
  description = "Snowflake account identifier (e.g. '<orgname>-<account>')."
  type        = string
}

variable "snowflake_host" {
  description = "Snowflake regional host FQDN (e.g. '<orgname>-<account>.west-us-2.azure.snowflakecomputing.com')."
  type        = string
}

variable "snowflake_database" {
  description = "Target Snowflake database for this environment."
  type        = string
  default     = "TELECOM_AUDIT_DB_DEV"
}

variable "snowflake_schema" {
  description = "Target Snowflake schema for service agreements."
  type        = string
  default     = "SERVICE_AGREEMENTS"
}

variable "snowflake_role" {
  description = "Snowflake runtime ETL role for the Function App."
  type        = string
  default     = "TELECOM_AUDIT_DEV_ETL_ROLE"
}

variable "snowflake_warehouse" {
  description = "Snowflake warehouse for Function App queries."
  type        = string
  default     = "TELECOM_AUDIT_WH_M"
}
