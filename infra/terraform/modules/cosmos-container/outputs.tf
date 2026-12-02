output "database_ids" {
  description = "Map of Cosmos DB SQL database names to resource IDs."
  value       = { for k, db in azurerm_cosmosdb_sql_database.this : k => db.id }
}

output "container_ids" {
  description = "Map of database/container keys to Cosmos DB SQL container resource IDs."
  value       = { for k, c in azurerm_cosmosdb_sql_container.this : k => c.id }
}
