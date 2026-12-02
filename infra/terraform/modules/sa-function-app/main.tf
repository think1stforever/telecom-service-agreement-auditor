resource "azurerm_linux_function_app" "sa" {
  name                       = var.function_app_name
  resource_group_name        = var.resource_group_name
  location                   = var.location
  service_plan_id            = var.service_plan_id
  storage_account_name       = var.storage_account_name
  storage_account_access_key = var.storage_account_access_key
  tags = merge(var.tags, {
    "hidden-link: /app-insights-conn-string" = var.app_insights_connection_string
    "hidden-link: /app-insights-resource-id" = var.app_insights_resource_id
  })

  key_vault_reference_identity_id                = var.user_assigned_identity_id
  vnet_image_pull_enabled                        = true
  https_only                                     = true
  ftp_publish_basic_authentication_enabled       = false
  webdeploy_publish_basic_authentication_enabled = false

  identity {
    type         = "UserAssigned"
    identity_ids = [var.user_assigned_identity_id]
  }

  site_config {
    always_on = true

    application_insights_connection_string = var.app_insights_connection_string

    application_stack {
      python_version = "3.12"
    }
  }

  app_settings = {
    FUNCTIONS_WORKER_RUNTIME                   = "python"
    AZURE_CLIENT_ID                            = var.user_assigned_identity_client_id
    APPLICATIONINSIGHTS_CONNECTION_STRING      = var.app_insights_connection_string
    ApplicationInsightsAgent_EXTENSION_VERSION = "~4"
    SNOWFLAKE_ACCOUNT                          = var.snowflake_account
    SNOWFLAKE_DATABASE                         = var.snowflake_database
    SNOWFLAKE_SCHEMA                           = var.snowflake_schema
    SNOWFLAKE_WAREHOUSE                        = var.snowflake_warehouse
    SNOWFLAKE_ROLE                             = var.snowflake_role
    SNOWFLAKE_HOST                             = var.snowflake_host
    SNOWFLAKE_USER                             = "@Microsoft.KeyVault(VaultName=${var.key_vault_name};SecretName=SNOWFLAKE-USERNAME)"
    SNOWFLAKE_PRIVATE_KEY                      = "@Microsoft.KeyVault(VaultName=${var.key_vault_name};SecretName=SNOWFLAKE-PKEY)"
    BLOB_ACCOUNT_NAME                          = var.storage_account_name
    SA_CONTRACTS_CONTAINER                     = var.sa_contracts_container
    SA_ORDERFORMS_CONTAINER                    = var.sa_orderforms_container
    KEY_VAULT_NAME                             = var.key_vault_name
    ANOMALY_EVENT_HUB_CONNECTION               = var.anomaly_eventhub_conn
    ANOMALY_EVENT_HUB_NAME                     = var.anomaly_eventhub_name
    SOF_EVENT_HUB_SEND_CONNECTION              = var.sof_eventhub_send_conn
    SOF_EVENT_HUB_LISTEN_CONNECTION            = var.sof_eventhub_listen_conn
    SOF_EVENT_HUB_NAME                         = var.sof_eventhub_name
    SOF_ANALYSIS_EH_SEND_CONNECTION            = var.sof_analysis_eventhub_send_conn
    SOF_ANALYSIS_EH_LISTEN_CONNECTION          = var.sof_analysis_eventhub_listen_conn
    SOF_ANALYSIS_EH_NAME                       = var.sof_analysis_eventhub_name
    INVENTORY_EVENT_HUB_SEND_CONNECTION        = var.inventory_eventhub_send_conn
    INVENTORY_EVENT_HUB_LISTEN_CONNECTION      = var.inventory_eventhub_listen_conn
    INVENTORY_EVENT_HUB_NAME                   = var.inventory_eventhub_name
    INVENTORY_CONTAINER                        = var.inventory_container
    INVENTORY_EVENT_HUB_CONSUMER_GROUP         = var.inventory_eventhub_consumer_group
    INVENTORY_BRIDGED_EH_SEND_CONNECTION       = var.inventory_bridged_eventhub_send_conn
    INVENTORY_BRIDGED_EH_LISTEN_CONNECTION     = var.inventory_bridged_eventhub_listen_conn
    INVENTORY_BRIDGED_EH_NAME                  = var.inventory_bridged_eventhub_name
    INVENTORY_BRIDGED_EH_CONSUMER_GROUP        = var.inventory_bridged_eventhub_consumer_group
    USAC_EVENT_HUB_SEND_CONNECTION             = var.usac_eventhub_send_conn
    USAC_EVENT_HUB_LISTEN_CONNECTION           = var.usac_eventhub_listen_conn
    USAC_EVENT_HUB_NAME                        = var.usac_eventhub_name
    USAC_CONTAINER                             = var.usac_container
    USAC_EVENT_HUB_CONSUMER_GROUP              = var.usac_eventhub_consumer_group
    SERVICE_ORDERS_COSMOS_EH_CONSUMER_GROUP    = var.service_orders_cosmos_eventhub_consumer_group
    CONTRACT_STORE_BLOB_ACCOUNT_NAME           = var.contract_store_blob_account_name
    CONTRACT_STORE_BLOB_CONTAINER_NAME         = var.contract_store_blob_container_name
    CONTRACT_STORE_PREFIX                      = var.contract_store_prefix
    CONTRACT_STORE_SCAN_SCHEDULE               = var.contract_store_scan_schedule
    CONTRACT_STORE_SCAN_BATCH_SIZE             = tostring(var.contract_store_scan_batch_size)
    COSMOS_URL                                 = "@Microsoft.KeyVault(VaultName=${var.key_vault_name};SecretName=cosmosdb-accountendpoint)"
    COSMOS_KEY                                 = "@Microsoft.KeyVault(VaultName=${var.key_vault_name};SecretName=cosmosdb-accountkey)"
    COSMOS_DATABASE_NAME                       = "telecom_audit"
    SA_DLQ_EH_SEND_CONNECTION                  = var.dlq_eventhub_send_conn
    SA_DLQ_EH_NAME                             = var.dlq_eventhub_name
    SA_HIST_ENABLED                            = var.historical_enabled ? "true" : "false"
    SA_HIST_OUTBOX_ENABLED                     = var.historical_outbox_enabled ? "true" : "false"
    SA_HIST_PSEUDONYM_KEY                      = "@Microsoft.KeyVault(SecretUri=https://${var.key_vault_name}.vault.azure.net/secrets/${var.historical_pseudonym_key_secret_name})"
    SA_HIST_PSEUDONYM_KEY_PREVIOUS             = var.historical_pseudonym_previous_key_secret_name == "" ? "" : "@Microsoft.KeyVault(SecretUri=https://${var.key_vault_name}.vault.azure.net/secrets/${var.historical_pseudonym_previous_key_secret_name})"
    SA_HIST_AAD_TENANT_ID                      = var.historical_aad_tenant_id
    SA_HIST_AAD_AUDIENCE                       = var.historical_aad_audience
    SA_HIST_SCAN_SCHEDULE                      = var.historical_scan_schedule
    SA_HIST_SCAN_BATCH_SIZE                    = tostring(var.historical_scan_batch_size)
    SA_HIST_STAGE_PAIRS_PER_RUN                = tostring(var.historical_stage_pairs_per_run)
    SA_HIST_COORDINATION_CONTAINER             = var.historical_coordination_container
    SA_HIST_STAGE_BATCH_SIZE                   = tostring(var.historical_stage_batch_size)
    SA_HIST_STATEMENT_TIMEOUT_SECONDS          = tostring(var.historical_statement_timeout_seconds)
    SA_HIST_LOCK_TIMEOUT_SECONDS               = tostring(var.historical_lock_timeout_seconds)
    SA_HIST_INVOCATION_BUDGET_SECONDS          = tostring(var.historical_invocation_budget_seconds)
    OPENAI_ENDPOINT                            = "https://${var.aoai_account_name}.openai.azure.com/"
    OPENAI_DEPLOYMENT_NAME                     = var.aoai_deployment_name
    OPENAI_KEY_SECRET_NAME                     = var.aoai_key_secret_name
    KEYVAULT_URL                               = "https://${var.key_vault_name}.vault.azure.net/"
    OPENAI_KEY                                 = "@Microsoft.KeyVault(SecretUri=https://${var.key_vault_name}.vault.azure.net/secrets/${var.aoai_key_secret_name})"
    AZURE_DI_ENDPOINT                          = "@Microsoft.KeyVault(SecretUri=https://${var.key_vault_name}.vault.azure.net/secrets/azure-di-endpoint)"
    AZURE_DI_API_KEY                           = "@Microsoft.KeyVault(SecretUri=https://${var.key_vault_name}.vault.azure.net/secrets/azure-di-api-key)"
    AZURE_DI_API_VERSION                       = "2024-11-30"
    AZURE_DI_MODEL                             = "prebuilt-layout"
    AZURE_DI_POLL_TIMEOUT_SEC                  = "300"
    LARGE_PDF_PAGE_THRESHOLD                   = "8"
    USE_DI_FOR_LARGE_PDFS                      = "true"

    "AzureWebJobs.sa_func_main.Disabled"                        = "false"
    "AzureWebJobs.sa_sub_bridge_invoice.Disabled"               = "false"
    "AzureWebJobs.sa_sub_ingest_contract.Disabled"              = "false"
    "AzureWebJobs.sa_sub_ingest_service_order.Disabled"         = "false"
    "AzureWebJobs.sa_sub_publish_anomaly.Disabled"              = "false"
    "AzureWebJobs.sa_sub_trigger_analysis.Disabled"             = "false"
    "AzureWebJobs.sa_sub_bridge_sof.Disabled"                   = "false"
    "AzureWebJobs.sa_sub_sof_consumer.Disabled"                 = "false"
    "AzureWebJobs.sa_sub_sof_consumer_result.Disabled"          = "false"
    "AzureWebJobs.sa_sub_sof_analysis.Disabled"                 = "false"
    "AzureWebJobs.sa_sub_sof_pdf_json_trigger.Disabled"         = "false"
    "AzureWebJobs.sa_sub_ingest_inventory.Disabled"             = "false"
    "AzureWebJobs.sa_sub_bridge_inventory.Disabled"             = "false"
    "AzureWebJobs.sa_sub_bridge_inventory_cosmos.Disabled"      = "false"
    "AzureWebJobs.sa_sub_bridge_service_orders_cosmos.Disabled" = "false"
    "AzureWebJobs.sa_sub_contract_store_scan.Disabled"          = var.contract_store_scan_enabled ? "false" : "true"
    "AzureWebJobs.sa_sub_ingest_usac.Disabled"                  = "false"
    "AzureWebJobs.sa_sub_bridge_usac.Disabled"                  = "false"
    "AzureWebJobs.sa_sub_historical_line_item_scan.Disabled"    = var.historical_enabled ? "false" : "true"
  }

  lifecycle {
    precondition {
      condition     = var.historical_lock_timeout_seconds <= var.historical_statement_timeout_seconds
      error_message = "historical_lock_timeout_seconds must not exceed historical_statement_timeout_seconds."
    }
    precondition {
      condition     = var.historical_statement_timeout_seconds <= 300
      error_message = "historical_statement_timeout_seconds must not exceed 300 seconds."
    }
    precondition {
      condition     = var.historical_invocation_budget_seconds >= (2 * var.historical_statement_timeout_seconds) + 120 && var.historical_invocation_budget_seconds <= 1500
      error_message = "historical_invocation_budget_seconds must reserve two statement timeouts plus 120 seconds for cleanup and remain below the 30-minute host timeout."
    }
  }
}
