# GitHub Copilot Instructions for telecom-service-agreement-auditor (Telecom Audit Portal)

## Git Workflow & PR Standards

### Branch Naming
- Create feature branches as `feature/<topic>` or `fix/<topic>`

### Commit Messages
- Use conventional commits: `feat:`, `fix:`, `refactor:`, `test:`, `docs:`
- Include story number when relevant

### Pre-PR Checks (MANDATORY)
Before creating a PR or pushing final commits, **always** run lint and tests and confirm they pass:

```bash
cd apps/function-app
python -m flake8 src/ tests/ --max-line-length=120
python -m pytest tests/ -v
```

- **Do not create a PR if flake8 reports any errors.** Fix them first.
- **Do not create a PR if any test fails** (pre-existing failures in unrelated modules like missing optional packages are acceptable — document them in the PR body).
- Run these checks after every commit, not just at the end.

### E2E Verification Evidence (MANDATORY WHEN APPLICABLE)
- For every story with an E2E, manual, smoke, or deployment-validation surface—and whenever the user asks whether it works end to end—run the applicable validation and produce **1–2 human-readable evidence screenshots**. Do not require screenshots for pure unit-test or docs-only changes with no E2E surface.
- Prefer a compact verification dashboard that shows the story/work item, environment(s) (for example, Dev/Stage/Prod), input identifier/data, steps and run IDs/procedure/version where relevant, key pass/fail metrics, expected-versus-actual or before/after assertions, and a concise conclusion.
- Back the screenshots with machine-readable evidence (JSON/HTML) whenever possible and record SHA-256 hashes for the screenshots and supporting artifacts. Save them under the user's `Downloads` folder for local runs; in CI/cloud, attach or export them as workflow artifacts when `Downloads` is unavailable. Include the evidence paths/artifact names and hashes in the final report or PR description.
- Keep evidence redacted: never include credentials, tokens, connection strings, secrets, raw unredacted PHI/PII, or unnecessary raw invoice/document content. Respect the public-endpoint, Azure App-Setting Security, and Snowflake Access boundaries: use private/local/protected paths, do not test public endpoints unless explicitly requested, do not inspect Function App settings, and do not retrieve secrets.

### PR Review Comments (MANDATORY)
When asked to "fix PR comments", "address review feedback", or "check the PR conversations", **always do all four steps in one turn:**

1. **Fetch all review comments** from the PR (use `gh api repos/{owner}/{repo}/pulls/{number}/comments`).
2. **Fix every actionable issue** in code — commit and push.
3. **Reply to each comment** on GitHub confirming the fix (use `gh api .../{comment_id}/replies`). Include what was changed.
4. **Resolve every addressed conversation** after replying. Use the GitHub GraphQL `resolveReviewThread` mutation for the corresponding review thread, then verify no addressed thread remains unresolved.

Do not stop after pushing or replying — replies and resolution are part of the workflow. Do not ask whether to reply or resolve — always do both. REST cannot resolve review threads; use GraphQL for resolution.

### Azure App-Setting Security (MANDATORY)
- Never invoke `az functionapp show`, `az functionapp config appsettings list`, or any equivalent direct Azure Function App inspection/settings command. This includes commands issued through session-artifact `az.exe` copies, 8.3 short paths, or the system Azure CLI.
- Never list, query, return, or otherwise retrieve Azure Function App application-setting names or **values**, including filtered requests for runtime settings, feature flags, connection strings, hostnames, or state.
- In particular, do not retrieve `AzureWebJobsStorage` or any equivalent secret-bearing setting. These command patterns are prohibited because they can expose credentials or deployment metadata and trigger security alerts.
- Do not use direct Function App inspection as a configuration-verification path. Obtain explicit user-provided evidence or use a pre-approved security-reviewed operational process instead.

### Snowflake Access (MANDATORY)
- Never extract, display, or query Windows Credential Manager secrets or connection credentials.
- Before Stage or Prod work, verify the effective role and target database visibility. Stage uses `TELECOM_AUDIT_DB_STAGE`; do not force a role that the active identity has not been granted.

---

## Project Overview

Telecom Audit Portal (Service Agreements) is an anomaly detection system that reconciles invoices against Service Order Forms (SOFs) — the pricing authority for rates, locations, speeds, and feeds — and surfaces SLA / T&C drift relative to the governing MSA.

The repo is a monorepo separating the Azure Functions runtime, Snowflake assets, and Terraform IaC.

---

## Technology Stack

| Layer | Technology |
|---|---|
| **Functions** | Python 3.12, Azure Functions v2 (blueprint model) |
| **Data warehouse** | Snowflake (`snowflake-snowpark-python`, `snowpipe-streaming`) |
| **Auth** | Azure AD Managed Identity (`DefaultAzureCredential`) for Azure services; RSA key-pair auth (`SNOWFLAKE_PRIVATE_KEY`, `SNOWFLAKE_USER`, `SNOWFLAKE_HOST`) for Snowflake |
| **Messaging** | Azure Event Hub (`azure-eventhub ~=5.11`) |
| **Storage** | Azure Blob Storage (`azure-storage-blob ~=12.19`) |
| **PDF extraction** | pdfplumber (text/image PDFs), Azure Document Intelligence (large PDFs) |
| **LLM** | Azure OpenAI (`openai ~=1.54`, `AzureOpenAI`) |
| **IaC** | Terraform `~> 4.0` azurerm, `>= 1.8.0` |
| **Secrets** | Azure Key Vault (Key Vault references in app settings + runtime `SecretClient`) |

---

## Repository Structure

```
apps/function-app/          Azure Functions (Python v2 blueprint model)
  function_app.py           Registers all blueprints into a single FunctionApp
  src/functions/            One module per function — each exposes a `bp` Blueprint
  src/shared/               Shared utilities imported by all functions
    __init__.py             get_snowflake_connection, get_azure_credential, require_env,
                            get_blob_service_client, send_event_with_tags, log_info, log_error
    pdf_extract.py          pdfplumber text/image extraction → prepare_pdf()
    di_extract.py           Document Intelligence layout extraction
  tests/                    pytest unit tests

db/                         Snowflake assets
  schema/                   Ordered DDL reference scripts
  migrations/               schemachange migrations (V*/R*)
  snowpark/                 Snowpark stored procedures + unit tests
  cortex/                   Cortex Analyst semantic model
  streamlit/                Anomaly Explorer Streamlit UI
  admin/env_reset/          Safe non-prod reset CLI + tests
  tests/                    DDL, migration, ASCII-only, and workflow tests

infra/terraform/
  environments/dev|stage|prod/   Per-environment root modules
  modules/sa-function-app/       Function app + app settings module

docs/architecture/          ARCHITECTURE.md, ROADMAP.md
```

---

## Function Inventory

| Module | Deployed name | Trigger | Purpose |
|---|---|---|---|
| `func_main.py` | `sa_func_main` | HTTP (`sa_func_main/{*path}`) | Health, SAS mint (`POST /orderforms/sas`), anomaly/charge/SO/historical queries |
| `ingest_contract.py` | `sa_sub_ingest_contract` | Blob (`sa-orderforms/incoming/pdf/{name}`) | Emits `IngestSOF` event for uploaded contract/SOF PDFs |
| `contract_store_scan.py` | `sa_sub_contract_store_scan` | Timer | Contract Store scanner emitting `IngestSOF` events |
| `upload_orderform.py` | `sa_sub_upload_orderform` | HTTP | Upload SOF PDF to `sa-orderforms/incoming/pdf/{vendor}/{file}.pdf` |
| `ingest_service_order.py` | `sa_sub_ingest_service_order` | HTTP | Structured service-order ingest → Snowflake (`SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION`) |
| `ingest_inventory.py` | `sa_sub_ingest_inventory` | Blob (`{INVENTORY_CONTAINER}/incoming/csv/{name}`) | CSV/XLSX carrier inventory → `IngestInventory` event |
| `ingest_usac.py` | `sa_sub_ingest_usac` | Blob (`{USAC_CONTAINER}/incoming/{name}`) | USAC RHC CSV/XLSX → `IngestUSAC` event |
| `bridge_invoice.py` | `sa_sub_bridge_invoice` | Blob (`sa-orderforms/incoming/{name}`) | Invoice JSON dropped in `sa-orderforms/incoming` → `INVOICES_REF` in Snowflake |
| `bridge_inventory.py` | `sa_sub_bridge_inventory` | Event Hub (`%INVENTORY_EVENT_HUB_CONSUMER_GROUP%`) | `IngestInventory` → `VENDOR_INVENTORY.SERVICE_INVENTORY` + `InventoryBridged` |
| `bridge_inventory_cosmos.py` | `sa_sub_bridge_inventory_cosmos` | Event Hub (`%INVENTORY_BRIDGED_EH_CONSUMER_GROUP%`) | `InventoryBridged` → Cosmos `inventory` container |
| `bridge_service_orders_cosmos.py` | `sa_sub_bridge_service_orders_cosmos` | Event Hub (`%SERVICE_ORDERS_COSMOS_EH_CONSUMER_GROUP%`) | SOF events → Cosmos `service-orders` container |
| `bridge_usac.py` | `sa_sub_bridge_usac` | Event Hub (`%USAC_EVENT_HUB_CONSUMER_GROUP%`) | `IngestUSAC` → `USAC_RHC_SCHEMA.{USAC_FRN,USAC_HCP,USAC_CREDIT}` |
| `detect_invoice_anomalies.py` | `sa_sub_trigger_analysis` | HTTP (`sa_sub_trigger_analysis`) | Invoke Snowpark comparison + anomaly stored procedures |
| `publish_anomaly.py` | `sa_sub_publish_anomaly` | HTTP | Publish detected anomaly to Event Hub |
| `sof_consumer.py` | `sa_sub_sof_consumer` | Event Hub (`cg-sof-router`) | Route SOF blob by file type → analysis hub |
| `sof_analysis.py` | `sa_sub_sof_analysis` | Event Hub (`cg-sof-llm`) | Azure OpenAI SOF extraction → `sof_analysis_result` event |
| `sof_consumer_result.py` | `sa_sub_sof_consumer_result` | Event Hub (`cg-sof-result`) | Forward LLM result as `SOFExtracted` |
| `sof_pdf_json_trigger.py` | `sa_sub_sof_pdf_json_trigger` | Blob (`sa-orderforms/processed/pdf-json/{name}`) | PDF-extracted JSON → `sof_analysis_result` event |
| `bridge_sof.py` | `sa_sub_bridge_sof` | Event Hub (`cg-sof-bridge`) | Write extracted SOF → `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION` |
| `historical_line_item_scan.py` | `sa_sub_historical_line_item_scan` | Timer | Historical line-item scan & leased reconciliation |
| `historical_outbox_publisher.py` | `sa_sub_historical_outbox_publisher` | Timer | Publish historical findings from Snowflake outbox to Event Hub |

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
| `send_to_dlq(original_payload, source_pipeline, original_hub, failure_reason, sequence_number)` | Forwards an unprocessable event to the DLQ Event Hub (`SA_DLQ_EH_SEND_CONNECTION` / `SA_DLQ_EH_NAME`); logs and silently drops if DLQ is not configured |
| `log_info(message, run_id=None, **kwargs)` | Structured log at INFO with `custom_dimensions` |
| `log_error(message, run_id=None, **kwargs)` | Structured log at ERROR with `custom_dimensions` |

---

## Snowflake Connection

- **Account & Host:** `<orgname>-<account>` (`SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_HOST`)
- **Auth:** RSA key-pair (`SNOWFLAKE_USER` / `SNOWFLAKE_USER_SECRET_NAME` and `SNOWFLAKE_PRIVATE_KEY` / `SNOWFLAKE_PRIVATE_KEY_SECRET_NAME`, optional `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE`)
- **Database (dev):** `TELECOM_AUDIT_DB_DEV`
- **Role (dev):** `TELECOM_AUDIT_DEV_ETL_ROLE`
- **Warehouse:** `TELECOM_AUDIT_WH_S` (ingest/app) / `TELECOM_AUDIT_WH_M` (heavy/Cortex queries)
- All required Snowflake settings are read via `require_env(...)` (raising `ConfigError` when missing).

---

## Event Hub Consumer Groups & Checkpoints

Each consumer group has a dedicated blob container pre-provisioned on the **EH checkpoint storage account** (`sa_eh`), separate from the function host storage (`AzureWebJobsStorage`).

> **Note:** The Azure Functions EventHub trigger currently uses `AzureWebJobsStorage` for checkpointing by default. The containers below are provisioned in `sa_eh` but are not yet the active checkpoint store — the Function host does not automatically redirect checkpointing based on an app setting. Explicitly wiring checkpoints to `sa_eh` requires a custom checkpoint store implementation or an Azure Functions extension feature not yet in use. Until that wiring is in place, `AzureWebJobsStorage` remains the checkpoint store.

| Consumer group | Container | Used by |
|---|---|---|
| `cg-sof-router` | `cg-sof-router` | `sof_consumer` |
| `cg-sof-bridge` | `cg-sof-bridge` | `bridge_sof` |
| `cg-sof-llm` | `cg-sof-llm` | `sof_analysis` |
| `cg-sof-result` | `cg-sof-result` | `sof_consumer_result` |

---

## Event Tagging Convention

All events must include a `tags` list as the routing discriminant:

```python
payload = {
    "tags": ["sof_analysis"],       # discriminant read by consumers
    "document_id": "...",
    "vendor_name": "...",
    "blob_path": "https://...",
    ...
}
```

Consumers filter on `payload.get("tags", [])` and skip events whose tags they don't handle.

---

## PDF Extraction Pattern

Small PDFs (≤ `LARGE_PDF_PAGE_THRESHOLD` pages, default 8):
- `src/shared/pdf_extract.py` → `prepare_pdf(pdf_bytes)` → returns `(kind, text, page_images)`

Large PDFs (`> LARGE_PDF_PAGE_THRESHOLD` pages) when `USE_DI_FOR_LARGE_PDFS=true` and DI is configured:
- `src/shared/di_extract.py` → `analyze_pdf(pdf_bytes, config)` + `analyze_result_to_text(result)`

Always check `di_configured()` before using Document Intelligence — it may not be configured in all environments.

---

## Terraform Patterns

### IaC conventions
All storage, Event Hub, Cosmos DB, and network patterns live under `infra/terraform/` using local modules.

### Storage accounts
Both `azurerm_storage_account` resources (function host `sa_func` and EH checkpoint `sa_eh`) must have:
```hcl
allow_nested_items_to_be_public  = false
public_network_access_enabled    = false
cross_tenant_replication_enabled = false
allowed_copy_scope               = "PrivateLink"
lifecycle { ignore_changes = [name] }
```

### Private endpoints
All private endpoints must have:
```hcl
lifecycle {
  ignore_changes = [name, subnet_id, private_service_connection[0].name]
}
```

### Event Hub namespace
```hcl
sku                           = "Premium"
public_network_access_enabled = false
identity { type = "SystemAssigned" }
lifecycle { ignore_changes = [maximum_throughput_units] }
```

### Individual Event Hubs
```hcl
lifecycle { ignore_changes = [partition_count] }
```

### Environment structure
- Each environment (`dev`, `stage`, `prod`) is a standalone root module under `infra/terraform/environments/`
- Shared function app config lives in `infra/terraform/modules/sa-function-app/`
- Changes to any environment must be mirrored to all three unless explicitly environment-specific

---

## Code Standards

### MANDATORY Requirements
1. **Every new function needs at least one unit test** — no exceptions
2. **No new `.md` files** unless explicitly requested
3. **All new HTTP endpoints need:**
   - Unit tests in `apps/function-app/tests/`
   - Documented in `docs/architecture/ARCHITECTURE.md`

### Function Module Pattern
Every function module must:
- Define a `bp = func.Blueprint()` at module level
- Import only from `src.shared` for cross-cutting concerns (auth, Snowflake, logging)
- Generate a `run_id = str(uuid.uuid4())` at the start of each invocation
- Use `log_info` / `log_error` (never `print`)
- Use `require_env()` for required environment variables

### Snowflake Query Pattern
- Always use parameterized queries (`%s` placeholders) — never string interpolation
- Always close `cursor` and `conn` in `finally` blocks
- Use `MERGE INTO` for upsert operations — never bare `INSERT` when idempotency matters

### Error Handling
- HTTP functions: return structured JSON error responses with appropriate status codes (400, 404, 422, 500)
- Event Hub consumers: log error and `continue` to the next event — never let one bad message kill the batch
- Use `ConfigError` (defined in `src/shared`) for missing required config

### ⚠️ MANDATORY: Event Hub Consumers Must Use the DLQ

Every new Event Hub consumer function **must** call `send_to_dlq` for any event that cannot be processed. This applies to:
- Unparseable / non-JSON payloads
- Missing required fields (e.g., `so_id`, `provider`, `customer`)
- Schema validation failures
- Any unrecoverable processing error where retrying the same event would always fail

**Pattern — apply this to every `event_hub_message_trigger` function:**

```python
from src.shared import log_error, send_to_dlq

for event in events:
    sequence_number = getattr(event, "sequence_number", None)
    try:
        body = event.get_body().decode("utf-8")
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        log_error("unparseable_event", exc=exc)
        send_to_dlq(
            original_payload={},
            source_pipeline="<function_name>",
            original_hub=os.environ.get("<EH_NAME_ENV_VAR>", ""),
            failure_reason=f"unparseable_body: {exc}",
            sequence_number=sequence_number,
        )
        continue

    if not isinstance(payload, dict):
        send_to_dlq(
            original_payload=payload,
            source_pipeline="<function_name>",
            original_hub=os.environ.get("<EH_NAME_ENV_VAR>", ""),
            failure_reason="non_dict_payload",
            sequence_number=sequence_number,
        )
        continue

    # --- validate required fields ---
    required = payload.get("required_field")
    if not required:
        send_to_dlq(
            original_payload=payload,
            source_pipeline="<function_name>",
            original_hub=os.environ.get("<EH_NAME_ENV_VAR>", ""),
            failure_reason="missing_required_field",
            sequence_number=sequence_number,
        )
        continue

    # --- happy path processing ---
```

**DLQ envelope shape** (written automatically by `send_to_dlq`):
```json
{
    "tags": ["sa_dlq"],
    "source_pipeline": "<function_name>",
    "original_hub": "<event-hub-name>",
    "failure_reason": "<reason string>",
    "sequence_number": 42,
    "original_payload": { ... }
}
```

**Required env vars** (provision alongside every new consumer):
- `SA_DLQ_EH_SEND_CONNECTION` — send-policy connection string for the DLQ Event Hub
- `SA_DLQ_EH_NAME` — DLQ Event Hub name

If these are not set, `send_to_dlq` logs the failure via `log_error` and drops silently — no exception is raised and the consumer continues processing.

### Naming Conventions
- Function names: `sa_func_*` (primary/HTTP), `sa_sub_*` (triggered/sub-functions)
- Consumer groups: `cg-{purpose}` (e.g., `cg-sof-router`)
- Storage containers: match consumer group names for checkpoint containers
- Snowflake tables: `SA_` prefix + `SCREAMING_SNAKE_CASE`
- Terraform resources: `sa_` prefix + snake_case description

### Code Comments — prefer self-documenting code
- **Self-documenting code over comments.** Convey intent through descriptive names for variables and functions. Do not narrate the code with comments.
- **Comment WHY, not WHAT.** Delete comments that restate what the code already says (e.g., `# House number: leading digits` above `house_number = ...`). Keep a comment only when it explains *why* — a non-obvious constraint, an edge-case guard, or a gotcha the code cannot express.
- **No WHAT-comment blocks.** A block of comments describing each step is a signal to improve names or split the logic — not to annotate it. If you feel the need to write one, rename instead.
- **Regex is self-documented by naming each alternative** as a variable (e.g., `state_and_zip = r"[a-z]{2}\s+\d{5}"`) rather than adding trailing `#` annotations to a single pattern.
- **Docstrings are not comment blocks.** A concise module/function docstring describing inputs, outputs, and contract is encouraged and does not count against the rules above.

---


## Environment Variables

### Required at runtime
```bash
# Snowflake (RSA key-pair)
SNOWFLAKE_ACCOUNT          # e.g. <orgname>-<account>
SNOWFLAKE_HOST             # e.g. <orgname>-<account>.snowflakecomputing.com
SNOWFLAKE_USER             # or SNOWFLAKE_USER_SECRET_NAME
SNOWFLAKE_PRIVATE_KEY      # or SNOWFLAKE_PRIVATE_KEY_SECRET_NAME (SNOWFLAKE-PKEY)
SNOWFLAKE_DATABASE         # e.g. TELECOM_AUDIT_DB_DEV
SNOWFLAKE_SCHEMA           # e.g. SERVICE_AGREEMENTS
SNOWFLAKE_WAREHOUSE        # e.g. TELECOM_AUDIT_WH_S or TELECOM_AUDIT_WH_M
SNOWFLAKE_ROLE             # e.g. TELECOM_AUDIT_DEV_ETL_ROLE

# Azure Storage
BLOB_ACCOUNT_NAME           # function storage account
SA_CONTRACTS_CONTAINER      # blob container for contract uploads
SA_ORDERFORMS_CONTAINER     # blob container for incoming order forms & invoices

# Azure Storage — host storage uses access key (not managed identity) to avoid blob trigger 403s on ASE
# The access key is passed via Terraform (storage_account_access_key); UAMI remains for app-level operations

# Event Hub
ANOMALY_EVENT_HUB_CONNECTION   ANOMALY_EVENT_HUB_NAME
SOF_EVENT_HUB_SEND_CONNECTION  SOF_EVENT_HUB_LISTEN_CONNECTION  SOF_EVENT_HUB_NAME
SOF_ANALYSIS_EH_SEND_CONNECTION  SOF_ANALYSIS_EH_LISTEN_CONNECTION  SOF_ANALYSIS_EH_NAME
INVENTORY_EVENT_HUB_SEND_CONNECTION  INVENTORY_EVENT_HUB_LISTEN_CONNECTION  INVENTORY_EVENT_HUB_NAME
INVENTORY_BRIDGED_EH_SEND_CONNECTION  INVENTORY_BRIDGED_EH_LISTEN_CONNECTION  INVENTORY_BRIDGED_EH_NAME
USAC_EVENT_HUB_SEND_CONNECTION  USAC_EVENT_HUB_LISTEN_CONNECTION  USAC_EVENT_HUB_NAME
SA_DLQ_EH_SEND_CONNECTION      SA_DLQ_EH_NAME

# Azure OpenAI
OPENAI_ENDPOINT            # https://<account>.openai.azure.com/
OPENAI_DEPLOYMENT_NAME
OPENAI_KEY_SECRET_NAME     # Key Vault secret name holding the API key
KEYVAULT_URL               # https://<vault>.vault.azure.net/
OPENAI_KEY                 # Key Vault reference (@Microsoft.KeyVault(...))

# Document Intelligence (optional — large PDF path)
AZURE_DI_ENDPOINT          AZURE_DI_API_KEY
AZURE_DI_API_VERSION       # 2024-11-30
AZURE_DI_MODEL             # prebuilt-layout
AZURE_DI_POLL_TIMEOUT_SEC  # 300
LARGE_PDF_PAGE_THRESHOLD   # 8
USE_DI_FOR_LARGE_PDFS      # true

# Key Vault
KEY_VAULT_NAME
```

---

## Standard HTTP Status Codes

| Code | When |
|---|---|
| 200 | Success with data |
| 201 | Resource created |
| 400 | Bad request / missing required fields |
| 404 | Not found |
| 422 | Validation/reconciliation failed (e.g., MRC totals don't sum) |
| 500 | Unhandled internal error |

---

## Deferred / Out of Scope

The following gaps are known and tracked — do not implement without an explicit story:

- **Event Hub namespace private endpoint** — already provisioned on `Premium` SKU (`evhns-*`); confirm target subnet sizing before enabling across new regions
- **Snowpark stored procedures** (`db/snowpark/`) — implemented (`sp_extract_service_order.py`, `sp_compare_invoice_to_contract.py`, `sp_detect_anomalies.py`) with unit test suite (`db/snowpark/tests/`)
- **Cortex Analyst semantic model** (`db/cortex/semantic_model.yaml`) — implemented and validated alongside `TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS`
