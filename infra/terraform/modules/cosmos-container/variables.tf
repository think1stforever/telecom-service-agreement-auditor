variable "resource_group_name" {
  description = "Resource group containing the Cosmos DB account."
  type        = string
}

variable "cosmosdb_account_name" {
  description = "Name of the existing Azure Cosmos DB SQL API account."
  type        = string
}

variable "databases" {
  description = "Map of Cosmos DB SQL databases and their containers to manage."
  type = map(object({
    containers = list(object({
      name               = string
      partition_key_path = string
    }))
  }))
}
