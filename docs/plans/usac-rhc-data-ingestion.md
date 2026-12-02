# USAC RHC Reimbursements — Data Ingestion Plan

**Source:** `Copy of FY2026 Credit Report.csv` (organization-internal, NOT committed to repo)
**Target schema:** `TELECOM_AUDIT_DB_DEV.USAC_RHC_SCHEMA`
**DDL:** [db/schema/010_usac_rhc_schema.sql](../../db/schema/010_usac_rhc_schema.sql)

---

## What this captures

USAC ([Universal Service Administrative Company](https://www.usac.org/)) administers the federal Rural Health Care (RHC) program. Meridian Health files Funding Requests (FRNs) per HCP per service and gets reimbursed for a portion of telecom expenses based on the rural/urban designation of each Health Care Provider site. The internal "Credit Report" CSV tracks the credit events that flow back from USAC.

This data is now in scope as **anomaly context** for `SERVICE_AGREEMENTS.ANOMALIES` — see [db/schema/010_usac_rhc_schema.sql](../../db/schema/010_usac_rhc_schema.sql) for the use-case list (REIMBURSEMENT_GAP, DOUBLE_REIMBURSEMENT, CREDIT_VS_INVOICE_MISMATCH, DISCONNECTED_BILLED, ORPHAN_CREDIT).

## CSV → table column mapping

| CSV column | Target table | Target column | Transform |
|---|---|---|---|
| Release Invoice | USAC_CREDIT | release_invoice | passthrough; lowercase 'yes'/'no' |
| Credit Type | USAC_CREDIT | credit_type | passthrough |
| Credit Amount | USAC_CREDIT | credit_amount | strip `$` and `,`; cast to NUMBER(14,4); reject NULL |
| Check or Invoice Date | USAC_CREDIT | check_or_invoice_date | parse as DATE; NULL allowed |
| Credit Comment | USAC_CREDIT | credit_comment | passthrough |
| Estimate | USAC_CREDIT | estimate | passthrough (USAC's "estimate ID", e.g. "10042") |
| Related Circuit | USAC_CREDIT | related_circuit | passthrough |
| Related FA | USAC_CREDIT | related_fa | passthrough |
| FA Date | USAC_CREDIT | fa_date | parse as DATE |
| FRN | USAC_FRN, USAC_CREDIT | frn_number | passthrough; key for USAC_FRN; FK on USAC_CREDIT |
| FRN ID | USAC_CREDIT | frn_seq | cast to INTEGER |
| HCP NO. | USAC_HCP, USAC_CREDIT | hcp_no | passthrough; key for USAC_HCP; FK on USAC_CREDIT |
| HCP Name | USAC_HCP | hcp_name | passthrough; takes the value of the FIRST credit row seen for that HCP_NO |
| HCP Address | USAC_HCP | hcp_address_raw | passthrough; same first-seen rule |
| New Circuit Status | USAC_HCP, USAC_CREDIT | rural_status, new_circuit_status | passthrough; HCP keeps the most recent value (`UPDATE`-on-conflict) |
| Carrier | USAC_CREDIT | carrier_name | passthrough; vendor normalization is **future work** |
| Circuit - ACCOUNT NUMBER | USAC_CREDIT | circuit_account_number | passthrough |
| Circuit - OLD ACCOUNT NUMBER | USAC_CREDIT | circuit_old_account_number | passthrough |
| Circuit - SUB-ACCOUNT | USAC_CREDIT | circuit_sub_account | passthrough |
| Circuit - New Expense Type | USAC_CREDIT | circuit_new_expense_type | passthrough |
| CIRCUIT DESCRIPTION | USAC_CREDIT | circuit_description | passthrough |
| CIRCUIT NUMBER | USAC_CREDIT | circuit_number | passthrough |
| Upload Speed | USAC_CREDIT | upload_speed | cast to NUMBER(14,3); NULL on parse fail |
| Upload Unit | USAC_CREDIT | upload_unit | passthrough ('Mbps' / 'Gbps') |
| Download Speed | USAC_CREDIT | download_speed | cast to NUMBER(14,3) |
| Download Unit | USAC_CREDIT | download_unit | passthrough |
| Filing CO INV # | USAC_FRN, USAC_CREDIT | filing_co_inv_number | passthrough |
| SC INV # | USAC_FRN, USAC_CREDIT | sc_inv_number | passthrough |
| _(derived)_ | USAC_CREDIT | source_row_hash | SHA-256 of the canonical-ordered CSV row |
| _(derived)_ | USAC_CREDIT | source_file | the literal CSV filename |
| _(derived)_ | USAC_CREDIT | source_fy | parsed from filename (e.g. "FY2026" → 2026) |

## Idempotent re-ingest

`source_row_hash` is the dedup key. The loader computes SHA-256 of the row's canonical column order before insert. On re-load of the same CSV: rows whose hash already exists in `USAC_CREDIT` are skipped (no INSERT, no UPDATE). On re-load of a corrected CSV with the same FRN+seq but different amounts, the hash differs → a new row is inserted. This preserves the audit trail.

## What's deliberately NOT in scope of this branch

- **Actual data load.** The CSV stays out of git (organization-internal financial data). The loader script is a follow-on PR; the schema is the foundation.
- **Snowpipe / blob trigger.** v1 will be a manual / one-shot loader. Future iteration: drop CSV in a stage, COPY INTO, MERGE.
- **Vendor normalization.** Carriers in this CSV span many naming variants (`MetroWave Regional Communications, LLC` vs `MetroWave FKA Carrier B` vs `MetroWave Network Corp` are likely the same vendor). Add to v2 backlog as a `USAC_CARRIER_DIM` lookup table or a normalization step in the loader.
- **Cross-schema FK enforcement.** `USAC_CREDIT.circuit_account_number` is **not** a foreign key to anything in `SERVICE_AGREEMENTS`. Anomaly procedures will join on the VARCHAR keys explicitly.
- **Anomaly types implementation.** The five anomaly types this enables (listed in the schema DDL header) require code changes in `sp_detect_anomalies` and are tracked separately under the spec gap analysis.
- **History tables.** Per the 2026-06-10 stakeholder direction, no `_HISTORY` shadow on this schema.

## Pre-flight check before loading

Before loading the FY2026 CSV against this schema, verify:

```sql
USE ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
USE DATABASE TELECOM_AUDIT_DB_DEV;

-- Schema present
SHOW SCHEMAS LIKE 'USAC_RHC_SCHEMA' IN DATABASE TELECOM_AUDIT_DB_DEV;

-- Tables present
SHOW TABLES IN SCHEMA USAC_RHC_SCHEMA;
-- Expect 3 rows: USAC_CREDIT, USAC_FRN, USAC_HCP

-- Grants present
SHOW GRANTS ON SCHEMA USAC_RHC_SCHEMA;
```

## Rough loader sketch (pseudocode, not on this branch)

```python
import csv, hashlib
from pathlib import Path

CANONICAL_COLUMNS = (
    "Release Invoice", "Credit Type", "Credit Amount", "Check or Invoice Date",
    "Credit Comment", "Estimate", "Related Circuit", "Related FA", "FA Date",
    "FRN", "FRN ID", "HCP NO.", "HCP Name", "HCP Address", "New Circuit Status",
    "Carrier", "Circuit - ACCOUNT NUMBER", "Circuit - OLD ACCOUNT NUMBER",
    "Circuit - SUB-ACCOUNT", "Circuit - New Expense Type",
    "CIRCUIT DESCRIPTION", "CIRCUIT NUMBER", "Upload Speed", "Upload Unit",
    "Download Speed", "Download Unit", "Filing CO INV #", "SC INV #",
)

def row_hash(row: dict) -> str:
    payload = "|".join((row.get(c) or "").strip() for c in CANONICAL_COLUMNS)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
```

The loader pattern:
1. Stage USAC_FRN rows (deduplicated on frn_number; `INSERT WHERE NOT EXISTS`).
2. Stage USAC_HCP rows (`MERGE` on hcp_no; update `rural_status` if changed).
3. Stage USAC_CREDIT rows (`INSERT WHERE source_row_hash NOT IN (SELECT source_row_hash FROM USAC_CREDIT)`).

A future PR will commit this as a Snowpark procedure or an Azure Function so the loader is the same code in dev/stage/prod.
