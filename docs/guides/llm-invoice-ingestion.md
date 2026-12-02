# LLM-Extracted Invoice Ingestion & Reconciliation Guide

> **Target Schema:** `TELECOM_AUDIT_DB_{ENV}.INVOICE_EXTRACT_SCHEMA` (`LLM_INVOICE_EXTRACT`, `LLM_INVOICE_LINE`)  
> **DDL & Migrations:** [020_invoice_extract_schema.sql](../../db/schema/020_invoice_extract_schema.sql), [V1.0.0__initial_schemas_and_tables.sql](../../db/migrations/V1.0.0__initial_schemas_and_tables.sql), [V1.0.9__wire_anomaly_task_to_llm_invoice_streams.sql](../../db/migrations/V1.0.9__wire_anomaly_task_to_llm_invoice_streams.sql)  
> **Snowpark Comparison & Detection:** [sp_compare_invoice_to_contract.py](../../db/snowpark/procedures/sp_compare_invoice_to_contract.py), [sp_detect_anomalies.py](../../db/snowpark/procedures/sp_detect_anomalies.py), [sp_process_stream_anomalies.py](../../db/snowpark/procedures/sp_process_stream_anomalies.py)

---

## 1. Purpose & Schema Boundary

The platform supports two complementary invoice ingestion paths inside `TELECOM_AUDIT_DB_{ENV}`:

1. **`SERVICE_AGREEMENTS.INVOICES_REF` + `SA_INVOICE_CHARGE`** — Normalized invoice reference payloads bridged by `sa_sub_bridge_invoice` (`bridge_invoice.py`).
2. **`INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT` + `LLM_INVOICE_LINE`** — Rich PDF-extracted carrier invoices preserving per-line service locations, extraction telemetry, confidence scores, and raw JSON lineage.

Isolating the rich LLM extract tables in `INVOICE_EXTRACT_SCHEMA` (see [ADR-001](../adr/ADR-001-domain-bounded-snowflake-schema-topology.md)) prevents schema collision between upstream extraction pipelines and downstream reconciliation state while preserving a single-database SQL join boundary.

| Field Group | `INVOICES_REF` / `SA_INVOICE_CHARGE` | `LLM_INVOICE_EXTRACT` / `LLM_INVOICE_LINE` |
|---|---|---|
| Invoice header (`invoice_number`, `invoice_date`, `billing_period_*`) | ✅ | ✅ |
| Total amounts & currency | ✅ | ✅ |
| Line descriptions, amounts, charge types | ✅ | ✅ |
| Per-line `ship_to_location` (SOF site matching) | Populated from extract | ✅ Native |
| Per-line carrier `service_id` | Normalized `circuit_id` | ✅ Raw + normalized |
| Vendor identification & payment info (`VARIANT`) | ❌ | ✅ |
| Extraction telemetry (`model_deployment`, `prompt_version`, tokens, latency) | ❌ | ✅ |
| Field confidence scores & warnings (`VARIANT`) | ❌ | ✅ |
| Full source JSON replay (`raw_json`, `raw_record`) | `SA_INVOICE_CHARGE.raw_record` (`V1.0.61`) | ✅ Header & line |

---

## 2. Automated Stream-to-Anomaly Pipeline

Per [ADR-002](../adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md), newly ingested LLM invoices automatically flow into comparison and anomaly detection without external polling:

```mermaid
flowchart LR
    EXT["LLM Invoice Extractor<br/>(Document Intelligence + Azure OpenAI)"] --> HDR["INVOICE_EXTRACT_SCHEMA<br/>.LLM_INVOICE_EXTRACT"]
    EXT --> LINE["INVOICE_EXTRACT_SCHEMA<br/>.LLM_INVOICE_LINE"]
    HDR --> STR1["LLM_INVOICE_EXTRACT_STREAM<br/>(APPEND_ONLY = TRUE)"]
    LINE --> STR2["LLM_INVOICE_LINE_STREAM<br/>(APPEND_ONLY = TRUE)"]
    STR1 --> TASK["INVOICES_REF_ANOMALY_TASK<br/>(1-minute schedule, stream-gated)"]
    STR2 --> TASK
    TASK --> PROC["SP_PROCESS_STREAM_ANOMALIES()"]
    PROC --> CMP["SP_COMPARE_INVOICE_TO_CONTRACT(invoice_id)"]
    CMP --> DET["SP_DETECT_ANOMALIES(invoice_id)"]
    DET --> ANOM["SERVICE_AGREEMENTS.ANOMALIES"]
    DET -->|status writeback| HDR
```

### Race-Free Stream Consumption
`V1.0.9__wire_anomaly_task_to_llm_invoice_streams.sql` guards `LLM_INVOICE_EXTRACT_STREAM` with an `EXISTS` check against `LLM_INVOICE_LINE` and joins `LLM_INVOICE_LINE_STREAM` back to `LLM_INVOICE_EXTRACT`. If an extract header lands slightly before its child line items, the task picks up the complete invoice once lines arrive—guaranteeing `sp_compare_invoice_to_contract` never runs against an empty line set.

---

## 3. JSON-to-Snowflake Mapping

### Header: `LLM_INVOICE_EXTRACT`

| JSON Path | Target Column | Type / Transform |
|---|---|---|
| `invoice_id` | `invoice_id` | `VARCHAR` (join key with `INVOICES_REF` / `ANOMALIES`) |
| `vendor_name` | `vendor_name` | `VARCHAR` (normalized vendor identifier) |
| `pdf_file_url` | `pdf_file_url` | `VARCHAR` |
| `extracted_at`, `extraction_method` | `extracted_at`, `extraction_method` | `TIMESTAMP_TZ`, `VARCHAR` (`'llm'`) |
| `model_deployment`, `prompt_version` | `model_deployment`, `prompt_version` | `VARCHAR` (audit pinning) |
| `invoice_header.*` | `invoice_number`, `invoice_date`, `due_date`, `po_number`, `account_number`, `billing_period_start`, `billing_period_end` | Parsed `DATE` / `VARCHAR` |
| `amounts.*` | `subtotal`, `tax_amount`, `total_amount`, `amount_due`, `currency`, `payment_currency`, `previous_balance`, `payments_received`, `adjustments` | `NUMBER(14,4)` / `VARCHAR` |
| `vendor_identification`, `payment_info`, `warnings`, `confidence_scores` | Matching columns | `PARSE_JSON(...)` into `VARIANT` |
| `page_count`, `tokens_in`, `tokens_out`, `latency_ms` | Matching columns | `INTEGER` telemetry |
| _(entire payload)_ | `raw_json` | `PARSE_JSON(<payload>)` |
| _(written back by `sp_detect_anomalies`)_ | `anomaly_status` | `'PASS'` \| `'WARNING'` \| `'FAIL'` (`V1.0.1` / `sp_detect_anomalies.py`) |

### Line Items: `LLM_INVOICE_LINE`

| JSON Path | Target Column | Notes |
|---|---|---|
| _(parent key)_ | `invoice_extract_id` | FK to `LLM_INVOICE_EXTRACT.invoice_extract_id` |
| _(1-based index)_ | `line_seq` | Preserves invoice line ordering (`SA_INVOICE_CHARGE.line_index`) |
| `description`, `quantity`, `unit_price`, `amount`, `tax_amount` | Matching columns | Monetary & text attributes |
| `service_category` | `service_category` | Maps to `SA_INVOICE_CHARGE.service_family` |
| `service_id` | `service_id` | Carrier circuit/service key (clustered via `CLUSTER BY (service_id)`) |
| `ship_to_location` | `ship_to_location` | Service address used by `PRICE_VARIANCE_SOF` matching (`V1.0.51`) |
| `billing_period_start`, `billing_period_end` | Matching columns | Per-line service window (`V1.0.41`; falls back to header period if NULL) |
| `_source_table_index`, `_source_row_index` | `source_table_index`, `source_row_index` | PDF table coordinate lineage |
| _(line object)_ | `raw_record` | `PARSE_JSON(<line>)` |

---

## 4. Idempotent Re-Ingest & Replay

- **Immutable Extraction Lineage:** Re-running extraction with a new `model_deployment` or `prompt_version` appends a new `LLM_INVOICE_EXTRACT` row keyed by `(vendor_name, invoice_id, pdf_file_url, model_deployment, prompt_version)` so prompt accuracy regressions can be audited historically.
- **Latest-Extract Selection:** `sp_compare_invoice_to_contract._fetch_invoice` selects `ORDER BY COALESCE(updated_at, ingested_at) DESC, invoice_extract_id DESC LIMIT 1`.
- **On-Demand Replay:** Calling `POST /api/sa_sub_trigger_analysis` with `{"invoice_id": "..."}` executes `sp_compare_invoice_to_contract` followed by `sp_detect_anomalies`, atomically refreshing `SA_INVOICE_CHARGE` (keyed by `invoice_id` + `line_index`) and `ANOMALIES` while preserving operator workflow state on duplicate-circuit rows.

---

## 5. Cross-Schema Join Pattern

`LLM_INVOICE_LINE.service_id` bridges billed invoice lines directly to deployed inventory, contracted Service Order Forms, and USAC RHC reimbursement credits using `SERVICE_AGREEMENTS.NORMALIZE_CIRCUIT_ID()`:

```sql
SELECT
    e.invoice_id,
    e.invoice_date,
    e.anomaly_status,
    l.service_id,
    l.ship_to_location,
    l.amount AS billed_amount,
    inv.mrc AS inventory_mrc,
    u.credit_amount AS usac_credit
FROM TELECOM_AUDIT_DB_DEV.INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT e
JOIN TELECOM_AUDIT_DB_DEV.INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE l
    USING (invoice_extract_id)
LEFT JOIN TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.V_CIRCUIT_INVENTORY inv
    ON inv.CIRCUIT_ID = TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.NORMALIZE_CIRCUIT_ID(l.service_id)
LEFT JOIN TELECOM_AUDIT_DB_DEV.USAC_RHC_SCHEMA.USAC_CREDIT u
    ON TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.NORMALIZE_CIRCUIT_ID(u.related_circuit)
     = TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.NORMALIZE_CIRCUIT_ID(l.service_id)
WHERE e.invoice_date >= DATEADD('day', -90, CURRENT_DATE());
```
