# Snowflake Telecom Data Ingestion Standard

This standard defines Snowflake stage, encryption, file-format, and bulk-loading requirements for healthcare telecom vendor circuit inventory, Service Order Form (SOF), invoice extract, and USAC Rural Health Care (RHC) datasets inside `TELECOM_AUDIT_DB_{DEV,STAGE,PROD}`.

---

## 1. Database and Schema Overview

| Database | Schema | Purpose |
|---|---|---|
| `TELECOM_AUDIT_DB_{ENV}` | `SERVICE_AGREEMENTS` | Canonical contracts, SOFs, invoices, charges, telemetry observations, rule config, governance exceptions, and anomalies |
| `TELECOM_AUDIT_DB_{ENV}` | `VENDOR_INVENTORY` | Carrier circuit inventory snapshots (`SERVICE_INVENTORY`) and SOF cross-references (`SOF_CIRCUIT_INVENTORY_XREF`) |
| `TELECOM_AUDIT_DB_{ENV}` | `USAC_RHC_SCHEMA` | USAC RHC funding requests (`USAC_FRN`), provider sites (`USAC_HCP`), and credits (`USAC_CREDIT`) |
| `TELECOM_AUDIT_DB_{ENV}` | `INVOICE_EXTRACT_SCHEMA` | LLM-extracted invoice headers (`LLM_INVOICE_EXTRACT`) and line items (`LLM_INVOICE_LINE`) |

---

## 2. Role Context and Connection

Sessions in Snowsight default to `PUBLIC`, which holds no privileges on `TELECOM_AUDIT_DB_{ENV}`. Always activate the target functional role before executing DDL or DML statements:

```sql
USE ROLE TELECOM_AUDIT_DEV_ADMIN_ROLE; -- or TELECOM_AUDIT_DEV_ETL_ROLE for DML/ingestion
USE DATABASE TELECOM_AUDIT_DB_DEV;
```

See [Snowflake Role Hierarchy](../guides/snowflake-role-hierarchy.md) and [Snowflake Role Management Standard](./snowflake_role_management_standards.md) for environment role bindings.

---

## 3. Stage and Encryption Standards

> [!CAUTION]
> **Mandatory Server-Side Encryption (`SNOWFLAKE_SSE`):**  
> Every Snowflake internal stage MUST declare server-side encryption:
> ```sql
> ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')
> ```
> Client-side encryption (`SNOWFLAKE_FULL`) is prohibited across all stages.

### Verifying Stage Encryption
Run `SHOW STAGES IN SCHEMA <schema_name>` and inspect `encryption_type` and `has_encryption_key`:

| `encryption_type` | `has_encryption_key` | Compliance |
|---|---|---|
| `INTERNAL NO CSE` | `N` | ✅ Compliant — server-side encryption (`SNOWFLAKE_SSE`) |
| `INTERNAL` | `Y` | ❌ Non-compliant — client-side encryption (`SNOWFLAKE_FULL`) |

### Provisioned Internal Stages (`db/schema/002_stages.sql`)

| Schema | Stage Name | Purpose | Encryption |
|---|---|---|---|
| `SERVICE_AGREEMENTS` | `SA_CONTRACT_STAGE` | Master Service Agreement JSON sidecars | `SNOWFLAKE_SSE` |
| `SERVICE_AGREEMENTS` | `SA_SERVICE_ORDER_STAGE` | Service Order Form JSON sidecars | `SNOWFLAKE_SSE` |
| `SERVICE_AGREEMENTS` | `SA_DOCUMENT_STAGE` | Document metadata JSON sidecars | `SNOWFLAKE_SSE` |

### Shared CSV Format Guidelines
- `TYPE = CSV`
- `FIELD_OPTIONALLY_ENCLOSED_BY = '"'`
- `SKIP_HEADER = 1`
- `TRIM_SPACE = TRUE`
- `NULL_IF = ('', 'NULL')`

---

## 4. Standard Loading Patterns

### Pattern 1: Automated Azure Event Hub -> Snowflake `MERGE` (Production Default)
- **Carrier Inventory:** `sa_sub_ingest_inventory` -> `eh-sa-inventory` -> `sa_sub_bridge_inventory` -> idempotent `MERGE INTO VENDOR_INVENTORY.SERVICE_INVENTORY` keyed on `(CIRCUIT_ID, SNAPSHOT_DATE)`.
- **USAC RHC Credits:** `sa_sub_ingest_usac` -> `eh-sa-usac` -> `sa_sub_bridge_usac` -> FK-ordered `MERGE` into `USAC_FRN`, `USAC_HCP`, and `USAC_CREDIT` keyed on SHA-256 `source_row_hash`.
- **SOF PDFs:** `sa_sub_ingest_contract` -> `sof_analysis` -> `bridge_sof` -> `MERGE INTO SA_SERVICE_ORDER` + `SA_ORDER_SERVICE` + deduplicated `SA_LOCATION`.

### Pattern 2: Stage `PUT` + `COPY INTO` (Manual Backfill / Bulk CSV)

```sql
USE ROLE TELECOM_AUDIT_DEV_ETL_ROLE;

PUT file://path/to/inventory.csv @VENDOR_INVENTORY.VENDOR_CSV_STAGE
    AUTO_COMPRESS = TRUE
    OVERWRITE = TRUE;

COPY INTO VENDOR_INVENTORY.SERVICE_INVENTORY
FROM @VENDOR_INVENTORY.VENDOR_CSV_STAGE/inventory.csv.gz
FILE_FORMAT = (FORMAT_NAME = 'VENDOR_INVENTORY.CSV_FORMAT')
ON_ERROR = 'ABORT_STATEMENT';
```

To reload a previously staged filename, specify `FORCE = TRUE` on `COPY INTO`.

---

## 5. New Carrier Onboarding Checklist

1. **Confirm Canonical Schema Alignment:** Map carrier CSV/PDF columns into existing canonical tables (`VENDOR_INVENTORY.SERVICE_INVENTORY`, `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`) rather than creating vendor-specific tables.
2. **Verify Stage Encryption:** Confirm any newly created stage specifies `ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')` via `SHOW STAGES`.
3. **Preserve Generous Identifier Widths:** Size carrier account numbers and service IDs at `VARCHAR(200)+` and addresses at `VARCHAR(500)+` to prevent string truncation during bulk loads.
4. **Apply Explicit Database Role Grants:** Add `TELECOM_AUDIT_DBR_RO`, `DBR_W`, and `DBR_ADMIN` grants inline in the schemachange migration (`db/migrations/`).
5. **Validate Normalization Keys:** Confirm `NORMALIZE_CIRCUIT_ID()` and `NORMALIZE_STREET_ADDR()` resolve the carrier's circuit and ship-to formats cleanly in `V_CIRCUIT_MASTER`.

---

## 6. Troubleshooting

- **Empty Data Previews in Snowsight:** Switch the active worksheet role from `PUBLIC` to `TELECOM_AUDIT_{ENV}_ADMIN_ROLE` or an authorized read role.
- **`COPY INTO` Reports 0 Files Processed:** Snowflake tracks loaded filenames in stage metadata; pass `FORCE = TRUE` or upload with a unique timestamped filename.
- **String Truncation Errors:** Widen the target `VARCHAR` column via a forward-only schemachange migration (`db/migrations/`) rather than mutating tables manually.
