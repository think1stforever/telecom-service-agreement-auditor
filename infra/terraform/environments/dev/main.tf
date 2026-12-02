terraform {
  required_version = ">= 1.8.0"

  backend "azurerm" {}

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.0"
    }
  }
}

provider "azurerm" {
  subscription_id     = var.subscription_id
  tenant_id           = var.tenant_id
  use_oidc            = true
  storage_use_azuread = true
  features {}
}

locals {
  tags = merge(var.tags, {
    environment = "dev"
  })

  # Construct the ASE resource ID directly instead of using a data source.
  # The deploy SPN has Web Plan Contributor (join) but lacks read on the ASE subscription.
  app_service_environment_id = "/subscriptions/${coalesce(var.ase_subscription_id, var.subscription_id)}/resourceGroups/${var.ase_resource_group_name}/providers/Microsoft.Web/hostingEnvironments/${var.ase_name}"

  subnet_id = "/subscriptions/${var.subscription_id}/resourceGroups/${var.vnet_resource_group_name}/providers/Microsoft.Network/virtualNetworks/${var.vnet_name}/subnets/${var.subnet_name}"
}

data "azurerm_resource_group" "sa" {
  name = var.resource_group_name
}

data "azurerm_key_vault" "sa" {
  name                = var.key_vault_name
  resource_group_name = var.key_vault_resource_group_name
}

data "azurerm_user_assigned_identity" "sa" {
  name                = element(split("/", var.user_assigned_identity_id), length(split("/", var.user_assigned_identity_id)) - 1)
  resource_group_name = element(split("/", var.user_assigned_identity_id), index(split("/", var.user_assigned_identity_id), "resourceGroups") + 1)
}

resource "azurerm_log_analytics_workspace" "sa" {
  name                       = replace(var.function_app_name, "func-", "law-")
  resource_group_name        = data.azurerm_resource_group.sa.name
  location                   = data.azurerm_resource_group.sa.location
  sku                        = "PerGB2018"
  retention_in_days          = 30
  internet_ingestion_enabled = true
  internet_query_enabled     = true
  tags                       = local.tags
}

resource "azurerm_application_insights" "sa" {
  name                = replace(var.function_app_name, "func-", "appi-")
  resource_group_name = data.azurerm_resource_group.sa.name
  location            = data.azurerm_resource_group.sa.location
  application_type    = "web"
  sampling_percentage = 0
  workspace_id        = azurerm_log_analytics_workspace.sa.id
  tags                = local.tags
}

resource "azurerm_service_plan" "sa" {
  name                       = "${var.function_app_name}-plan"
  resource_group_name        = data.azurerm_resource_group.sa.name
  location                   = data.azurerm_resource_group.sa.location
  os_type                    = "Linux"
  sku_name                   = var.app_service_plan_sku
  app_service_environment_id = local.app_service_environment_id
  tags                       = local.tags
}

resource "azurerm_eventhub_namespace" "sa" {
  name                          = var.eventhub_namespace_name
  location                      = data.azurerm_resource_group.sa.location
  resource_group_name           = data.azurerm_resource_group.sa.name
  sku                           = "Premium"
  capacity                      = 1
  public_network_access_enabled = false
  tags                          = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [var.user_assigned_identity_id]
  }

  lifecycle {
    ignore_changes = [maximum_throughput_units]
  }
}

resource "azurerm_private_endpoint" "sa_eh_namespace" {
  name                = "pep-${var.eventhub_namespace_name}"
  location            = data.azurerm_resource_group.sa.location
  resource_group_name = data.azurerm_resource_group.sa.name
  subnet_id           = local.subnet_id
  tags                = local.tags

  private_service_connection {
    name                           = "psc-${var.eventhub_namespace_name}"
    private_connection_resource_id = azurerm_eventhub_namespace.sa.id
    is_manual_connection           = false
    subresource_names              = ["namespace"]
  }

  lifecycle {
    ignore_changes = [name, subnet_id, private_service_connection[0].name]
  }
}

resource "azurerm_eventhub" "sa_anomalies" {
  name              = "sa-anomalies"
  namespace_id      = azurerm_eventhub_namespace.sa.id
  partition_count   = 2
  message_retention = 1

  lifecycle {
    ignore_changes = [partition_count]
  }
}

resource "azurerm_eventhub_authorization_rule" "sa_anomalies_send" {
  name                = "sa-anomalies-send"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_anomalies.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = false
  send                = true
  manage              = false
}

resource "azurerm_eventhub" "sa_sof" {
  name              = "eh-sa-service-order-form"
  namespace_id      = azurerm_eventhub_namespace.sa.id
  partition_count   = 2
  message_retention = 1

  lifecycle {
    ignore_changes = [partition_count]
  }
}

resource "azurerm_eventhub" "sa_sof_analysis" {
  name              = "eh-sa-sof-analysis"
  namespace_id      = azurerm_eventhub_namespace.sa.id
  partition_count   = 2
  message_retention = 1

  lifecycle {
    ignore_changes = [partition_count]
  }
}

resource "azurerm_eventhub_consumer_group" "sof_router" {
  name                = "cg-sof-router"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_sof.name
  resource_group_name = data.azurerm_resource_group.sa.name
}

resource "azurerm_eventhub_consumer_group" "sof_bridge" {
  name                = "cg-sof-bridge"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_sof.name
  resource_group_name = data.azurerm_resource_group.sa.name
}

resource "azurerm_eventhub_consumer_group" "service_orders_cosmos" {
  name                = "cg-service-orders-cosmos"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_sof.name
  resource_group_name = data.azurerm_resource_group.sa.name
}

resource "azurerm_eventhub" "sa_inventory" {
  name              = "eh-sa-inventory"
  namespace_id      = azurerm_eventhub_namespace.sa.id
  partition_count   = 2
  message_retention = 1

  lifecycle {
    ignore_changes = [partition_count]
  }
}

resource "azurerm_eventhub_consumer_group" "inventory_bridge" {
  name                = "cg-inventory-bridge"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_inventory.name
  resource_group_name = data.azurerm_resource_group.sa.name
}

resource "azurerm_eventhub_authorization_rule" "sa_inventory_send" {
  name                = "sa-inventory-send"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_inventory.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = false
  send                = true
  manage              = false
}

resource "azurerm_eventhub_authorization_rule" "sa_inventory_listen" {
  name                = "sa-inventory-listen"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_inventory.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = true
  send                = false
  manage              = false
}

# --- USAC EventHub ---
resource "azurerm_eventhub" "sa_usac" {
  name              = "eh-sa-usac"
  namespace_id      = azurerm_eventhub_namespace.sa.id
  partition_count   = 2
  message_retention = 1

  lifecycle {
    ignore_changes = [partition_count]
  }
}

resource "azurerm_eventhub_consumer_group" "usac_bridge" {
  name                = "cg-usac-bridge"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_usac.name
  resource_group_name = data.azurerm_resource_group.sa.name
}

resource "azurerm_eventhub_authorization_rule" "sa_usac_send" {
  name                = "sa-usac-send"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_usac.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = false
  send                = true
  manage              = false
}

resource "azurerm_eventhub_authorization_rule" "sa_usac_listen" {
  name                = "sa-usac-listen"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_usac.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = true
  send                = false
  manage              = false
}

resource "azurerm_eventhub_consumer_group" "sof_llm" {
  name                = "cg-sof-llm"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_sof_analysis.name
  resource_group_name = data.azurerm_resource_group.sa.name
}

resource "azurerm_eventhub_consumer_group" "sof_result" {
  name                = "cg-sof-result"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_sof_analysis.name
  resource_group_name = data.azurerm_resource_group.sa.name
}

resource "azurerm_eventhub_authorization_rule" "sa_sof_send" {
  name                = "sa-sof-send"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_sof.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = false
  send                = true
  manage              = false
}

resource "azurerm_eventhub_authorization_rule" "sa_sof_listen" {
  name                = "sa-sof-listen"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_sof.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = true
  send                = false
  manage              = false
}

resource "azurerm_eventhub_authorization_rule" "sa_sof_analysis_send" {
  name                = "sa-sof-analysis-send"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_sof_analysis.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = false
  send                = true
  manage              = false
}

resource "azurerm_eventhub_authorization_rule" "sa_sof_analysis_listen" {
  name                = "sa-sof-analysis-listen"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_sof_analysis.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = true
  send                = false
  manage              = false
}

resource "azurerm_storage_account" "sa_func" {
  name                             = var.storage_account_name
  resource_group_name              = data.azurerm_resource_group.sa.name
  location                         = data.azurerm_resource_group.sa.location
  account_tier                     = "Standard"
  account_replication_type         = "LRS"
  allow_nested_items_to_be_public  = false
  public_network_access_enabled    = false
  cross_tenant_replication_enabled = false
  allowed_copy_scope               = "PrivateLink"
  tags                             = local.tags

  lifecycle {
    ignore_changes = [name]
  }
}

resource "azurerm_storage_container" "sa_contracts" {
  name                  = "sa-contracts"
  storage_account_id    = azurerm_storage_account.sa_func.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "sa_orderforms" {
  name                  = "sa-orderforms"
  storage_account_id    = azurerm_storage_account.sa_func.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "sa_hist_coordination" {
  name                  = "sa-hist-coordination"
  storage_account_id    = azurerm_storage_account.sa_func.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "sa_inventory" {
  name                  = "sa-inventory"
  storage_account_id    = azurerm_storage_account.sa_func.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "sa_usac" {
  name                  = "sa-usac"
  storage_account_id    = azurerm_storage_account.sa_func.id
  container_access_type = "private"
}

# --- Storage Private Endpoints ---
resource "azurerm_private_endpoint" "sa_storage_blob" {
  name                = "pep-${var.storage_account_name}-blob"
  location            = data.azurerm_resource_group.sa.location
  resource_group_name = data.azurerm_resource_group.sa.name
  subnet_id           = local.subnet_id
  tags                = local.tags

  private_service_connection {
    name                           = "psc-${var.storage_account_name}-blob"
    private_connection_resource_id = azurerm_storage_account.sa_func.id
    subresource_names              = ["blob"]
    is_manual_connection           = false
  }

  lifecycle {
    ignore_changes = [name, subnet_id, private_service_connection[0].name]
  }
}

resource "azurerm_private_endpoint" "sa_storage_queue" {
  name                = "pep-${var.storage_account_name}-queue"
  location            = data.azurerm_resource_group.sa.location
  resource_group_name = data.azurerm_resource_group.sa.name
  subnet_id           = local.subnet_id
  tags                = local.tags

  private_service_connection {
    name                           = "psc-${var.storage_account_name}-queue"
    private_connection_resource_id = azurerm_storage_account.sa_func.id
    subresource_names              = ["queue"]
    is_manual_connection           = false
  }

  lifecycle {
    ignore_changes = [name, subnet_id, private_service_connection[0].name]
  }
}

resource "azurerm_private_endpoint" "sa_storage_table" {
  name                = "pep-${var.storage_account_name}-table"
  location            = data.azurerm_resource_group.sa.location
  resource_group_name = data.azurerm_resource_group.sa.name
  subnet_id           = local.subnet_id
  tags                = local.tags

  private_service_connection {
    name                           = "psc-${var.storage_account_name}-table"
    private_connection_resource_id = azurerm_storage_account.sa_func.id
    subresource_names              = ["table"]
    is_manual_connection           = false
  }

  lifecycle {
    ignore_changes = [name, subnet_id, private_service_connection[0].name]
  }
}

resource "azurerm_private_endpoint" "sa_storage_file" {
  name                = "pep-${var.storage_account_name}-file"
  location            = data.azurerm_resource_group.sa.location
  resource_group_name = data.azurerm_resource_group.sa.name
  subnet_id           = local.subnet_id
  tags                = local.tags

  private_service_connection {
    name                           = "psc-${var.storage_account_name}-file"
    private_connection_resource_id = azurerm_storage_account.sa_func.id
    subresource_names              = ["file"]
    is_manual_connection           = false
  }

  lifecycle {
    ignore_changes = [name, subnet_id, private_service_connection[0].name]
  }
}

resource "azurerm_eventhub" "sa_inventory_bridged" {
  name              = "eh-sa-inventory-bridged"
  namespace_id      = azurerm_eventhub_namespace.sa.id
  partition_count   = 2
  message_retention = 1

  lifecycle {
    ignore_changes = [partition_count]
  }
}

resource "azurerm_eventhub_consumer_group" "inventory_cosmos_bridge" {
  name                = "cg-inventory-cosmos-bridge"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_inventory_bridged.name
  resource_group_name = data.azurerm_resource_group.sa.name
}

resource "azurerm_eventhub_authorization_rule" "sa_inventory_bridged_send" {
  name                = "sa-inventory-bridged-send"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_inventory_bridged.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = false
  send                = true
  manage              = false
}

resource "azurerm_eventhub_authorization_rule" "sa_inventory_bridged_listen" {
  name                = "sa-inventory-bridged-listen"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_inventory_bridged.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = true
  send                = false
  manage              = false
}

resource "azurerm_eventhub" "sa_dlq" {
  name              = "eh-sa-dlq"
  namespace_id      = azurerm_eventhub_namespace.sa.id
  partition_count   = 2
  message_retention = 1

  lifecycle {
    ignore_changes = [partition_count]
  }
}

resource "azurerm_eventhub_authorization_rule" "sa_dlq_send" {
  name                = "sa-dlq-send"
  namespace_name      = azurerm_eventhub_namespace.sa.name
  eventhub_name       = azurerm_eventhub.sa_dlq.name
  resource_group_name = data.azurerm_resource_group.sa.name
  listen              = false
  send                = true
  manage              = false
}

module "sa_function_app" {
  source = "../../modules/sa-function-app"

  resource_group_name            = data.azurerm_resource_group.sa.name
  location                       = data.azurerm_resource_group.sa.location
  function_app_name              = var.function_app_name
  service_plan_id                = azurerm_service_plan.sa.id
  storage_account_name           = azurerm_storage_account.sa_func.name
  storage_account_access_key     = azurerm_storage_account.sa_func.primary_access_key
  key_vault_name                 = data.azurerm_key_vault.sa.name
  sa_contracts_container         = azurerm_storage_container.sa_contracts.name
  sa_orderforms_container        = azurerm_storage_container.sa_orderforms.name
  app_insights_connection_string = azurerm_application_insights.sa.connection_string
  app_insights_resource_id       = azurerm_application_insights.sa.id
  anomaly_eventhub_conn          = azurerm_eventhub_authorization_rule.sa_anomalies_send.primary_connection_string
  anomaly_eventhub_name          = azurerm_eventhub.sa_anomalies.name
  tags                           = local.tags

  sof_eventhub_send_conn                        = azurerm_eventhub_authorization_rule.sa_sof_send.primary_connection_string
  sof_eventhub_listen_conn                      = azurerm_eventhub_authorization_rule.sa_sof_listen.primary_connection_string
  sof_eventhub_name                             = azurerm_eventhub.sa_sof.name
  sof_analysis_eventhub_send_conn               = azurerm_eventhub_authorization_rule.sa_sof_analysis_send.primary_connection_string
  sof_analysis_eventhub_listen_conn             = azurerm_eventhub_authorization_rule.sa_sof_analysis_listen.primary_connection_string
  sof_analysis_eventhub_name                    = azurerm_eventhub.sa_sof_analysis.name
  service_orders_cosmos_eventhub_consumer_group = azurerm_eventhub_consumer_group.service_orders_cosmos.name
  contract_store_scan_enabled                   = var.contract_store_scan_enabled
  contract_store_blob_account_name              = var.contract_store_blob_account_name
  contract_store_blob_container_name            = var.contract_store_blob_container_name
  contract_store_prefix                         = var.contract_store_prefix
  contract_store_scan_schedule                  = var.contract_store_scan_schedule
  contract_store_scan_batch_size                = var.contract_store_scan_batch_size

  inventory_eventhub_send_conn      = azurerm_eventhub_authorization_rule.sa_inventory_send.primary_connection_string
  inventory_eventhub_listen_conn    = azurerm_eventhub_authorization_rule.sa_inventory_listen.primary_connection_string
  inventory_eventhub_name           = azurerm_eventhub.sa_inventory.name
  inventory_container               = azurerm_storage_container.sa_inventory.name
  inventory_eventhub_consumer_group = azurerm_eventhub_consumer_group.inventory_bridge.name

  inventory_bridged_eventhub_send_conn      = azurerm_eventhub_authorization_rule.sa_inventory_bridged_send.primary_connection_string
  inventory_bridged_eventhub_listen_conn    = azurerm_eventhub_authorization_rule.sa_inventory_bridged_listen.primary_connection_string
  inventory_bridged_eventhub_name           = azurerm_eventhub.sa_inventory_bridged.name
  inventory_bridged_eventhub_consumer_group = azurerm_eventhub_consumer_group.inventory_cosmos_bridge.name

  usac_eventhub_send_conn      = azurerm_eventhub_authorization_rule.sa_usac_send.primary_connection_string
  usac_eventhub_listen_conn    = azurerm_eventhub_authorization_rule.sa_usac_listen.primary_connection_string
  usac_eventhub_name           = azurerm_eventhub.sa_usac.name
  usac_container               = azurerm_storage_container.sa_usac.name
  usac_eventhub_consumer_group = azurerm_eventhub_consumer_group.usac_bridge.name

  dlq_eventhub_send_conn                        = azurerm_eventhub_authorization_rule.sa_dlq_send.primary_connection_string
  dlq_eventhub_name                             = azurerm_eventhub.sa_dlq.name
  historical_enabled                            = var.historical_enabled
  historical_outbox_enabled                     = var.historical_outbox_enabled
  historical_scan_schedule                      = var.historical_scan_schedule
  historical_scan_batch_size                    = var.historical_scan_batch_size
  historical_stage_pairs_per_run                = var.historical_stage_pairs_per_run
  historical_invocation_budget_seconds          = var.historical_invocation_budget_seconds
  historical_coordination_container             = azurerm_storage_container.sa_hist_coordination.name
  historical_pseudonym_previous_key_secret_name = var.historical_pseudonym_previous_key_secret_name
  historical_aad_tenant_id                      = var.tenant_id
  historical_aad_audience                       = var.enterprise_application

  user_assigned_identity_id        = var.user_assigned_identity_id
  user_assigned_identity_client_id = data.azurerm_user_assigned_identity.sa.client_id

  snowflake_account   = var.snowflake_account
  snowflake_database  = var.snowflake_database
  snowflake_schema    = var.snowflake_schema
  snowflake_role      = var.snowflake_role
  snowflake_warehouse = var.snowflake_warehouse
  snowflake_host      = var.snowflake_host
}

resource "azurerm_role_assignment" "sa_func_blob" {
  # Existing Storage Blob Data Contributor grant. Kept as-is (not changed to Owner)
  # so Terraform does not destroy+recreate the role assignment, which the
  # low-privilege deploy identity cannot do (no Microsoft.Authorization/roleAssignments/delete).
  # The Owner grant is added additively below; remove this Contributor assignment in
  # a follow-up once deletion permissions/cleanup are in place.
  scope                = azurerm_storage_account.sa_func.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = data.azurerm_user_assigned_identity.sa.principal_id
}

resource "azurerm_role_assignment" "sa_func_blob_owner" {
  # Storage Blob Data Owner is required for the Function App's identity-based host
  # storage connection (AzureWebJobsStorage__): the host needs blob lease + container
  # management on the deployment/runtime container. Added additively alongside the
  # Contributor assignment above to avoid a destroy+recreate the deploy identity
  # cannot perform; Owner is a superset, so the effective access is Owner.
  # https://learn.microsoft.com/azure/azure-functions/functions-reference#connecting-to-host-storage-with-an-identity
  scope                = azurerm_storage_account.sa_func.id
  role_definition_name = "Storage Blob Data Owner"
  principal_id         = data.azurerm_user_assigned_identity.sa.principal_id
}

resource "azurerm_role_assignment" "sa_func_queue" {
  scope                = azurerm_storage_account.sa_func.id
  role_definition_name = "Storage Queue Data Contributor"
  principal_id         = data.azurerm_user_assigned_identity.sa.principal_id
}

resource "azurerm_role_assignment" "sa_func_table" {
  scope                = azurerm_storage_account.sa_func.id
  role_definition_name = "Storage Table Data Contributor"
  principal_id         = data.azurerm_user_assigned_identity.sa.principal_id
}

resource "azurerm_role_assignment" "sa_func_blob_notification_service" {
  # Optional grant for a separate notification/email ingestion service
  # principal to upload USAC attachments to the sa-usac container.
  count                = var.notification_service_principal_id != "" ? 1 : 0
  scope                = azurerm_storage_container.sa_usac.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = var.notification_service_principal_id
}

resource "azurerm_role_assignment" "sa_inventory_blob_notification_service" {
  # Optional grant for a separate notification/email ingestion service
  # principal to upload carrier inventory attachments to sa-inventory.
  count                = var.notification_service_principal_id != "" ? 1 : 0
  scope                = azurerm_storage_container.sa_inventory.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = var.notification_service_principal_id
}

resource "azurerm_role_assignment" "sa_contract_store_blob_reader" {
  count                = var.contract_store_blob_container_resource_id != "" ? 1 : 0
  scope                = var.contract_store_blob_container_resource_id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = data.azurerm_user_assigned_identity.sa.principal_id
}



# === EventHub Checkpoint Storage Account ===
# Dedicated storage account for Event Hub consumer group checkpoint containers.
# Separate from the function host storage (sa_func).

resource "azurerm_storage_account" "sa_eh" {
  name                             = var.eh_storage_account_name
  resource_group_name              = data.azurerm_resource_group.sa.name
  location                         = data.azurerm_resource_group.sa.location
  account_tier                     = "Standard"
  account_replication_type         = "LRS"
  allow_nested_items_to_be_public  = false
  public_network_access_enabled    = false
  cross_tenant_replication_enabled = false
  allowed_copy_scope               = "PrivateLink"
  tags                             = local.tags

  lifecycle {
    ignore_changes = [name]
  }
}

resource "azurerm_private_endpoint" "sa_eh_blob" {
  name                = "pep-${var.eh_storage_account_name}-blob"
  location            = data.azurerm_resource_group.sa.location
  resource_group_name = data.azurerm_resource_group.sa.name
  subnet_id           = local.subnet_id
  tags                = local.tags

  private_service_connection {
    name                           = "psc-${var.eh_storage_account_name}-blob"
    private_connection_resource_id = azurerm_storage_account.sa_eh.id
    subresource_names              = ["blob"]
    is_manual_connection           = false
  }

  lifecycle {
    ignore_changes = [name, subnet_id, private_service_connection[0].name]
  }
}

resource "azurerm_role_assignment" "sa_eh_blob_contributor" {
  scope                = azurerm_storage_account.sa_eh.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = data.azurerm_user_assigned_identity.sa.principal_id
}

# --- EventHub checkpoint containers (one per consumer group) ---
resource "azurerm_storage_container" "cg_sof_router" {
  name                  = "cg-sof-router"
  storage_account_id    = azurerm_storage_account.sa_eh.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "cg_sof_bridge" {
  name                  = "cg-sof-bridge"
  storage_account_id    = azurerm_storage_account.sa_eh.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "cg_service_orders_cosmos" {
  name                  = "cg-service-orders-cosmos"
  storage_account_id    = azurerm_storage_account.sa_eh.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "cg_inventory_bridge" {
  name                  = "cg-inventory-bridge"
  storage_account_id    = azurerm_storage_account.sa_eh.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "cg_inventory_cosmos_bridge" {
  name                  = "cg-inventory-cosmos-bridge"
  storage_account_id    = azurerm_storage_account.sa_eh.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "cg_sof_llm" {
  name                  = "cg-sof-llm"
  storage_account_id    = azurerm_storage_account.sa_eh.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "cg_sof_result" {
  name                  = "cg-sof-result"
  storage_account_id    = azurerm_storage_account.sa_eh.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "cg_usac_bridge" {
  name                  = "cg-usac-bridge"
  storage_account_id    = azurerm_storage_account.sa_eh.id
  container_access_type = "private"
}

module "sa_dlq_alerts" {
  source                = "../../modules/sa-dlq-alerts"
  environment           = "dev"
  resource_group_name   = data.azurerm_resource_group.sa.name
  location              = data.azurerm_resource_group.sa.location
  app_insights_id       = azurerm_application_insights.sa.id
  alert_email_receivers = var.dlq_alert_email_receivers
  spike_threshold       = 50
  tags                  = local.tags
}

# --- USAC Cosmos container ---
module "cosmos_container_usac" {
  source = "../../modules/cosmos-container"

  resource_group_name   = coalesce(var.cosmosdb_resource_group_name, var.key_vault_resource_group_name)
  cosmosdb_account_name = var.cosmosdb_account_name

  databases = {
    "telecom_audit" = {
      containers = [
        {
          name               = "usac-credits"
          partition_key_path = "/vendor_name"
        }
      ]
    }
  }
}
