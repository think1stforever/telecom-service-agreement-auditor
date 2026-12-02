# Apex Fiber Snowflake Setup Log

**Date:** June 11, 2026  
**Database:** TELECOM_AUDIT_DB_DEV  
**Connection:** <orgname>-<account>

## Summary

Initial setup of Apex Fiber telecom vendor data ingestion into Snowflake, including circuit inventory and service order form (SOF) data.

## Schemas Created

| Schema | Purpose |
|--------|---------|
| VENDOR_INVENTORY | Vendor circuit inventory tables, CSV stage |
| SERVICE_ORDER_FORMS | SOF order and circuit tables, SOF stage |
| DEV | Reserved (empty) |

## Tables Created

### VENDOR_INVENTORY.APEX_FIBER_CIRCUIT_INVENTORY

Primary key: SERVICE_ID  
Rows loaded: 164

| Column | Type |
|--------|------|
| SERVICE_ID | VARCHAR (PK) |
| ACCOUNT | VARCHAR(200) |
| SUB_ACCOUNT | VARCHAR(200) |
| BTN | VARCHAR(100) |
| BILLING_SYSTEM | VARCHAR |
| SERVICE_TYPE | VARCHAR |
| SERVICE_CATEGORY | VARCHAR |
| SERVICE_SPEED_MBPS | NUMBER |
| MRC | NUMBER |
| NRC | NUMBER |
| INSTALL_DATE | DATE |
| DISCONNECT_DATE | DATE |
| A_LOCATION_ADDRESS | VARCHAR |
| A_LOCATION_CITY | VARCHAR |
| A_LOCATION_STATE | VARCHAR |
| A_LOCATION_ZIP | VARCHAR |
| Z_LOCATION_ADDRESS | VARCHAR |
| Z_LOCATION_CITY | VARCHAR |
| Z_LOCATION_STATE | VARCHAR |
| Z_LOCATION_ZIP | VARCHAR |
| VENDOR | VARCHAR |
| RECORD_SOURCE | VARCHAR |
| LOADED_AT | TIMESTAMP_NTZ |

### SERVICE_ORDER_FORMS.SOF_ORDER

Primary key: SO_NUMBER  
Rows loaded: 2

| Column | Type |
|--------|------|
| SO_NUMBER | VARCHAR (PK) |
| ORDER_TYPE | VARCHAR |
| DOCUSIGN_ENVELOPE_ID | VARCHAR |
| FORM_TEMPLATE_VERSION | VARCHAR |
| EXECUTED_DATE | DATE |
| CUSTOMER_NAME | VARCHAR |
| TOTAL_MRC | NUMBER |
| TOTAL_NRC | NUMBER |
| HAS_EXHIBIT_A | BOOLEAN |
| VENDOR | VARCHAR |
| RECORD_SOURCE | VARCHAR |
| (+ 22 additional columns) | |

### SERVICE_ORDER_FORMS.SOF_CIRCUIT

Primary key: AUTOINCREMENT ID  
Foreign key: SO_NUMBER → SOF_ORDER  
Rows loaded: 60 (23 EVPL + 37 DIA)

| Column | Type | Notes |
|--------|------|-------|
| ID | NUMBER (PK, AUTOINCREMENT) | |
| SO_NUMBER | VARCHAR (FK) | |
| CIRCUIT_SLOT | NUMBER | Line item position on SOF |
| PRODUCT_TYPE | VARCHAR | EVPL or DIA |
| BANDWIDTH_RAW | VARCHAR | Original bandwidth string |
| MRC | NUMBER | |
| NRC | NUMBER | |
| LOC_A_ADDRESS | VARCHAR | |
| LOC_Z_ADDRESS | VARCHAR | |
| COS_STANDARD_BW | VARCHAR | Nullable — DIA circuits have NULL |
| COS_STANDARD_MRC | NUMBER | Nullable |
| COS_BIZPRIORITY_BW | VARCHAR | Nullable |
| COS_BIZPRIORITY_MRC | NUMBER | Nullable |
| COS_BIZCRITICAL_BW | VARCHAR | Nullable |
| COS_BIZCRITICAL_MRC | NUMBER | Nullable |
| COS_MISSIONCRITICAL_BW | VARCHAR | Nullable |
| COS_MISSIONCRITICAL_MRC | NUMBER | Nullable |
| RECORD_SOURCE | VARCHAR | |
| (+ 12 additional columns) | | |

**Design note:** Class of Service (CoS) columns are intentionally nullable. DIA circuits do not have CoS tiers; EVPL circuits populate CoS tier bandwidth and MRC values per tier.

## Stages Created

> **⚠️ STAGE ENCRYPTION RULE — MANDATORY**
>
> ALL Snowflake internal stages MUST use server-side encryption:
>
> ```sql
> ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')
> ```
>
> **NEVER use SNOWFLAKE_FULL** (client-side encryption).
>
> In `SHOW STAGES` output, correct SSE stages display:
> - `encryption_type` = INTERNAL NO CSE
> - `has_encryption_key` = N
>
> This was corrected during setup — see Issues Resolved below.

| Schema | Stage | File Format | Encryption Type |
|--------|-------|-------------|-----------------|
| VENDOR_INVENTORY | VENDOR_CSV_STAGE | CSV_FORMAT | SNOWFLAKE_SSE |
| SERVICE_ORDER_FORMS | SOF_CSV_STAGE | CSV_FORMAT | SNOWFLAKE_SSE |

## File Format

VENDOR_INVENTORY.CSV_FORMAT:

| Setting | Value |
|---------|-------|
| TYPE | CSV |
| FIELD_OPTIONALLY_ENCLOSED_BY | '"' |
| SKIP_HEADER | 1 |
| TRIM_SPACE | TRUE |
| NULL_IF | ('', 'NULL') |

## Data Loaded

### Circuit Inventory

| Source | Table | Rows |
|--------|-------|------|
| Apex Fiber inventory CSV | APEX_FIBER_CIRCUIT_INVENTORY | 164 |

Loaded via PUT + COPY INTO pattern.

### Service Order Forms

Extracted via Python pdfplumber, loaded via SQL INSERT statements.

| SO Number | Template Version | Pages | DIA Circuits | EVPL Circuits |
|-----------|-----------------|-------|--------------|---------------|
| 2025-10001 | V21 | 11 | 24 | 23 |
| 2025-10004 | V22.1 | 3 | 14 | 0 |
| **Total** | | | **38** | **23** |

SOF_ORDER rows: 2  
SOF_CIRCUIT rows: 60

## Tools Used

| Tool | Purpose |
|------|---------|
| Snowflake CLI | SQL execution via `snow sql -f <file.sql> --connection <connection-name>` |
| Python + pdfplumber | PDF extraction for SOF documents |
| PUT + COPY INTO | CSV loading to Snowflake stages |

## Issues Resolved

### 1. Column Truncation on ACCOUNT and BTN

**Problem:** COPY INTO failed with string truncation; original column sizes too small.

**Original:** ACCOUNT VARCHAR(30), BTN VARCHAR(30)

**Fix:**
```sql
ALTER TABLE VENDOR_INVENTORY.APEX_FIBER_CIRCUIT_INVENTORY
    MODIFY COLUMN ACCOUNT VARCHAR(200),
    MODIFY COLUMN SUB_ACCOUNT VARCHAR(200),
    MODIFY COLUMN BTN VARCHAR(100);
```

### 2. COPY INTO Would Not Re-run

**Problem:** After fixing columns, COPY INTO reported "0 files processed" because Snowflake tracks load history by filename.

**Fix:** Add `FORCE = TRUE` to the COPY INTO statement to bypass load history.

### 3. Data Preview Empty in Snowsight

**Problem:** Tables appeared empty in Snowsight data preview despite successful loads.

**Cause:** Snowsight session defaulted to PUBLIC role, which has no grants.

**Fix:** Switch to TELECOM_AUDIT_DEV_ENG_ROLE role in Snowsight (user icon → Switch Role).

### 4. CoS Columns Null on EVPL Circuits

**Problem:** Python extractor was not capturing CoS tier values for EVPL circuits.

**Cause:** PDF parsing pattern expected "MRC" label but actual label was "Total MRC".

**Fix:** Updated regex pattern from `r"^MRC\b"` to `r"^(?:Total\s+)?MRC\b"` to match both variants.

### 5. Stage Encryption Incorrect

**Problem:** Stages were originally created with SNOWFLAKE_FULL (client-side encryption).

**Fix:** Dropped and recreated stages with correct encryption:

```sql
DROP STAGE IF EXISTS VENDOR_INVENTORY.VENDOR_CSV_STAGE;
CREATE STAGE VENDOR_INVENTORY.VENDOR_CSV_STAGE
    FILE_FORMAT = VENDOR_INVENTORY.CSV_FORMAT
    ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE');

DROP STAGE IF EXISTS SERVICE_ORDER_FORMS.SOF_CSV_STAGE;
CREATE STAGE SERVICE_ORDER_FORMS.SOF_CSV_STAGE
    FILE_FORMAT = VENDOR_INVENTORY.CSV_FORMAT
    ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE');
```

Verified via `SHOW STAGES` — both now show `encryption_type = INTERNAL NO CSE`.

## Vendor Overlap Investigation Required

> **⚠️ ATTENTION**
>
> 206 Apex Fiber circuit IDs appeared verbatim in the CIRCUIT_ID column of the former Carrier B inventory table.
>
> The Carrier B table (VENDOR_INVENTORY.CARRIER_B_CIRCUIT_INVENTORY) was dropped on 2026-06-11 per business decision.
>
> **Before restoring any Carrier B data**, investigate whether Apex Fiber operates as a subcarrier or reseller for Carrier B circuits. This overlap may indicate:
> - Apex Fiber resells Carrier B infrastructure
> - Data quality issue in one or both vendor feeds
> - Circuit ID namespace collision
>
> Resolve this ambiguity before loading Carrier B inventory data.
