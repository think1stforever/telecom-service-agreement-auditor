# Snowflake Role Hierarchy & Schema Grants Reference

> **Standards Basis:** [Snowflake Role Management Standard](../standards/snowflake_role_management_standards.md)  
> **Database Naming:** `TELECOM_AUDIT_DB_{DEV,STAGE,PROD}`  
> **CI/CD Automation:** [deploy_snowflake_schema.yml](../../.github/workflows/deploy_snowflake_schema.yml)  
> **DDL & Migrations:** [005_roles_and_grants.sql](../../db/schema/005_roles_and_grants.sql), [V1.0.6__sibling_schema_grants.sql](../../db/migrations/V1.0.6__sibling_schema_grants.sql), [V1.0.25__historical_runtime_etl_grants.sql](../../db/migrations/V1.0.25__historical_runtime_etl_grants.sql), [dev_schema_create_role.sql](../../db/admin/role_management/dev_schema_create_role.sql)

---

## 1. Access Control Architecture

All Snowflake authorization follows the four-layer Role-Based Access Control (RBAC) chain mandated by the [Snowflake Role Management Standard](../standards/snowflake_role_management_standards.md):

```text
Service Principal / User
  -> Functional Role (FR)           # TELECOM_AUDIT_{ENV}_{ADMIN,ETL}_ROLE, RO/W/ADMIN_TELECOM_AUDIT_DB_{ENV}
    -> Database Role (DBR)          # TELECOM_AUDIT_DBR_{ADMIN,W,RO,SCHEMA_CREATE}
      -> Schema / Table / Proc Grants
```

**Core Principle:** Object privileges are granted exclusively to Database Roles (DBRs), and DBRs are rolled up to environment-scoped Functional Roles (FRs). Direct object grants to users or cross-environment role sharing are prohibited.

---

## 2. Environment Functional Roles & CI/CD Bindings

Every environment (`dev`, `stage`, `prod`) uses an isolated database, administrative DDL role, and runtime ETL role configured in [deploy_snowflake_schema.yml](../../.github/workflows/deploy_snowflake_schema.yml):

| Environment | Database | DDL Admin Role (`ddl_role`) | Runtime ETL Role (`etl_role`) | Warehouses |
|---|---|---|---|---|
| **dev** | `TELECOM_AUDIT_DB_DEV` | `TELECOM_AUDIT_DEV_ADMIN_ROLE` | `TELECOM_AUDIT_DEV_ETL_ROLE` | `TELECOM_AUDIT_WH_S`, `TELECOM_AUDIT_WH_M` |
| **stage** | `TELECOM_AUDIT_DB_STAGE` | `TELECOM_AUDIT_STAGE_ADMIN_ROLE` | `TELECOM_AUDIT_STAGE_ETL_ROLE` | `TELECOM_AUDIT_WH_S`, `TELECOM_AUDIT_WH_M` |
| **prod** | `TELECOM_AUDIT_DB_PROD` | `TELECOM_AUDIT_PROD_ADMIN_ROLE` | `TELECOM_AUDIT_PROD_ETL_ROLE` | `TELECOM_AUDIT_WH_S`, `TELECOM_AUDIT_WH_M` |

- **Azure Function App Runtime (`etl_role`):** Connects via RSA key-pair authentication (`SNOWFLAKE_USER` / `SNOWFLAKE_PRIVATE_KEY` in Key Vault) using `TELECOM_AUDIT_{ENV}_ETL_ROLE`.
- **Schemachange CI/CD Runner (`ddl_role`):** Executes versioned (`V*`) and repeatable (`R*`) migrations using `TELECOM_AUDIT_{ENV}_ADMIN_ROLE`.
- **Warehouse Sizing:** `TELECOM_AUDIT_WH_S` serves Function App ingestion, HTTP lookups, and scheduled stream tasks (`INVOICES_REF_ANOMALY_TASK`); `TELECOM_AUDIT_WH_M` serves multi-table Snowpark comparison, Cortex LLM reasoning, and Cortex Analyst queries.

---

## 3. Database Role Inheritance Chain

Inside each `TELECOM_AUDIT_DB_{ENV}` database, privileges compose hierarchically:

```text
TELECOM_AUDIT_DBR_ADMIN
  ├── TELECOM_AUDIT_DBR_W
  │     └── TELECOM_AUDIT_DBR_RO
  └── TELECOM_AUDIT_DBR_SCHEMA_CREATE
```

| Database Role | Intended Consumers | Privilege Scope |
|---|---|---|
| `TELECOM_AUDIT_DBR_RO` | BI dashboards, Cortex Analyst, Streamlit Anomaly Explorer, read-only engineers | `USAGE` on database & schemas; `SELECT` on all tables and canonical views; `USAGE` on Snowpark procedures |
| `TELECOM_AUDIT_DBR_W` | Runtime ETL pipelines (inherits `DBR_RO`) | DML (`INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`) across working tables, `READ`/`WRITE` on internal stages, `OPERATE`/`MONITOR` on pipes, `CREATE TEMPORARY TABLE` |
| `TELECOM_AUDIT_DBR_ADMIN` | Schemachange DDL deployments & schema owners (inherits `DBR_W` + `DBR_RO`) | `OWNERSHIP` / `ALL` on schemas, tables, views, stages, file formats, and stored procedures |
| `TELECOM_AUDIT_DBR_SCHEMA_CREATE` | Controlled schema expansion ([dev_schema_create_role.sql](../../db/admin/role_management/dev_schema_create_role.sql)) | `USAGE` + `CREATE SCHEMA` on database (no data-plane grants) |

---

## 4. Schema-by-Schema Grant Matrix

All four domain-bounded schemas ([ADR-001](../adr/ADR-001-domain-bounded-snowflake-schema-topology.md)) reuse the shared DBR hierarchy:

| Schema | `DBR_RO` | `DBR_W` | `DBR_ADMIN` | Migration / DDL Source |
|---|---|---|---|---|
| `SERVICE_AGREEMENTS` | `SELECT` on all tables (`CONTRACTS`, `SA_*`, `INVOICES_REF`, `ANOMALIES`, `SA_RULE_CONFIG`, `DATA_QUALITY_EXCEPTION`, `SA_TELEMETRY_OBSERVATION`, `*_HISTORY`, `SA_HIST_*`), canonical views (`V_CIRCUIT_*`, `V_INVOICE_LINE`), and `USAGE` on procedures | `INSERT`/`UPDATE`/`DELETE` on operational tables, `INSERT` on `*_HISTORY` shadow tables, `READ`/`WRITE` on stages, `OPERATE` on `INVOICES_REF_ANOMALY_TASK` (via `etl_role`) | `ALL` / `OWNERSHIP` on schema, tables, views, procedures, and tasks | [005_roles_and_grants.sql](../../db/schema/005_roles_and_grants.sql), `V1.0.2`, `V1.0.25`, `V1.0.61` |
| `VENDOR_INVENTORY` | `SELECT` on `SERVICE_INVENTORY`, `SOF_CIRCUIT_INVENTORY_XREF` | `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE` on inventory tables | `ALL` on schema and tables | [V1.0.6__sibling_schema_grants.sql](../../db/migrations/V1.0.6__sibling_schema_grants.sql) |
| `INVOICE_EXTRACT_SCHEMA` | `SELECT` on `LLM_INVOICE_EXTRACT`, `LLM_INVOICE_LINE` | `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE` on extract tables | `ALL` on schema and tables | [V1.0.6__sibling_schema_grants.sql](../../db/migrations/V1.0.6__sibling_schema_grants.sql) |
| `USAC_RHC_SCHEMA` | `SELECT` on `USAC_FRN`, `USAC_HCP`, `USAC_CREDIT` | **DML-only** (`INSERT`, `UPDATE`, `DELETE`, `TRUNCATE` — intentionally excludes `SELECT` so ingestion writers remain write-isolated while reads flow through `DBR_RO`) | `ALL` on schema and tables | [V1.0.6__sibling_schema_grants.sql](../../db/migrations/V1.0.6__sibling_schema_grants.sql) |

> **Explicit Grants on New Migrations:** `GRANT ... ON FUTURE TABLES` requires account-level `MANAGE GRANTS` held by `SECURITYADMIN`. Because schemachange executes as `TELECOM_AUDIT_{ENV}_ADMIN_ROLE`, every migration that adds a table or view (such as `V1.0.61` or `R__canonical_circuit_views.sql`) includes explicit DBR `GRANT` statements inline alongside `CREATE TABLE` / `CREATE VIEW`.

---

## 5. Task & Stream Privileges (`ADR-002`)

Scheduled execution of `INVOICES_REF_ANOMALY_TASK` requires:
1. **`EXECUTE TASK ON ACCOUNT`** granted to the task owner role (`TELECOM_AUDIT_{ENV}_ADMIN_ROLE` / `ddl_role`).
2. **`GRANT OPERATE ON TASK INVOICES_REF_ANOMALY_TASK TO ROLE {{ etl_role }}`** (`V1.0.2`, `V1.0.9`, `V1.0.12`), allowing operational pipelines to suspend or resume the task cleanly without holding DDL ownership.
3. **`GRANT USAGE ON WAREHOUSE TELECOM_AUDIT_WH_S`** for both `ddl_role` and `etl_role`.

---

## 6. Verification Checklist

Run these read-only queries under the target environment role to validate grants after provisioning or migration:

```sql
USE ROLE TELECOM_AUDIT_DEV_ADMIN_ROLE;
USE DATABASE TELECOM_AUDIT_DB_DEV;

SHOW DATABASE ROLES IN DATABASE TELECOM_AUDIT_DB_DEV;
SHOW GRANTS TO DATABASE ROLE TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_RO;
SHOW GRANTS TO DATABASE ROLE TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_W;
SHOW GRANTS ON TASK TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.INVOICES_REF_ANOMALY_TASK;
```
