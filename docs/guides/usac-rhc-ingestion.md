# USAC Rural Health Care (RHC) Reimbursement Ingestion & Audit Guide

> **Target Schema:** `TELECOM_AUDIT_DB_{ENV}.USAC_RHC_SCHEMA` (`USAC_FRN`, `USAC_HCP`, `USAC_CREDIT`)  
> **Ingestion Pipeline:** [ingest_usac.py](../../apps/function-app/src/functions/ingest_usac.py) → [bridge_usac.py](../../apps/function-app/src/functions/bridge_usac.py) ([usac.py](../../apps/function-app/src/functions/usac.py))  
> **DDL & Migrations:** [010_usac_rhc_schema.sql](../../db/schema/010_usac_rhc_schema.sql), [V1.0.5__usac_rhc_schema_and_tables.sql](../../db/migrations/V1.0.5__usac_rhc_schema_and_tables.sql), [V1.0.6__sibling_schema_grants.sql](../../db/migrations/V1.0.6__sibling_schema_grants.sql)  
> **Reimbursement Audit Rules:** [four_way_rules.py](../../db/snowpark/procedures/four_way_rules.py) (`detect_usac_reimbursement_anomalies`)

---

## 1. Overview

The federal Rural Health Care (RHC) program administered by the [Universal Service Administrative Company (USAC)](https://www.usac.org/) subsidizes eligible telecommunications and broadband circuits across rural and urban healthcare facilities. Health systems file Funding Request Numbers (FRNs) per Health Care Provider (HCP) site and receive credit disbursements reflected in periodic USAC credit reports (`.csv`, `.xlsx`, or `.xlsm`).

This pipeline ingests those USAC credit datasets into `USAC_RHC_SCHEMA`, mirrors operational credit documents to Azure Cosmos DB (`usac-credits` container), and feeds cross-schema reimbursement anomaly detection inside Snowflake.

---

## 2. End-to-End Ingestion Pipeline

```mermaid
flowchart LR
    BLOB["Azure Blob Drop<br/>%USAC_CONTAINER%/incoming/{name}<br/>(.csv / .xlsx / .xlsm)"] --> ING["sa_sub_ingest_usac<br/>emit IngestUSAC event"]
    ING --> EH["Event Hub<br/>eh-sa-usac"]
    EH --> BR["sa_sub_bridge_usac<br/>parse, normalize, SHA-256 hash"]
    BR --> SF[("Snowflake USAC_RHC_SCHEMA<br/>USAC_FRN · USAC_HCP · USAC_CREDIT")]
    BR --> COS[("Cosmos DB<br/>usac-credits container")]
    BR -->|success| PROC["Blob processed/<br/>{timestamp}_{filename}"]
    BR -->|invalid/error| DLQ["SA DLQ Event Hub<br/>sa-dlq"]
```

### Runtime Behavior
1. **Trigger (`sa_sub_ingest_usac`):** Watches `%USAC_CONTAINER%/incoming/{name}` (default container `sa-usac`) for `.csv`, `.xlsx`, or `.xlsm` uploads and publishes an `IngestUSAC` payload matching [ingest_usac_event.json](../../apps/function-app/src/functions/schemas/ingest_usac_event.json).
2. **Validation & SSRF Guard (`sa_sub_bridge_usac`):** Verifies HTTPS scheme, configured `BLOB_ACCOUNT_NAME`, and `{USAC_CONTAINER}/incoming/` prefix before downloading blob bytes. Malformed events or schema violations route directly to `send_to_dlq`.
3. **Normalization (`usac.py`):**
   - Strips currency symbols/commas into `Decimal` (`credit_amount` defaults safely to `Decimal("0")` if blank to honor `NOT NULL`).
   - Parses dates (`%m/%d/%Y`, `%Y-%m-%d`, `%m/%d/%y`) to ISO `YYYY-MM-DD`.
   - Extracts numeric bandwidth speeds (`upload_speed`, `download_speed`) and integer `frn_seq`.
   - Computes a deterministic SHA-256 `source_row_hash` across canonical sorted columns (`compute_row_hash`).
4. **Transactional Snowflake Upsert:** Writes dimension tables first (`USAC_FRN` on `frn_number`, `USAC_HCP` on `hcp_no`), then executes an insert-if-unseen `MERGE INTO USAC_CREDIT` keyed on `source_row_hash`.
5. **Cosmos DB Mirror & Archive:** Upserts credit documents into `usac-credits` (partition key `vendor_name`, document ID `source_row_hash`) and moves the source blob to `processed/{UTC_TIMESTAMP}_{filename}`.

---

## 3. Source-to-Schema Column Mapping

Mapping implemented in `_COLUMN_MAP` ([usac.py](../../apps/function-app/src/functions/usac.py)) and [V1.0.5__usac_rhc_schema_and_tables.sql](../../db/migrations/V1.0.5__usac_rhc_schema_and_tables.sql):

| Source Column | Target Table(s) | Target Column | Normalization / Transform |
|---|---|---|---|
| `FRN` | `USAC_FRN`, `USAC_CREDIT` | `frn_number` | Trimmed string; primary key of `USAC_FRN` |
| `FRN ID` | `USAC_CREDIT` | `frn_seq` | Integer (`parse_integer`) |
| `HCP NO.` | `USAC_HCP`, `USAC_CREDIT` | `hcp_no` | Trimmed string; primary key of `USAC_HCP` |
| `HCP Name` | `USAC_HCP` | `hcp_name` | First non-empty site name per `hcp_no` |
| `HCP Address` | `USAC_HCP` | `hcp_address_raw` | Raw site street address |
| `New Circuit Status` | `USAC_CREDIT` | `new_circuit_status` | Passthrough (`Active`, `Active Urban`, `Disconnected`, `Changed`) |
| `Credit Type` | `USAC_CREDIT` | `credit_type` | Passthrough |
| `Credit Amount` | `USAC_CREDIT` | `credit_amount` | Currency stripped to `NUMBER(14,4)` |
| `Check or Invoice Date` | `USAC_CREDIT` | `check_or_invoice_date` | Parsed `DATE` (ISO `YYYY-MM-DD`) |
| `Credit Comment` | `USAC_CREDIT` | `credit_comment` | Passthrough |
| `Estimate` | `USAC_CREDIT` | `estimate` | Trimmed string |
| `Related Circuit` | `USAC_CREDIT` | `related_circuit` | Normalized empty-to-`NULL` (join key to billing/SOFs) |
| `Related FA` | `USAC_CREDIT` | `related_fa` | Normalized empty-to-`NULL` |
| `FA Date` | `USAC_CREDIT` | `fa_date` | Parsed `DATE` |
| `Carrier` | `USAC_CREDIT` | `carrier_name` | Trimmed string (duplicate `Circuit - Carrier Name` skipped) |
| `Circuit - ACCOUNT NUMBER` | `USAC_CREDIT` | `circuit_account_number` | Clustering key (`CLUSTER BY (circuit_account_number)`) |
| `Circuit - OLD ACCOUNT NUMBER` | `USAC_CREDIT` | `circuit_old_account_number` | Passthrough |
| `Circuit - SUB-ACCOUNT` | `USAC_CREDIT` | `circuit_sub_account` | Passthrough |
| `Circuit - New Expense Type` | `USAC_CREDIT` | `circuit_new_expense_type` | Passthrough (duplicate `Expense Type` skipped) |
| `CIRCUIT DESCRIPTION` | `USAC_CREDIT` | `circuit_description` | Passthrough |
| `CIRCUIT NUMBER` | `USAC_CREDIT` | `circuit_number` | Passthrough |
| `Upload Speed` / `Upload Unit` | `USAC_CREDIT` | `upload_speed`, `upload_unit` | `Decimal` / string unit |
| `Download Speed` / `Download Unit` | `USAC_CREDIT` | `download_speed`, `download_unit` | `Decimal` / string unit |
| `Filing CO INV #` | `USAC_FRN`, `USAC_CREDIT` | `filing_co_inv_number` | Passthrough |
| `SC INV #` | `USAC_FRN`, `USAC_CREDIT` | `sc_inv_number` | Passthrough |
| _(derived)_ | `USAC_CREDIT` | `source_row_hash` | SHA-256 over canonical sorted row fields |
| _(derived)_ | `USAC_FRN`, `USAC_CREDIT` | `source_file`, `source_fy` | Filename + leading 4-digit year (`derive_source_fy`) |

### Idempotency Guarantee
`USAC_CREDIT` uses `source_row_hash` as its merge deduplication key. Re-ingesting the exact same credit file produces zero duplicate inserts. Re-ingesting a corrected file where a credit amount or status changed generates a distinct hash and appends an immutable audit row.

---

## 4. Reimbursement Anomaly Rules (`four_way_rules.py`)

Cross-schema reconciliation joins `SERVICE_AGREEMENTS.SA_INVOICE_CHARGE` and `INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE` against `USAC_RHC_SCHEMA.{USAC_CREDIT, USAC_HCP, USAC_FRN}` via normalized `CIRCUIT_ID` (`related_circuit` / `circuit_number` / `service_id`). Implemented in `detect_usac_reimbursement_anomalies` ([four_way_rules.py](../../db/snowpark/procedures/four_way_rules.py)) and documented in [ADR-005](../adr/ADR-005-four-way-reconciliation-usac-and-telemetry-integration.md):

| Rule (`anomaly_type`) | Trigger Condition | Business / Financial Risk |
|---|---|---|
| `REIMBURSEMENT_GAP` | Billed charge for an FRN-eligible or RHC-enrolled circuit has no corresponding `USAC_CREDIT` disbursement | Unclaimed federal subsidy; direct healthcare telecom spend leakage |
| `DOUBLE_REIMBURSEMENT` | Same normalized circuit and service period maps to multiple distinct `USAC_CREDIT` disbursements | USAC compliance exposure and audit clawback risk |
| `CREDIT_VS_INVOICE_MISMATCH` | Posted `credit_amount` diverges from `invoiced_amount * expected_discount_pct` beyond tolerance | Short-credited or over-credited RHC reimbursement |
| `ORPHAN_CREDIT` | `USAC_CREDIT` posted with no matching billed line in `SA_INVOICE_CHARGE` | Unattributed carrier credit or missing invoice lineage |

Additionally, `detect_disconnected_still_billed` cross-references disconnected facility/circuit states (including `USAC_HCP.rural_status = 'Disconnected'` / inventory status) with active invoice charges so disconnected clinics stop accruing carrier fees and federal credit mismatches.

---

## 5. Operational Verification & Security Boundaries

### Least-Privilege Role Split (`V1.0.6`)
Per [snowflake_role_management_standards.md](../standards/snowflake_role_management_standards.md) and [Snowflake Role Hierarchy](./snowflake-role-hierarchy.md):
- `TELECOM_AUDIT_DBR_W` holds `INSERT, UPDATE, DELETE, TRUNCATE` on `USAC_RHC_SCHEMA` tables (write-only for the ingestion bridge).
- `TELECOM_AUDIT_DBR_RO` holds `SELECT` on `USAC_RHC_SCHEMA` tables (read access for Snowpark anomaly procedures, analysts, and Cortex Analyst).

### Verification SQL

```sql
USE DATABASE TELECOM_AUDIT_DB_DEV;

SELECT COUNT(*) AS frn_count FROM USAC_RHC_SCHEMA.USAC_FRN;
SELECT COUNT(*) AS hcp_count FROM USAC_RHC_SCHEMA.USAC_HCP;
SELECT source_fy, COUNT(*) AS credit_rows, SUM(credit_amount) AS total_credits
FROM USAC_RHC_SCHEMA.USAC_CREDIT
GROUP BY source_fy
ORDER BY source_fy DESC;
```
