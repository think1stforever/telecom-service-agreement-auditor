locals {
  containers = flatten([
    for db_name, db in var.databases : [
      for container in db.containers : {
        key                = "${db_name}/${container.name}"
        database_name      = db_name
        name               = container.name
        partition_key_path = container.partition_key_path
      }
    ]
  ])
}

data "azurerm_cosmosdb_account" "this" {
  name                = var.cosmosdb_account_name
  resource_group_name = var.resource_group_name
}

resource "azurerm_cosmosdb_sql_database" "this" {
  for_each = var.databases

  name                = each.key
  resource_group_name = var.resource_group_name
  account_name        = data.azurerm_cosmosdb_account.this.name
}

resource "azurerm_cosmosdb_sql_container" "this" {
  for_each = { for c in local.containers : c.key => c }

  name                = each.value.name
  resource_group_name = var.resource_group_name
  account_name        = data.azurerm_cosmosdb_account.this.name
  database_name       = azurerm_cosmosdb_sql_database.this[each.value.database_name].name
  partition_key_paths = [each.value.partition_key_path]
}
