# Snowflake Data Ingestion — Meridian Health Telecom Ops Telecom Vendor Data

This document describes the Snowflake ingestion architecture for telecom vendor circuit inventory and service order form (SOF) data within the Meridian Health Telecom Ops platform.

## Database and Schema Overview

| Database | Schema | Purpose |
|----------|--------|---------|
| TELECOM_AUDIT_DB_DEV | VENDOR_INVENTORY | Vendor circuit inventory tables and CSV loading stage |
| TELECOM_AUDIT_DB_DEV | SERVICE_ORDER_FORMS | Service order form (SOF) order and circuit tables with SOF stage |
| TELECOM_AUDIT_DB_DEV | DEV | Reserved for development work (currently empty) |

## Role Model and Connection

The database uses a hierarchical role chain:

```
TELECOM_AUDIT_DBR_ADMIN → TELECOM_AUDIT_DBR_W → TELECOM_AUDIT_DBR_RO → TELECOM_AUDIT_DEV_ENG_ROLE
```

**Critical:** Snowsight sessions default to the PUBLIC role, which has no grants on this database. Always set the active role before any DDL or DML operations:

```sql
USE ROLE TELECOM_AUDIT_DEV_ENG_ROLE;
```

Connection: <orgname>-<account> Snowflake account.

## Stage and Encryption Standards

> **⚠️ ENCRYPTION REQUIREMENT**
>
> ALL internal stages in this database MUST use server-side encryption:
>
> ```sql
> ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')
> ```
>
> **NEVER** use `SNOWFLAKE_FULL` (client-side encryption) for any stage.

### Verifying Stage Encryption

Run `SHOW STAGES IN SCHEMA <schema_name>` and check the `encryption_type` column:

| encryption_type | has_encryption_key | Meaning |
|-----------------|-------------------|---------|
| INTERNAL NO CSE | N | ✅ Correct — server-side encryption (SSE) |
| INTERNAL | Y | ❌ Wrong — client-side encryption (FULL) |

"INTERNAL NO CSE" means "internal stage, no client-side encryption" — this is the correct and expected state for SSE stages.

### Current Stages

| Schema | Stage Name | File Format | Encryption |
|--------|-----------|-------------|------------|
| VENDOR_INVENTORY | VENDOR_CSV_STAGE | CSV_FORMAT | SNOWFLAKE_SSE |
| SERVICE_ORDER_FORMS | SOF_CSV_STAGE | CSV_FORMAT | SNOWFLAKE_SSE |

### File Format

The shared CSV file format (`VENDOR_INVENTORY.CSV_FORMAT`):

- TYPE = CSV
- FIELD_OPTIONALLY_ENCLOSED_BY = '"'
- SKIP_HEADER = 1
- TRIM_SPACE = TRUE
- NULL_IF = ('', 'NULL')

## Loading Patterns

### Pattern 1: CSV via PUT + COPY INTO

For structured inventory exports from vendor portals:

```sql
USE ROLE TELECOM_AUDIT_DEV_ENG_ROLE;

PUT file://C:/path/to/inventory.csv @VENDOR_INVENTORY.VENDOR_CSV_STAGE
    AUTO_COMPRESS = TRUE
    OVERWRITE = TRUE;

COPY INTO VENDOR_INVENTORY.<TABLE_NAME>
FROM @VENDOR_INVENTORY.VENDOR_CSV_STAGE/<filename>.csv.gz
FILE_FORMAT = (FORMAT_NAME = 'VENDOR_INVENTORY.CSV_FORMAT')
ON_ERROR = 'ABORT_STATEMENT';
```

**Re-loading tip:** Snowflake tracks loaded files. To reload the same file, add `FORCE = TRUE` to the COPY INTO statement.

### Pattern 2: PDF Extraction via Python → SQL

For service order forms (SOFs) delivered as PDFs:

1. Extract data using Python with pdfplumber
2. Generate INSERT statements for SOF_ORDER and SOF_CIRCUIT tables
3. Execute via Snowflake CLI (`snow sql -f <file.sql>`) or direct SQL client

Tool reference: `snow sql -f <file.sql> --connection <connection-name>`

## Adding a New Vendor

Checklist for onboarding a new telecom vendor:

1. **Create inventory table** in VENDOR_INVENTORY schema
   - Include standard columns: VENDOR, RECORD_SOURCE, LOADED_AT
   - Define appropriate primary key (typically SERVICE_ID or CIRCUIT_ID)

2. **Create SOF tables** if vendor provides SOFs
   - SOF_ORDER: one row per service order
   - SOF_CIRCUIT: one row per circuit line item, FK to SO_NUMBER

3. **Verify stage exists** or create one if needed
   - Use existing VENDOR_CSV_STAGE for inventory CSVs
   - Use existing SOF_CSV_STAGE for SOF-related loads
   - If creating a new stage: **ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')** — mandatory

4. **Size VARCHAR columns generously**
   - Account numbers, BTNs, and address fields can be longer than expected
   - Start with VARCHAR(200) for account identifiers, VARCHAR(500) for addresses

5. **Document in setup log**
   - Record table DDL, data load counts, and any issues resolved

## Troubleshooting

### Data Preview Shows Empty in Snowsight

**Symptom:** Tables appear empty in the Snowsight data preview even after successful COPY INTO.

**Cause:** Session role defaults to PUBLIC, which has no SELECT grants.

**Fix:** Click your user icon in Snowsight → Switch Role → TELECOM_AUDIT_DEV_ENG_ROLE, then refresh.

### COPY INTO Says "Copy executed with 0 files processed"

**Symptom:** COPY INTO completes but reports zero files, even though the file exists in the stage.

**Cause:** Snowflake's load history tracks files by name. If the file was previously loaded, it skips it.

**Fix:** Add `FORCE = TRUE` to reload, or use a unique filename per load.

### Column Truncation Errors

**Symptom:** COPY INTO fails with string truncation errors.

**Cause:** VARCHAR column too small for actual data values.

**Fix:** ALTER TABLE to increase column size, then reload with FORCE = TRUE.
