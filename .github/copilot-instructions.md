# GitHub Copilot Instructions for `telecom-service-agreement-auditor`

## Git Workflow & PR Standards

### Branch Naming
- Create feature branches as `feature/<topic>` or `fix/<topic>`

### Commit Messages
- Use conventional commits: `feat:`, `fix:`, `refactor:`, `test:`, `docs:`
- Include story or issue reference when relevant

### Pre-PR Checks (MANDATORY)
Before creating a PR or pushing final commits, **always** run lint and tests across both `apps/function-app` and `db` and confirm they pass:

```bash
cd apps/function-app
flake8 .
pytest

cd ../../db
flake8 .
pytest
```

- **Do not create a PR if flake8 reports any errors.** Fix them first.
- **Do not create a PR if any test fails.**
- Run these checks after every substantive commit, not only at the end.

### Verification Evidence
- For stories with an E2E, smoke, or deployment-validation surface, capture structured verification evidence (JSON/HTML summary plus redacted screenshots recorded with SHA-256 hashes). Do not require screenshots for unit-test or docs-only changes.
- Keep all evidence strictly redacted: never include credentials, tokens, connection strings, secrets, raw unredacted PHI/PII, or raw carrier invoice dumps. Respect Azure App-Setting Security and Snowflake Access boundaries.

### PR Review Comments (MANDATORY)
When asked to address PR review comments, **complete all four steps together:**
1. Fetch all review comments (`gh api repos/{owner}/{repo}/pulls/{number}/comments`).
2. Fix every actionable issue in code, commit, and push.
3. Reply to each comment confirming what changed (`gh api .../{comment_id}/replies`).
4. Resolve every addressed review thread via the GitHub GraphQL `resolveReviewThread` mutation and verify none remain unresolved.

### Azure App-Setting Security (MANDATORY)
- Never invoke `az functionapp show`, `az functionapp config appsettings list`, or any equivalent direct Azure Function App inspection/settings command.
- Never list, query, return, or retrieve Azure Function App application-setting names or values (including `AzureWebJobsStorage` or Key Vault references).
- Rely on Terraform configuration, Key Vault audit trails, or pre-approved operator-supplied evidence instead.

### Snowflake Access (MANDATORY)
- Never extract, display, or query Windows Credential Manager secrets or connection credentials.
- Always verify the effective role and target database visibility (`TELECOM_AUDIT_DB_{DEV,STAGE,PROD}`) before executing statements. Never force a role not granted to the active identity.

---

## Project Overview

The **Healthcare Telecom Service Agreement Auditor** is an open-source 4-way telecom billing & contract reconciliation platform for multi-site health systems. It compares **Expected** (Service Order Forms), **Deployed** (carrier inventory), **Charged** (carrier invoices), and **Observed** (network QoE telemetry from [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe)) states alongside **USAC Rural Health Care (RHC)** subsidies, surfacing commercial, provisioning, SLA, and reimbursement anomalies relative to governing Master Service Agreements (MSAs).

The repository is a monorepo separating the Python 3.12 Azure Functions runtime (`apps/function-app/`), Snowflake DDL/migrations/Snowpark procedures (`db/`), Terraform IaC (`infra/terraform/`), and documentation/ADRs (`docs/`).

---

## Technology Stack

| Layer | Technology |
|---|---|
| **Functions** | Python 3.12, Azure Functions v2 (blueprint model) |
| **Data Warehouse & Rules** | Snowflake (`snowflake-snowpark-python`), Streams + Tasks, Snowpark procedures (`sp_detect_anomalies.py`, `four_way_rules.py`) |
| **Auth** | Azure AD Managed Identity (`DefaultAzureCredential`) for Azure services; RSA key-pair auth (`SNOWFLAKE_PRIVATE_KEY`, `SNOWFLAKE_USER`, `SNOWFLAKE_HOST`) for Snowflake |
| **Messaging & Operational Cache** | Azure Event Hub (`azure-eventhub ~=5.11`), Azure Cosmos DB (`telecom_audit`) |
| **Storage** | Azure Blob Storage (`azure-storage-blob ~=12.19`) |
| **PDF Extraction** | Azure Document Intelligence (`prebuilt-layout`), `pdfplumber` + vision fallback (`prepare_pdf`) |
| **LLM & Analytics** | Azure OpenAI (`openai ~=1.54`, `strict: true` JSON Schema), Snowflake Cortex `COMPLETE` (`mistral-large2` / `snowflake-arctic`), Cortex Analyst (`semantic_model.yaml`), Streamlit in Snowflake |
| **IaC** | Terraform `>= 1.8.0` (`azurerm ~> 4.0`) |
| **Secrets** | Azure Key Vault (Key Vault references in app settings + runtime `SecretClient`) |

---

## Repository Structure

```text
apps/function-app/          Azure Functions (Python v2 blueprint model)
  function_app.py           Registers all blueprints into a single FunctionApp
  src/functions/            One module per function — each exposes a `bp` Blueprint
  src/shared/               Shared utilities (Snowflake RSA, auth, Blob, Cosmos, DLQ, OTel, PDF/DI)
  tests/                    Offline pytest unit suite

db/                         Snowflake assets
  schema/                   Ordered reference DDL scripts (001–041)
  migrations/               schemachange migrations (V1.0.0–V1.0.61+, R__canonical_circuit_views.sql)
  snowpark/procedures/      sp_compare_invoice_to_contract.py, sp_detect_anomalies.py,
                            four_way_rules.py, sp_extract_service_order.py, sp_process_stream_anomalies.py
  snowpark/tests/           Offline Snowpark unit suite (incl. test_four_way_rules.py)
  cortex/                   semantic_model.yaml (Cortex Analyst semantic model)
  streamlit/                Streamlit Anomaly Explorer UI
  admin/env_reset/          Safe non-prod reset CLI + tests
  tests/                    DDL, migration, governance, ASCII-only, and workflow tests

infra/terraform/
  environments/{dev,stage,prod}/   Per-environment root modules
  modules/                         Self-contained cosmos-container, sa-function-app, sa-dlq-alerts

docs/
  adr/                      Accepted ADRs (ADR-001 through ADR-005)
  architecture/             ARCHITECTURE.md, ROADMAP.md, anomaly-*, circuit-connection-key.md, SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md
  guides/                   usac-rhc-ingestion.md, llm-invoice-ingestion.md, snowflake-role-hierarchy.md
  standards/                snowflake_data_ingestion.md, snowflake_role_management_standards.md
```

---

## Function Inventory

| Module | Deployed Name | Trigger | Purpose |
|---|---|---|---|
| `func_main.py` | `sa_func_main` | HTTP `sa_func_main/{*path}` | Health, SAS mint (`POST /orderforms/sas`), anomaly/charge/cost-history/SO/historical queries |
| `ingest_contract.py` | `sa_sub_ingest_contract` | Blob (`sa-orderforms/incoming/pdf/{name}`) | Emits `IngestSOF` event for uploaded SOF/contract PDFs |
| `contract_store_scan.py` | `sa_sub_contract_store_scan` | Timer | External contract store scanner emitting `IngestSOF` events |
| `upload_orderform.py` | `sa_sub_upload_orderform` | HTTP | Upload SOF PDF to `sa-orderforms/incoming/pdf/{vendor}/{file}.pdf` |
| `ingest_service_order.py` | `sa_sub_ingest_service_order` | HTTP | Structured service-order ingest -> `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION` |
| `ingest_inventory.py` | `sa_sub_ingest_inventory` | Blob (`{INVENTORY_CONTAINER}/incoming/csv/{name}`) | CSV/XLSX carrier inventory -> `IngestInventory` event |
| `ingest_usac.py` | `sa_sub_ingest_usac` | Blob (`{USAC_CONTAINER}/incoming/{name}`) | USAC RHC CSV/XLSX -> `IngestUSAC` event |
| `bridge_invoice.py` | `sa_sub_bridge_invoice` | Blob (`sa-orderforms/incoming/{name}`) | Invoice JSON -> `INVOICES_REF` + `SA_HIST_STAGE_REQUEST` |
| `bridge_inventory.py` | `sa_sub_bridge_inventory` | Event Hub (`%INVENTORY_EVENT_HUB_CONSUMER_GROUP%`) | `IngestInventory` -> `VENDOR_INVENTORY.SERVICE_INVENTORY` + Cosmos `inventory` + `InventoryBridged` |
| `bridge_inventory_cosmos.py` | `sa_sub_bridge_inventory_cosmos` | Event Hub (`%INVENTORY_BRIDGED_EH_CONSUMER_GROUP%`) | `InventoryBridged` snapshot logging/Cosmos hook |
| `bridge_service_orders_cosmos.py` | `sa_sub_bridge_service_orders_cosmos` | Event Hub (`%SERVICE_ORDERS_COSMOS_EH_CONSUMER_GROUP%`) | `SOFExtracted` -> Cosmos `service-orders` container |
| `bridge_usac.py` | `sa_sub_bridge_usac` | Event Hub (`%USAC_EVENT_HUB_CONSUMER_GROUP%`) | `IngestUSAC` -> `USAC_RHC_SCHEMA.{USAC_FRN,USAC_HCP,USAC_CREDIT}` + Cosmos `usac-credits` |
| `detect_invoice_anomalies.py` | `sa_sub_trigger_analysis` | HTTP (`sa_sub_trigger_analysis`) | Invoke Snowpark comparison + anomaly stored procedures |
| `publish_anomaly.py` | `sa_sub_publish_anomaly` | HTTP | Publish detected anomalies to `sa-anomalies` Event Hub |
| `sof_consumer.py` | `sa_sub_sof_consumer` | Event Hub (`cg-sof-router`) | Route SOF blob by file type -> analysis hub or `SOFExtracted` |
| `sof_analysis.py` | `sa_sub_sof_analysis` | Event Hub (`cg-sof-llm`) | DI / pdfplumber / Azure OpenAI SOF extraction -> `sof_analysis_result` |
| `sof_consumer_result.py` | `sa_sub_sof_consumer_result` | Event Hub (`cg-sof-result`) | Forward LLM result as `SOFExtracted` |
| `sof_pdf_json_trigger.py` | `sa_sub_sof_pdf_json_trigger` | Blob (`sa-orderforms/processed/pdf-json/{name}`) | PDF-extracted JSON -> `sof_analysis_result` event |
| `bridge_sof.py` | `sa_sub_bridge_sof` | Event Hub (`cg-sof-bridge`) | Write `SOFExtracted` -> `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION` |
| `historical_line_item_scan.py` | `sa_sub_historical_line_item_scan` | Timer | Trailing 12-month historical line-item scan with Blob lease coordination |
| `historical_outbox_publisher.py` | `sa_sub_historical_outbox_publisher` | Timer | Publish historical findings from `SA_HIST_*` outbox to Event Hub |

---

## Shared Module Contracts (`src/shared/__init__.py`)

Always use these — never inline equivalent logic in a function module:

| Helper | What it does |
|---|---|
| `require_env(name)` | Returns env var value; raises `ConfigError` if missing — **never use `os.environ.get()` directly for required config** |
| `get_azure_credential()` | Returns `DefaultAzureCredential()` — single credential for all Azure services |
| `get_snowflake_connection()` | Opens a Snowflake connection via RSA key-pair auth (`SNOWFLAKE_USER`, `SNOWFLAKE_PRIVATE_KEY`, `SNOWFLAKE_HOST`) |
| `get_blob_service_client(account_name)` | Returns a `BlobServiceClient` using `DefaultAzureCredential` |
| `send_event_with_tags(conn_str, hub_name, payload)` | Sends a single event to an Event Hub |
| `download_blob_bytes(blob_url)` | Downloads blob content from a full blob URL |
| `move_blob(blob_url, dest_path)` | Moves a blob within the same container (download + upload + delete) |
| `send_to_dlq(original_payload, source_pipeline, original_hub, failure_reason, sequence_number)` | Forwards an unprocessable event to `SA_DLQ_EH_NAME`; logs and drops if unconfigured |
| `log_info(message, run_id=None, **kwargs)` | Structured log at INFO with `custom_dimensions` |
| `log_error(message, run_id=None, **kwargs)` | Structured log at ERROR with `custom_dimensions` |

---

## Snowflake Connection & Schemas

- **Database:** `TELECOM_AUDIT_DB_{DEV,STAGE,PROD}` (4 domain schemas: `SERVICE_AGREEMENTS`, `VENDOR_INVENTORY`, `USAC_RHC_SCHEMA`, `INVOICE_EXTRACT_SCHEMA`)
- **Auth:** RSA key-pair (`SNOWFLAKE_USER` / `SNOWFLAKE_PRIVATE_KEY` via Key Vault)
- **Runtime Role:** `TELECOM_AUDIT_{DEV,STAGE,PROD}_ETL_ROLE` (DDL migrations run under `TELECOM_AUDIT_{DEV,STAGE,PROD}_ADMIN_ROLE`)
- **Warehouses:** `TELECOM_AUDIT_WH_S` (ingest/app/tasks) / `TELECOM_AUDIT_WH_M` (heavy Snowpark/Cortex queries)

---

## Event Hub Consumer Groups & Tagging

- **Consumer Groups:** `cg-sof-router` (`sof_consumer`), `cg-sof-bridge` (`bridge_sof`), `cg-sof-llm` (`sof_analysis`), `cg-sof-result` (`sof_consumer_result`), plus configured `%INVENTORY_*%` and `%USAC_*%` groups.
- **Event Tagging:** Every Event Hub payload includes a `tags` list discriminant (e.g., `["IngestSOF"]`, `["sof_analysis"]`, `["SOFExtracted"]`, `["IngestInventory"]`, `["IngestUSAC"]`). Consumers filter on `payload.get("tags", [])` and ignore unrelated events.

---

## PDF Extraction Pattern

- **Primary:** Document Intelligence (`src/shared/di_extract.py` -> `analyze_pdf` + `analyze_result_to_text`) when `di_configured()` is true.
- **Fallback:** `src/shared/pdf_extract.py` -> `prepare_pdf(pdf_bytes)` -> returns `(kind, text, page_images)` using `pdfplumber` and 144 DPI vision rendering for thin-text or scanned PDFs.

---

## Terraform Patterns

- All storage, Event Hub, Cosmos DB, and alert modules reside under `infra/terraform/modules/` (`cosmos-container`, `sa-function-app`, `sa-dlq-alerts`).
- Storage accounts enforce `allow_nested_items_to_be_public = false`, `public_network_access_enabled = false`, `cross_tenant_replication_enabled = false`, `allowed_copy_scope = "PrivateLink"`.
- Event Hub namespaces use `sku = "Premium"`, `public_network_access_enabled = false`, and `SystemAssigned` identity.
- Changes to one environment (`dev`, `stage`, `prod`) must be mirrored across all three unless explicitly environment-scoped.

---

## Code Standards

### MANDATORY Requirements
1. **Every new function, Snowpark rule, or migration needs automated offline tests** (`apps/function-app/tests/`, `db/snowpark/tests/`, or `db/tests/`).
2. **All DDL and Python sources in `apps/function-app/` and `db/` must remain ASCII-only** (`test_ascii_only_sources.py`).
3. **Every new HTTP endpoint must be documented in `docs/architecture/ARCHITECTURE.md`.**
4. **Every Event Hub consumer must call `send_to_dlq`** on unparseable JSON, non-dict payloads, JSON Schema violations, and unrecoverable processing errors, and continue the batch loop.

### Function Module & Snowflake Patterns
- Define `bp = func.Blueprint()` at module level and import cross-cutting utilities from `src.shared`.
- Use `require_env()` for required config; generate `run_id = str(uuid.uuid4())`; log via `log_info` / `log_error`.
- Always use parameterized SQL queries (`%s` in `snowflake-connector-python`, `?` in Snowpark `session.sql`), close `cursor` and `conn` in `finally` blocks, and use `MERGE INTO` for idempotent writes.
- Every new Snowflake table or view created in `db/migrations/` must include explicit `TELECOM_AUDIT_DBR_RO` / `DBR_W` / `DBR_ADMIN` / `{{ etl_role }}` grants inline alongside DDL.
- Keep comments focused on **why** (non-obvious invariants, edge-case guards), never restating what self-documenting code already expresses.

---

## Architectural Governance & References

All platform architecture decisions are finalized and documented under `docs/adr/`:
- **[ADR-001](../docs/adr/ADR-001-domain-bounded-snowflake-schema-topology.md):** 4 domain-bounded schemas + `DATA_QUALITY_EXCEPTION` + governance/lineage columns (`V1.0.61`).
- **[ADR-002](../docs/adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md):** Snowflake Streams + Tasks (`INVOICES_REF_ANOMALY_TASK`) + single Snowpark detection engine (`sp_detect_anomalies.py` + `four_way_rules.py`).
- **[ADR-003](../docs/adr/ADR-003-configurable-severity-and-asymmetric-price-variance.md):** `SA_RULE_CONFIG` thresholds (`5%/15%/30%/50%`) + asymmetric price variance severity (`classify_price_variance_severity`).
- **[ADR-004](../docs/adr/ADR-004-hybrid-extraction-and-confidence-review-gates.md):** Hybrid extraction + `compute_match_confidence` (`>= 0.95`) + `evaluate_extraction_gate` (`< 0.95`) + `_PROMPT_VERSION = "v2.0.0"` / `_PROMPT_HASH`.
- **[ADR-005](../docs/adr/ADR-005-four-way-reconciliation-usac-and-telemetry-integration.md):** 4-way reconciliation (`SA_TELEMETRY_OBSERVATION` wired to [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe)) + `INVENTORY_DRIFT`, `DISCONNECTED_STILL_BILLED`, `IDLE_CIRCUIT`, `SLA_MISMATCH`, and USAC RHC reimbursement rules in `four_way_rules.py`.
