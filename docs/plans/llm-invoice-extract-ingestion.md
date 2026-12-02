# LLM-Extracted Invoice — Data Ingestion Plan

**Source:** Invoice JSONs produced by an LLM extraction pipeline (today: Telecom Ops PoC's `<llm-deployment>` model against PDFs in `<invoice-ingest-storage-account>.blob.core.windows.net/invoices/incoming/pdf/<vendor>/<invoice_id>.pdf`).
**Target schema:** `TELECOM_AUDIT_DB_DEV.INVOICE_EXTRACT_SCHEMA`
**DDL:** [db/schema/020_invoice_extract_schema.sql](../../db/schema/020_invoice_extract_schema.sql)

---

## Why this exists alongside `INVOICES_REF`

The Service Agreements main schema already has `SERVICE_AGREEMENTS.INVOICES_REF` + `SA_INVOICE_CHARGE` for invoices arriving via the SA invoice MS Event Hub. Those tables are intentionally lean — they expect a normalized event payload and drop everything that doesn't fit the SA anomaly-detection contract.

LLM-extracted invoices carry a much richer payload:

| Field group | In `INVOICES_REF` / `SA_INVOICE_CHARGE`? | In `LLM_INVOICE_EXTRACT` / `LLM_INVOICE_LINE`? |
|---|---|---|
| Invoice header (number, date, period) | ✅ | ✅ |
| Total amount, currency | ✅ | ✅ |
| Line items (description, amount) | ✅ | ✅ |
| **Per-line `ship_to_location`** | ❌ | ✅ |
| **Per-line carrier `service_id`** (e.g. `900030-INET-AFN`) | partial (`circuit_id` only) | ✅ |
| **Vendor identification** (remit-to, phones, website) | ❌ | ✅ |
| **Payment info** (bank, last-4 of account/routing) | ❌ | ✅ |
| **Extraction telemetry** (model, prompt version, tokens, latency, page count) | ❌ | ✅ |
| **Warnings** raised during extraction | ❌ | ✅ |
| **Confidence scores** per field | ❌ | ✅ |
| Raw JSON for replay | ❌ | ✅ (`raw_json` VARIANT) |

The LLM-extract data lives in its own sibling schema (`INVOICE_EXTRACT_SCHEMA`) so:

1. The two pipelines don't collide on column names or update cadences.
2. Storage cost for extraction telemetry only hits the team that needs it.
3. Access boundaries are independent — the extraction team that owns the extractor doesn't have to be granted on SA tables, and vice-versa.
4. Same sibling-schema pattern as [`USAC_RHC_SCHEMA`](usac-rhc-data-ingestion.md). Aligns with spec §4 schema-split principle without prematurely committing to the full RAW/CORE/MART/AI/GOV split.

## JSON → table column mapping

Source: see the structure of `Apex Fiber Sample Invoice.json` (organization-internal financial data, NOT in the repo).

### Top-level → `LLM_INVOICE_EXTRACT`

| JSON path | Target column | Transform |
|---|---|---|
| `invoice_id` | `invoice_id` | passthrough |
| `vendor_name` | `vendor_name` | passthrough |
| `pdf_file_url` | `pdf_file_url` | passthrough |
| `extracted_at` | `extracted_at` | parse ISO-8601 to TIMESTAMP_TZ |
| `extraction_method` | `extraction_method` | passthrough (`'llm'` / future: `'rules'`) |
| `model_deployment` | `model_deployment` | passthrough |
| `prompt_version` | `prompt_version` | passthrough |
| `service_category` | `service_category` | passthrough |
| `invoice_header.invoice_number` | `invoice_number` | passthrough |
| `invoice_header.invoice_date` | `invoice_date` | parse DATE |
| `invoice_header.due_date` | `due_date` | parse DATE |
| `invoice_header.po_number` | `po_number` | passthrough |
| `invoice_header.account_number` | `account_number` | passthrough |
| `invoice_header.billing_period_start` | `billing_period_start` | parse DATE |
| `invoice_header.billing_period_end` | `billing_period_end` | parse DATE |
| `amounts.subtotal` | `subtotal` | passthrough |
| `amounts.tax_amount` | `tax_amount` | passthrough |
| `amounts.total_amount` | `total_amount` | passthrough |
| `amounts.amount_due` | `amount_due` | passthrough |
| `amounts.currency` | `currency` | passthrough |
| `amounts.payment_currency` | `payment_currency` | passthrough |
| `amounts.previous_balance` | `previous_balance` | passthrough |
| `amounts.payments_received` | `payments_received` | passthrough |
| `amounts.adjustments` | `adjustments` | passthrough |
| `vendor_identification` (object) | `vendor_identification` | `PARSE_JSON` (kept whole as VARIANT) |
| `payment_info` (object) | `payment_info` | `PARSE_JSON` |
| `warnings` (array of strings) | `warnings` | `PARSE_JSON` |
| `confidence_scores` (object) | `confidence_scores` | `PARSE_JSON` |
| `notes` | `notes` | passthrough |
| `page_count` | `page_count` | passthrough |
| `tokens_in` | `tokens_in` | passthrough |
| `tokens_out` | `tokens_out` | passthrough |
| `latency_ms` | `latency_ms` | passthrough |
| _(whole document)_ | `raw_json` | `PARSE_JSON(<entire payload>)` |

### `line_items[]` → `LLM_INVOICE_LINE`

| JSON path | Target column | Transform |
|---|---|---|
| _(parent)_ | `invoice_extract_id` | FK to the just-inserted `LLM_INVOICE_EXTRACT.invoice_extract_id` |
| _(array index + 1)_ | `line_seq` | preserves source order |
| `description` | `description` | passthrough |
| `quantity` | `quantity` | passthrough |
| `unit_price` | `unit_price` | passthrough |
| `amount` | `amount` | passthrough |
| `service_category` | `service_category` | passthrough |
| `service_id` | `service_id` | passthrough — **anomaly join key**, see below |
| `tax_amount` | `tax_amount` | passthrough |
| `ship_to_location` | `ship_to_location` | passthrough |
| `billing_period_start` | `billing_period_start` | TRY_TO_DATE — per-line service period start (null = inherit from header) |
| `billing_period_end` | `billing_period_end` | TRY_TO_DATE — per-line service period end (null = inherit from header) |
| `_source_table_index` | `source_table_index` | passthrough |
| `_source_row_index` | `source_row_index` | passthrough |
| _(whole line object)_ | `raw_record` | `PARSE_JSON` |

## Anomaly join keys this enables

`LLM_INVOICE_LINE.service_id` is the carrier-internal service identifier (e.g. Apex Fiber's `900030-INET-AFN` or `SVC-2002`). **Same identifier appears in `USAC_RHC_SCHEMA.USAC_CREDIT.related_circuit`** — this is the missing link that lets us cross-reference billed services to USAC reimbursement claims:

```sql
SELECT i.invoice_id, i.invoice_date, l.service_id, l.amount AS billed,
       u.credit_amount, u.fa_date, u.hcp_no
FROM TELECOM_AUDIT_DB_DEV.INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT i
JOIN TELECOM_AUDIT_DB_DEV.INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE l
    USING (invoice_extract_id)
LEFT JOIN TELECOM_AUDIT_DB_DEV.USAC_RHC_SCHEMA.USAC_CREDIT u
    ON u.related_circuit = l.service_id
WHERE i.vendor_name = 'VENDOR-APEX-01';
```

A sample multi-circuit Apex Fiber invoice contains multiple distinct `service_id`s and **zero** match `USAC_CREDIT.related_circuit` because the CSV only tracks active USAC FRNs. Once the FY2026 Credit Report CSV lands (the [USAC ingestion plan](usac-rhc-data-ingestion.md) describes the loader), this join will start producing data.

## Anomaly types this schema enables

Future PRs will wire these into `sp_detect_anomalies`:

- **`DUPLICATE_LLM_EXTRACT`** — same `(vendor_name, invoice_id)` extracted multiple times with different `total_amount` (extraction drift; investigate prompt or model regression).
- **`INVOICE_VS_USAC_REIMBURSEMENT_GAP`** — `LLM_INVOICE_LINE.service_id` was billed but no matching `USAC_CREDIT` exists for the period. Money potentially left on the table.
- **`SHIPTO_NOT_IN_HCP`** — billed `ship_to_location` for an RHC-eligible vendor doesn't match any `USAC_HCP.hcp_address_raw`. Indicates either coverage gap or a closed/relocated site still billing.
- **`LOW_CONFIDENCE_EXTRACT`** — any field in `confidence_scores` is below threshold; route the invoice to a review queue (spec §14 control 4).

## Idempotent re-load

Re-running the loader on the same JSON payload should **NOT** create duplicate rows. The header row's natural key is `(vendor_name, invoice_id, pdf_file_url, model_deployment, prompt_version)` — the loader checks this before INSERT. A re-extraction of the same PDF with a newer `prompt_version` produces a NEW row (intentional — preserves audit trail of how extractions changed over time).

The first load on 2026-06-11 was a manual one-shot via the Python connector. A future PR will lift the loader into a Snowpark procedure or an Azure Function so it's the same code in dev/stage/prod.

## What's deliberately NOT in scope of this branch

- **The actual JSON files.** organization-internal financial data stays out of git. The loader reads from local disk or blob storage at runtime.
- **Snowpipe / blob trigger.** v1 is a manual one-shot loader. Future iteration: PUT JSONs into a stage, COPY INTO with auto-ingest.
- **Vendor normalization.** The same vendor appears as `VENDOR-APEX-01` (system-internal name) and `Apex Fiber Networks LLC` (legal name in `vendor_identification`). A future `LLM_VENDOR_DIM` table can normalize these.
- **Cross-schema FK enforcement** between `LLM_INVOICE_LINE.service_id` and `USAC_CREDIT.related_circuit`. Snowflake doesn't enforce cross-schema RI; anomaly procedures join on the VARCHAR keys explicitly.
- **The four anomaly types listed above.** Schema only; rule code is a future PR.
- **History tables.** Per the 2026-06-10 stakeholder direction, no `_HISTORY` shadow on this schema.

## First load

| Property | Value |
|---|---|
| Date | 2026-06-11 |
| Vendor | `<vendor-code>` (example carrier) |
| Invoice | `<invoice-no>` (anonymized) |
| Total | `$<total>` (anonymized) |
| Page count | `<page-count>` |
| Line items inserted | `<line-count>` |
| Distinct `service_id`s | `<distinct-service-id-count>` |
| Tokens in / out | `<tokens-in> / <tokens-out>` |
| Extraction latency | `<latency-ms>` |
| Loaded by | `ADMIN_TELECOM_AUDIT_DB_DEV` (executor role) |
