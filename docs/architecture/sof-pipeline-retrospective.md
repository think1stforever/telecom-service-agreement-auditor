# SOF Data Pipeline Retrospective

**Status:** Code-complete and validated end-to-end in dev as of 2026-06-19 (`main`). Production readiness (Snowflake account provisioning + Terraform apply) is environment-specific — see [ARCHITECTURE.md](ARCHITECTURE.md) for current deployment status.
**Team:** Telecom Audit engineering team
**Related:** [ARCHITECTURE.md](ARCHITECTURE.md) · [ROADMAP.md](ROADMAP.md) · [anomaly-detection-architecture.md](anomaly-detection-architecture.md) · [SOF_PIPELINE_TESTING_PLAN.md](../../plans/SOF_PIPELINE_TESTING_PLAN.md)

---

## What Was Built

End-to-end pipeline that ingests a SOF (Service Order Form) PDF from Azure Blob Storage, extracts structured pricing data via Azure OpenAI, and writes canonical service order records to Snowflake. The pipeline handles both native-text and scanned PDFs, routes through two Event Hubs with tag discrimination, and propagates W3C distributed traces across every hop.

### Components shipped

| Component | File | What it does |
|---|---|---|
| Contract ingest | [ingest_contract.py](../../apps/function-app/src/functions/ingest_contract.py) | Blob trigger on `sa-orderforms/incoming/pdf/{name}`; treats any `.pdf` blob as a SOF (no `"sof"` path-segment filter); emits `IngestSOF` event |
| SOF router | [sof_consumer.py](../../apps/function-app/src/functions/sof_consumer.py) | Routes PDFs to LLM hub; non-PDFs short-circuit directly to bridge |
| SOF LLM analysis | [sof_analysis.py](../../apps/function-app/src/functions/sof_analysis.py) | DI → pdfplumber/vision fallback; Azure OpenAI strict-JSON extraction; `PROMPT_VERSION = "sof-v1.0"` |
| Result bridge | [sof_consumer_result.py](../../apps/function-app/src/functions/sof_consumer_result.py) | Re-stamps LLM result `sof_analysis_result` → `SOFExtracted`; publishes back to main hub |
| Snowflake writer | [bridge_sof.py](../../apps/function-app/src/functions/bridge_sof.py) | `MERGE SA_SERVICE_ORDER`, delete-then-insert `SA_ORDER_SERVICE`, `MERGE SA_LOCATION` |
| LLM output contract | [sof_llm_schema.json](../../apps/function-app/src/functions/sof_llm_schema.json) | JSON Schema enforced via `strict: True` in OpenAI call |
| OpenTelemetry | [telemetry.py](../../apps/function-app/src/shared/telemetry.py) | W3C traceparent propagation: `start_producer_span` / `start_consumer_span` / `resume_trace_context` |

---

## Event Flow

```
Blob: sa-orderforms/incoming/pdf/{vendor}/{filename}.pdf
        │ blob trigger
        ▼
ingest_contract
  emit → eh-sa-service-order-form  tags=["IngestSOF"]
        │
 ┌──────┴─────────────────────────────────────────┐
 │ cg-sof-router                                  │ cg-sof-bridge
 ▼                                                ▼
sof_consumer                                 bridge_sof
  PDF  → eh-sa-sof-analysis tags=["sof_analysis"]   ← tags=["SOFExtracted"]
  non-PDF → eh-sa-service-order-form tags=["SOFExtracted"]   → Snowflake
        │
 ┌──────┴─────────────────────────────────────┐
 │ cg-sof-llm                                 │ cg-sof-result
 ▼                                            ▼
sof_analysis                           sof_consumer_result
  DI/pdfplumber/vision → Azure OpenAI    re-stamp → eh-sa-service-order-form
  emit → eh-sa-sof-analysis                         tags=["SOFExtracted"]
         tags=["sof_analysis_result"]
```

**Event Hubs:** `eh-sa-service-order-form` (main) · `eh-sa-sof-analysis` (LLM leg)
**Consumer groups:** `cg-sof-router` · `cg-sof-bridge` · `cg-sof-llm` · `cg-sof-result`

---

## PDF Extraction Decision Tree

```
_build_extraction_content(pdf_bytes)
│
├─ di_configured()? (AZURE_DI_ENDPOINT + AZURE_DI_API_KEY non-empty)
│    YES → DI REST → analyze_result_to_text()
│          [DIError → log sof_analysis_di_failed_fallback → fall through]
│
└─ NO or DIError → pdfplumber (prepare_pdf)
     │
     ├─ TEXT_BASED (≥80 chars total OR ≥half pages have text)
     │    text ≥ 200 chars (SOF_PDF_MIN_TEXT_CHARS)? → text only
     │    text < 200 chars AND vision enabled?        → render pages → multimodal
     │    render fails?                               → text only (graceful)
     │
     └─ IMAGE_BASED (scanned)
          vision enabled  → render pages → multimodal
          vision disabled → placeholder text, no images
```

Key env vars: `SOF_PDF_VISION_ENABLED` (default `"1"`), `SOF_PDF_VISION_MAX_PAGES` (default 5), `SOF_PDF_MIN_TEXT_CHARS` (default 200).

---

## Key Design Decisions

**Two-hub topology with tag discrimination.** The pipeline reuses `eh-sa-service-order-form` for both entry (`IngestSOF`) and final delivery (`SOFExtracted`). The LLM compute leg gets its own sidecar hub. Four consumer groups on two hubs give independent fan-out without a third hub.

**`sof_consumer_result` as a bridge back.** `sof_analysis` publishes to the sidecar hub under `sof_analysis_result`. A dedicated result-consumer re-stamps and re-publishes to the main hub. This keeps each function's responsibility narrow and lets the result leg scale independently.

**`validation_passed` stored, not blocking.** If charge reconciliation fails (sum of line items doesn't match the rollup totals within $0.01), the SO is written with `validation_passed = FALSE`. Downstream anomaly detection queries this flag. The pipeline never silently discards data that doesn't reconcile.

**Service-line full rewrite on re-ingest.** `bridge_sof` always `DELETE FROM SA_ORDER_SERVICE WHERE so_id = ?` before re-inserting. A re-delivered `SOFExtracted` event (corrected PDF) produces an authoritative overwrite with no orphaned rows.

**Prompt version pinned in the event payload.** `extraction_method: "llm"` and `prompt_version: "sof-v1.0"` travel with the result and are stored in `SA_SERVICE_ORDER.raw_extraction`. Enables querying extractions by prompt version for regression analysis when the schema or prompt changes.

**Location deduplication via MERGE + select-back.** `_upsert_location` generates a local `uuid4`, attempts insert-only MERGE, then immediately SELECTs back the actual `location_id`. Handles the idempotency case where a concurrent write already created the row — the locally-generated UUID is discarded.

**DI fallback is `DIError`-specific.** Only the typed `DIError` triggers the pdfplumber fallback. A generic Python exception from DI (e.g., unexpected network error not wrapped) propagates up. This is intentional — unexpected errors are not silently swallowed.

---

## What Tripped Us Up

### 1. Snowflake auth — Azure AD OAuth didn't work in Azure-hosted environments

Azure AD OAuth (`authenticator="oauth"`, `DefaultAzureCredential`) works in local dev but failed in the Function App (404 response from Snowflake). After several iterations, switched to RSA keypair auth:

- Snowflake account requires `SNOWFLAKE_HOST` (`<orgname>-<account>.privatelink.snowflakecomputing.com`) in addition to `SNOWFLAKE_ACCOUNT`. Without it, Azure-hosted functions get a 404 routing to the wrong endpoint.
- RSA private key is stored in Key Vault. Four formats encountered: encrypted PEM, PKCS#1 PEM, single-line PEM (no `-----BEGIN` headers), and raw base64. All four now handled in `_parse_private_key()`.
- `SecretClient` must be explicitly closed after use. Early versions left the client open, causing resource leaks under load.

**Resolution:** RSA keypair auth + `SNOWFLAKE_HOST` env var + all PEM/key format variants handled.

### 2. Blob trigger 403 — identity-based host storage failed

The Azure Functions blob trigger uses `AzureWebJobsStorage` for its internal checkpointing and lease management. Configuring this storage account with managed identity (no access key) caused 403s on the Function host — not on the app code, but on the runtime itself.

Attempted fix: grant the Function App UAMI the `Storage Account Contributor` role via Terraform. Failed: the Terraform service principal lacked `Microsoft.Authorization/roleAssignments/write`.

**Resolution:** Switched `AzureWebJobsStorage` to key-based auth (access key passed via Terraform). UAMI is retained for all app-level Azure operations (Key Vault, Event Hub). The access key is stored as a Key Vault secret as a fallback reference.

### 3. httpx version conflict with `openai` SDK

`openai ~=1.54` requires `httpx` with a `proxies` parameter that was removed in httpx `0.28`. The dependency resolver would sometimes pull httpx `0.28.x`, breaking all OpenAI calls at runtime with `TypeError: Client.__init__() got an unexpected keyword argument 'proxies'`.

**Resolution:** Pinned `httpx>=0.27,<0.28` in `requirements.txt`. This matches the constraint already in place on the invoice analysis consumer.

### 4. Scanned PDFs with thin text layers

Some Apex Fiber SOFs are scanned PDFs that pdfplumber reports as `TEXT_BASED` because they have an e-signature overlay that contributes a handful of characters. The LLM received almost no useful text.

**Resolution:** Added `SOF_PDF_MIN_TEXT_CHARS` threshold (default 200). If the extracted text is below the threshold AND vision is enabled, the function renders page images at 144 DPI and sends a multimodal (text + image) payload to the LLM.

### 5. OpenAI strict structured outputs — required arrays must be non-empty

Azure OpenAI's `strict: True` mode enforces that every `array` field in the JSON schema has at least one item schema defined under `items`. Several arrays in the initial `sof_llm_schema.json` had `"type": "array"` with no `"items"` definition. OpenAI rejected the request with a schema validation error.

**Resolution:** All array fields given explicit `"items"` definitions.

### 6. CI runner contention

The repo had many parallel jobs (lint, unit tests, 3× Terraform validate, format, deploy, release) requesting runner capacity simultaneously, causing queuing delays and effectively serializing CI runs.

**Resolution (CI optimization):**
- Added a `concurrency` block with a `group` and `cancel-in-progress: true` (e.g. `group: ${{ github.workflow }}-${{ github.ref }}`) on the CI workflow (stale runs from superseded commits cancelled immediately). A bare `cancel-in-progress` without a `group` is invalid GitHub Actions syntax.
- Consolidated Terraform validate from multiple runner slots cleanly.
- Added `timeout-minutes` on all jobs (10–45 min depending on phase) to prevent hung jobs from waiting indefinitely.
- Standardized workflows on `ubuntu-latest` with local Terraform modules.

### 7. SA_DOCUMENT write removed from ingest_contract

Early design: `ingest_contract` would create an `SA_DOCUMENT` row on blob arrival with `extraction_status = "deferred_v2"`. During implementation this was cut:
- At blob-arrival time the only available data is the blob URL and a generated UUID. There is nothing meaningful to write about the document's content.
- Snowflake FK constraints are declared but not enforced, so `SA_SERVICE_ORDER.document_id` can reference a non-existent `SA_DOCUMENT` row without a DB error.

**Resolution:** Removed Snowflake import and all `SA_DOCUMENT` writes from `ingest_contract`. The log event was also renamed from `contract_document_recorded` (implies a write) to `contract_blob_received` (accurately describes what happened). **SA_DOCUMENT remains unwritten by any function** — the table exists in schema but has no insert path.

### 8. Log event naming — `contract_document_recorded` misleading

The original log event name `contract_document_recorded` implied a Snowflake write occurred, which it didn't.

**Resolution:** Renamed to `contract_blob_received`. General lesson: log event names should describe what *actually* happened, not the intended eventual state.

---

## Test Coverage Summary

The SOF pipeline is well-covered. Key test patterns to reuse for future pipelines:

| Pattern | Where |
|---|---|
| In-memory event bus for full E2E simulation | `test_sof_e2e.py` |
| Per-function happy path + bad-event-skip | `test_sof_consumer.py`, `test_sof_consumer_result.py`, `test_bridge_sof.py` |
| Branch coverage for error paths | `test_*_branches.py` files |
| DI vs pdfplumber vs vision decision tree | `test_sof_di_extract.py`, `test_sof_pdf_extract.py` |
| Key Vault secret fetch close/empty/error | `test_*_keyvault_secret` in consumer test |
| Telemetry idempotency and no-conn-string skip | `test_telemetry.py` |

---

## Known Gaps (carry forward to future stories)

| Gap | Impact | Notes |
|---|---|---|
| `SA_DOCUMENT` never written | `SA_SERVICE_ORDER.document_id` is a dangling FK | Schema constraint unenforced in Snowflake; silent for now |
| No retry / dead-letter | A transient Azure OpenAI or Snowflake failure silently drops the document | No requeue path exists |
| `contract_id` always NULL | `SA_SERVICE_ORDER` → `CONTRACTS` MSA linkage is always broken | LLM schema does not extract contract_id |
| `install_lead_time_days`, `source_page` always NULL | `SA_ORDER_SERVICE` columns unset | Not populated by bridge_sof |
| `SA_LOCATION` insert-only | Incorrect structured address fields (street/city/state/zip) cannot be corrected without manual SQL | No UPDATE branch in MERGE |
| OpenAI key fetched per-event | KV throttle risk under high volume | `SecretClient` opened and closed per invocation; no module-level caching |
| Stages missing `SNOWFLAKE_SSE` | `db/schema/002_stages.sql` creates internal stages without `ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')` | Hard rule violation — must be fixed before prod |
| No vendor allow-list | Any arbitrary string in blob path position `[1]` becomes `vendor_name` | No validation against a known vendor registry |
| Non-PDF fast-path undefined | Non-PDF `SOFExtracted` events reach `bridge_sof` with no `so_id` and are skipped | No documented contract for pre-structured JSON SOF payloads |
| EH checkpointing on `AzureWebJobsStorage` | Custom checkpoint containers in `sa_eh` are provisioned but not wired as the active store | Requires custom checkpoint store implementation or Functions extension feature |

---

## Milestone History

| Milestone | Description |
|---|---|
| Keypair auth | Switch to RSA keypair Snowflake auth; handle all PEM/key formats; role → TELECOM_AUDIT_DEV_ETL_ROLE |
| Key hardening | Tighten exception handling in key parsing, remove duplicate assertions |
| Vault tests | Unit tests for `_get_keyvault_secret` (close, empty-secret ConfigError) |
| PDF & schema fixes | Always use DI (remove page-count gate); vision fallback for thin-text PDFs; fix required arrays for OpenAI strict mode |
| Telemetry tracing | W3C traceparent propagation via `azure-monitor-opentelemetry`; guard non-dict EH payloads; pin `azure-monitor-opentelemetry==1.6.4` |
| Contract ingest refactor | `ingest_contract` refactor: log event rename, remove SA_DOCUMENT write, normalize missing-provider path, replace realistic SAS strings in tests |
| Boundary cleanup | Remove Snowflake from `ingest_contract`; update all three test files |
| Terraform RBAC fix | Remove Storage Account Contributor role assignment (Terraform SP lacks permission) |
| Host storage auth | Switch host storage to key-based auth; store access key in Key Vault |
| Release workflow fix | Fix release workflow: remove `continue-on-error` from plan, fail on unhealthy deploy |
| CI optimization | CI concurrency + cancel-in-progress; consolidate Terraform matrix; standardize runner configuration; add timeouts; release workflow for stage/prod |
