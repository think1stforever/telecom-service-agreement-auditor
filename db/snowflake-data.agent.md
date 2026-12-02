---
name: "Snowflake Data Agent"
description: >
  Manages Snowflake data ingestion for telecom-service-agreement-auditor: vendor circuit inventory,
  service order forms (SOFs), DDL/DML execution via Snowflake CLI (snow sql), PDF extraction with pdfplumber.
---

# Snowflake Data Agent

## Environment

| Item | Value |
|------|-------|
| Database | `TELECOM_AUDIT_DB_DEV` |
| Connection | `<orgname>-<account>` |
| DDL/DML Role | `TELECOM_AUDIT_DEV_ENG_ROLE` |
| Snowflake CLI | `snow sql` (Snowflake CLI) |
| Python venv | `.venv\Scripts\python.exe` (pdfplumber installed) |

## Schemas

| Schema | Purpose | Stage |
|--------|---------|-------|
| `VENDOR_INVENTORY` | Vendor circuit inventory tables | `VENDOR_CSV_STAGE` |
| `SERVICE_ORDER_FORMS` | SOF order/circuit tables | `SOF_CSV_STAGE` |
| `SERVICE_AGREEMENTS` | Core contracts, SOFs, invoices, anomalies | `SA_CONTRACT_STAGE`, `SA_SERVICE_ORDER_STAGE`, `SA_DOCUMENT_STAGE` |

## Hard Rules

1. **Stage encryption**: `ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')` always. Never `SNOWFLAKE_FULL`. `INTERNAL NO CSE` in `SHOW STAGES` is expected.
2. **SQL execution**: Write SQL to file and execute via `snow sql -f <file.sql>`.
3. **Role**: First line of every SQL file: `USE ROLE TELECOM_AUDIT_DEV_ENG_ROLE;`
4. **CLI invocation**: `snow sql -f <file.sql> --connection <connection-name>`
5. **COPY INTO reruns**: Use `FORCE=TRUE` when re-running a previously attempted file.
6. **Column sizing**: Prefer `VARCHAR(200)` for account/name fields; validate against source data before DDL.
7. **Empty Snowsight preview**: Switch session role from `PUBLIC` to `TELECOM_AUDIT_DEV_ENG_ROLE`.

## New Vendor Process

1. Confirm CSV structure and column widths against source file.
2. Create DDL: schema (if new), file format, stage (`SNOWFLAKE_SSE`), table.
3. `PUT` file to stage.
4. `COPY INTO` table and verify row count matches source.
5. If PDF SOFs: run `pdfplumber` extractor, generate `INSERT` SQL, and execute.
6. Run row count + sample `SELECT` to validate.

## PDF Extraction

Use `.venv\Scripts\python.exe` with `pdfplumber`. Output SQL `INSERT` statements to a `.sql` file. Verify circuit-of-service rows and MRC/NRC totals before executing.

## Reference State (Initial Vendor Example)

| Table | Schema | Example Row Count | Key |
|-------|--------|-------------------|-----|
| `APEX_FIBER_CIRCUIT_INVENTORY` | `VENDOR_INVENTORY` | Sample inventory extract | PK `SERVICE_ID` |
| `SOF_ORDER` | `SERVICE_ORDER_FORMS` | Sample SOFs | PK `SO_NUMBER` |
| `SOF_CIRCUIT` | `SERVICE_ORDER_FORMS` | Sample circuits | FK `SO_NUMBER` |

## Documentation

- [docs/standards/snowflake_data_ingestion.md](../docs/standards/snowflake_data_ingestion.md) -- general ingestion overview
- [docs/VENDOR_ONBOARDING_EXAMPLE.md](../docs/VENDOR_ONBOARDING_EXAMPLE.md) -- Apex Fiber example onboarding log
