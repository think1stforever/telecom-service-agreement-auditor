# Healthcare Telecom Service Agreement Auditor

Production-grade **4-way telecom billing, contract, USAC Rural Health Care (RHC), and network QoE reconciliation platform** built for multi-site health systems on **Azure Functions**, **Snowflake Snowpark**, **Snowflake Cortex**, and **Terraform**.

Reconciles carrier invoices, deployed circuit inventory, federal USAC RHC subsidy disbursements, and observed clinical network telemetry against **Service Order Forms (SOFs)** (the contractual pricing authority for rates, locations, speeds, and handoffs) while surfacing SLA and terms-and-conditions drift against governing **Master Service Agreements (MSAs)**.

> **Plug-and-play open-source reference:** All organization-specific identifiers are parameterized, Terraform modules (`cosmos-container`, `sa-function-app`, `sa-dlq-alerts`) are 100% self-contained locally, and unit, Snowpark, DDL, and Terraform validation suites run completely offline without cloud credentials.

**Documentation:** [Architecture Overview](docs/architecture/ARCHITECTURE.md) · [Architecture Decision Records](docs/adr/README.md) · [Rule Inventory](docs/architecture/anomaly-rule-inventory.md) · [Platform Roadmap](docs/architecture/ROADMAP.md)

---

## Healthcare Telecom 4-Way Reconciliation

Every hospital, campus, and ambulatory clinic WAN/MAN circuit is evaluated continuously across **four reconciled state planes** plus **USAC RHC reimbursement compliance**:

```mermaid
flowchart LR
    subgraph FOUR["Four Reconciled States of a Healthcare Circuit"]
        E["EXPECTED<br/>Service Order Form<br/><i>contracted rate, speed & SLA</i>"]
        D["DEPLOYED<br/>Carrier Inventory<br/><i>provisioned circuit & status</i>"]
        C["CHARGED<br/>Carrier Invoice<br/><i>billed MRC, NRC & line items</i>"]
        O["OBSERVED<br/>healthcare-network-qoe<br/><i>utilization, availability & QoE</i>"]
    end

    E -. "divergence" .-> ANOM
    D -. "divergence" .-> ANOM
    C -. "divergence" .-> ANOM
    O -. "divergence" .-> ANOM

    ANOM["ANOMALY & GOVERNANCE<br/>(price variance · phantom/disconnected billing ·<br/>inventory drift · idle/SLA · USAC RHC)"]

    classDef active fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class E,D,C,O active
    class ANOM anom
```

```mermaid
flowchart LR
    UI["API / Portal Callers<br/>SOF PDFs & structured orders"] --> FA["Azure Function App<br/>ingest · Event Hub · Cosmos cache"]
    INV["Carrier Inventory &<br/>USAC RHC CSV/XLSX"] --> FA
    FA --> SF[("Snowflake TELECOM_AUDIT_DB<br/>4 Domain Schemas · Streams + Tasks<br/>SA_RULE_CONFIG · DATA_QUALITY_EXCEPTION")]
    QOE["healthcare-network-qoe<br/>QOE_LIVE_FEAT_SDWAN_LINK_5M<br/>QOE_DASHBOARD_LIVE_SCORE"] --> SF
    SF --> SP["Snowpark Engine<br/>sp_compare + sp_detect + four_way_rules"]
    SP --> LLM["Cortex COMPLETE<br/>narrative review + prompt_hash"]
    SP --> EH["Event Hub<br/>sa-anomalies & DLQ"]
    EH --> DISP["Dispute & Remediation<br/>Workflow"]
    SF --> CA["Cortex Analyst &<br/>Streamlit Anomaly Explorer"]

    style SF fill:#1971c2,color:#fff
    style SP fill:#4c6ef5,color:#fff
    style LLM fill:#4c6ef5,color:#fff
    style QOE fill:#0b6e4f,color:#fff
```

See [anomaly-detection-architecture.md](docs/architecture/anomaly-detection-architecture.md) for the Azure-vs-Snowflake boundary model and [anomaly-rule-inventory.md](docs/architecture/anomaly-rule-inventory.md) for rule-by-rule specifications.

---

## Architectural Decisions (`docs/adr/`)

All core architectural trade-offs and governance controls are formally captured in [docs/adr/](docs/adr/README.md) and implemented in code and DDL:

| ADR | Decision | Engineering Trade-Off |
|---|---|---|
| [ADR-001](docs/adr/ADR-001-domain-bounded-snowflake-schema-topology.md) | **Domain-Bounded 4-Schema Topology** (`SERVICE_AGREEMENTS`, `VENDOR_INVENTORY`, `USAC_RHC_SCHEMA`, `INVOICE_EXTRACT_SCHEMA`) + `DATA_QUALITY_EXCEPTION` + additive lineage/geocoding columns (`V1.0.61`) | Preserves zero-copy cross-schema SQL joins and least-privilege schema isolation while avoiding 5-schema medallion fragmentation |
| [ADR-002](docs/adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md) | **Snowflake Streams + Tasks + Single Engine** (`INVOICES_REF_ANOMALY_TASK` -> `SP_PROCESS_STREAM_ANOMALIES`) + synchronous `_HISTORY` snapshotting + HTTP replay | Guarantees writer-agnostic capture across `DEV`/`STAGE`/`PROD` with zero idle compute and retires overlapping exploratory SQL scripts |
| [ADR-003](docs/adr/ADR-003-configurable-severity-and-asymmetric-price-variance.md) | **Configurable Thresholds (`SA_RULE_CONFIG`) & Asymmetric Price Variance** (`5%/15%/30%/50%` overbilling escalation; `low` underbilling severity; flat `MRC`/`NRC` + `CHARGE_TYPE`) | Gives Finance full accrual visibility on underbilling without inflating `FAIL` dispute queues or requiring EAV joins |
| [ADR-004](docs/adr/ADR-004-hybrid-extraction-and-confidence-review-gates.md) | **Hybrid Extraction & Confidence Review Gates** (Azure DI/OpenAI + Cortex `COMPLETE`; weighted match confidence `>= 0.95`; extraction gate `< 0.95`; `_PROMPT_VERSION = "v2.0.0"` / `_PROMPT_HASH`) | Eliminates single-region Document AI lock-in while enforcing financial-grade confidence gates, deterministic audit lineage, and quarantine controls |
| [ADR-005](docs/adr/ADR-005-four-way-reconciliation-usac-and-telemetry-integration.md) | **Four-Way Reconciliation, USAC RHC Audit & QoE Telemetry** (`SA_TELEMETRY_OBSERVATION` + `four_way_rules.py` wired to [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe)) | Operationalizes `INVENTORY_DRIFT`, `DISCONNECTED_STILL_BILLED`, `IDLE_CIRCUIT`, `SLA_MISMATCH`, and 4 USAC reimbursement anomaly rules |

---

## Plug-and-Play Quickstart

### 1. Prerequisites
- Python **3.12** (with `uv` or `pip`)
- Terraform **>= 1.8.0** (verified with `1.11.4`, `azurerm ~> 4.0`)
- Azure subscription, Key Vault, Event Hubs, Cosmos DB, Azure OpenAI deployment, and (optional) Azure Document Intelligence
- Snowflake account with `TELECOM_AUDIT_DB_{DEV,STAGE,PROD}`, warehouses (`TELECOM_AUDIT_WH_S` / `TELECOM_AUDIT_WH_M`), and schemachange/ETL roles
- Optional companion observability stack: [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe) feeding `SA_TELEMETRY_OBSERVATION`

### 2. Local Configuration
Copy the provided environment templates and populate target placeholders:

```bash
cp .env.example .env
cp apps/function-app/local.settings.json.example apps/function-app/local.settings.json
cp db/admin/env_reset/.env.example db/admin/env_reset/.env
cp infra/terraform/environments/dev/terraform.tfvars.example infra/terraform/environments/dev/terraform.tfvars
```

### 3. Azure Infrastructure (`infra/terraform/`)
All Terraform modules under `infra/terraform/modules/` are self-contained:
1. Configure `infra/terraform/shared.tfvars` and `infra/terraform/backend-config/{dev,stage,prod}.backend.hcl`.
2. Populate `infra/terraform/environments/{dev,stage,prod}/terraform.tfvars`.
3. Validate and deploy:
   ```bash
   cd infra/terraform
   terraform fmt -recursive -check
   cd environments/dev
   terraform init -backend=false && terraform validate
   ```

### 4. Snowflake Setup (`db/`)
1. Provision database, warehouses, and RBAC roles following [snowflake_role_management_standards.md](docs/standards/snowflake_role_management_standards.md) and [snowflake-role-hierarchy.md](docs/guides/snowflake-role-hierarchy.md).
2. Deploy **schemachange** migrations (`V1.0.0`–`V1.0.61` and `R__canonical_circuit_views.sql`):
   ```bash
   cd db
   schemachange deploy --config-folder . \
     --snowflake-account "$SNOWFLAKE_ACCOUNT" \
     --snowflake-user "$SNOWFLAKE_USER" \
     --snowflake-database "TELECOM_AUDIT_DB_DEV" \
     --snowflake-schema "SERVICE_AGREEMENTS" \
     --snowflake-warehouse "TELECOM_AUDIT_WH_S" \
     --snowflake-role "TELECOM_AUDIT_DEV_ADMIN_ROLE" \
     --vars '{"database":"TELECOM_AUDIT_DB_DEV","schema":"SERVICE_AGREEMENTS","vendor_inventory_schema":"VENDOR_INVENTORY","invoice_extract_schema":"INVOICE_EXTRACT_SCHEMA","etl_role":"TELECOM_AUDIT_DEV_ETL_ROLE","ddl_role":"TELECOM_AUDIT_DEV_ADMIN_ROLE"}'
   ```
3. See [sample_service_order_extract.json](examples/sample_service_order_extract.json) for a sanitized SOF payload, plus [usac-rhc-ingestion.md](docs/guides/usac-rhc-ingestion.md) and [llm-invoice-ingestion.md](docs/guides/llm-invoice-ingestion.md) for ingestion guides.

### 5. Companion Network Telemetry Integration (`healthcare-network-qoe`)
The **Observed** pillar integrates directly with the companion open-source repository **[`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe)**:
- `HEALTH_OPS_DB.STG_OBSERVE.QOE_LIVE_FEAT_SDWAN_LINK_5M` provides 5-minute link availability (`link_up`, `link_silent`, `link_state`), poll counts, and latency/jitter/loss telemetry.
- `HEALTH_OPS_DB.STG_OBSERVE.QOE_DASHBOARD_LIVE_SCORE` provides calibrated 0–10 composite `QOE_SCORE` and component scores (`CONNECTIVITY_SCORE`, `NETWORK_QUALITY_SCORE`).
- Summaries land in `SERVICE_AGREEMENTS.SA_TELEMETRY_OBSERVATION` and join against `V_CIRCUIT_MASTER` and `SA_SERVICE_INSTANCE` on `normalized_circuit_id`, driving `IDLE_CIRCUIT` (`<= 1.0%` utilization over `30` days) and `SLA_MISMATCH` (`mean_qoe_score < 6.0` floor) detection in `four_way_rules.py`.

### 6. GitHub Actions Variables & Secrets
- **Variables (`vars.*`):** `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `AZURE_DEV_SUBSCRIPTION_ID`, `AZURE_STAGE_SUBSCRIPTION_ID`, `AZURE_PROD_SUBSCRIPTION_ID`, `AZURE_RESOURCE_GROUP`, `AZURE_FUNCTIONAPP_NAME`, `TFSTATE_STORAGE_ACCOUNT`, `SNOWFLAKE_ACCOUNT`.
- **Secrets (`secrets.*`):** `SNOWFLAKE_DDL_USERNAME_NONPROD`, `SNOWFLAKE_DDL_PKEY_NONPROD`, `SNOWFLAKE_DDL_USERNAME_PROD`, `SNOWFLAKE_DDL_PKEY_PROD`.

---

## Local Testing & Offline Verification

All lint, unit, Snowpark, DDL, and Terraform checks run offline using mocks and static assertions — **no live Azure or Snowflake credentials required**:

```bash
# 1. Function App lint & unit suite
cd apps/function-app
pip install -r requirements.txt pytest flake8
flake8 .
pytest

# 2. Snowflake DDL, governance schema, env_reset & Snowpark rule tests
cd ../../db
pip install -r requirements.txt pytest flake8
flake8 .
pytest

# 3. Terraform formatting & validation
cd ../infra/terraform
terraform fmt -recursive -check
cd environments/dev && terraform init -backend=false && terraform validate
```

---

## CI/CD Workflows (`.github/workflows/`)

| Workflow | File | Trigger | Purpose |
|---|---|---|---|
| **CI** | `ci.yml` | PR & push to `main` | Runs `flake8 .` and `pytest` (`apps/function-app` & `db`), plus `terraform fmt` and `validate` across `dev`/`stage`/`prod` |
| **Terraform Plans** | `terraform_plan.yml` | PRs touching `infra/terraform/**` | Computes environment Terraform plans and posts PR diff summaries |
| **Terraform Deploy** | `terraform_apply.yml` | Push to `main` or manual dispatch | Applies Azure infrastructure across `dev`/`stage`/`prod` with approval gates |
| **Deploy Function App** | `deploy_function_app.yml` | Push to `main` (`apps/`) or manual dispatch | Packages and deploys Python 3.12 Function App |
| **Promote to Stage & Prod** | `release_function_app.yml` | GitHub Release publish | Promotes validated dev artifact through `stage -> prod` |
| **Snowflake Schema** | `deploy_snowflake_schema.yml` | Push to `main` (`db/migrations/`) or dispatch | Executes `schemachange` dry-run plans on PRs and applies migrations per environment |

---

## Repository Structure

```text
.github/
  copilot-instructions.md             Engineering conventions & AI agent guardrails
  workflows/                          CI/CD pipelines
apps/function-app/                    Azure Functions (Python 3.12 v2 blueprint model)
  function_app.py                     Registers all 21 blueprints
  src/functions/                      HTTP, Blob, Timer, and Event Hub handlers + domain parsers
  src/shared/                         Snowflake RSA, Key Vault, Blob, Cosmos, DLQ, OTel, PDF/DI helpers
  tests/                              Offline pytest suite
db/                                   Snowflake DDL, migrations, Snowpark, Cortex, Streamlit
  migrations/                         schemachange versioned (V1.0.0–V1.0.61) & repeatable (R__) scripts
  schema/                             Reference DDL scripts (001–041)
  snowpark/procedures/                sp_compare_invoice_to_contract.py, sp_detect_anomalies.py,
                                      four_way_rules.py, sp_extract_service_order.py, sp_process_stream_anomalies.py
  snowpark/tests/                     Offline Snowpark unit suite
  cortex/semantic_model.yaml          Cortex Analyst semantic layer
  streamlit/                          Streamlit in Snowflake Anomaly Explorer
  admin/env_reset/                    Safe non-prod Snowflake/Cosmos/Blob reset CLI + tests
  tests/                              DDL, migration, governance, ASCII-only, and workflow tests
docs/
  adr/                                Architecture Decision Records (ADR-001 through ADR-005)
  architecture/                       ARCHITECTURE.md, ROADMAP.md, circuit-connection-key.md, anomaly-*, native spec
  guides/                             usac-rhc-ingestion.md, llm-invoice-ingestion.md, snowflake-role-hierarchy.md
  standards/                          Snowflake ingestion & role-management standards
examples/
  sample_service_order_extract.json   Sanitized SOF extraction payload example
infra/
  scripts/verify-blob-rbac.ps1        RBAC verification helper
  terraform/                          Self-contained modules (cosmos-container, sa-function-app, sa-dlq-alerts) + envs
test/api-test/                        HTTP client test collection & environment template
```

### Function App Modules (`apps/function-app/src/functions/`)

| Module | Deployed Name | Trigger | Consumer Group | Purpose |
|---|---|---|---|---|
| `func_main.py` | `sa_func_main` | HTTP `GET\|POST /api/sa_func_main/{*path}` | — | Health, SAS mint (`POST /orderforms/sas`), anomaly/charge/cost-history/SO/historical queries |
| `ingest_contract.py` | `sa_sub_ingest_contract` | Blob (`sa-orderforms/incoming/pdf/{name}`) | — | SOF PDF intake -> `IngestSOF` event |
| `contract_store_scan.py` | `sa_sub_contract_store_scan` | Timer | — | External contract repository scanner emitting `IngestSOF` events |
| `upload_orderform.py` | `sa_sub_upload_orderform` | HTTP `POST /api/sa_sub_upload_orderform` | — | Upload SOF PDF to `sa-orderforms/incoming/pdf/{vendor}/{file}.pdf` |
| `ingest_service_order.py` | `sa_sub_ingest_service_order` | HTTP | — | Structured service-order ingest -> Snowflake |
| `ingest_inventory.py` | `sa_sub_ingest_inventory` | Blob (`{INVENTORY_CONTAINER}/incoming/csv/{name}`) | — | CSV/XLSX carrier inventory -> `IngestInventory` event |
| `ingest_usac.py` | `sa_sub_ingest_usac` | Blob (`{USAC_CONTAINER}/incoming/{name}`) | — | USAC RHC report CSV/XLSX -> `IngestUSAC` event |
| `bridge_invoice.py` | `sa_sub_bridge_invoice` | Blob (`sa-orderforms/incoming/{name}`) | — | Invoice JSON -> `INVOICES_REF` + historical queue |
| `bridge_inventory.py` | `sa_sub_bridge_inventory` | Event Hub | `%INVENTORY_EVENT_HUB_CONSUMER_GROUP%` | `IngestInventory` -> `VENDOR_INVENTORY.SERVICE_INVENTORY` + Cosmos `inventory` + `InventoryBridged` |
| `bridge_inventory_cosmos.py` | `sa_sub_bridge_inventory_cosmos` | Event Hub | `%INVENTORY_BRIDGED_EH_CONSUMER_GROUP%` | `InventoryBridged` snapshot logging/Cosmos hook |
| `bridge_service_orders_cosmos.py` | `sa_sub_bridge_service_orders_cosmos` | Event Hub | `%SERVICE_ORDERS_COSMOS_EH_CONSUMER_GROUP%` | `SOFExtracted` -> Cosmos `service-orders` container |
| `bridge_usac.py` | `sa_sub_bridge_usac` | Event Hub | `%USAC_EVENT_HUB_CONSUMER_GROUP%` | `IngestUSAC` -> `USAC_RHC_SCHEMA` + Cosmos `usac-credits` |
| `detect_invoice_anomalies.py` | `sa_sub_trigger_analysis` | HTTP `POST /api/sa_sub_trigger_analysis` | — | Synchronous Snowpark comparison + anomaly replay |
| `publish_anomaly.py` | `sa_sub_publish_anomaly` | HTTP | — | Publish detected anomaly rows to `sa-anomalies` Event Hub |
| `sof_consumer.py` | `sa_sub_sof_consumer` | Event Hub | `cg-sof-router` | Route SOF payload by file type -> analysis hub |
| `sof_analysis.py` | `sa_sub_sof_analysis` | Event Hub | `cg-sof-llm` | Document Intelligence / pdfplumber + Azure OpenAI SOF extraction |
| `sof_consumer_result.py` | `sa_sub_sof_consumer_result` | Event Hub | `cg-sof-result` | Re-stamp extraction output as `SOFExtracted` |
| `sof_pdf_json_trigger.py` | `sa_sub_sof_pdf_json_trigger` | Blob (`sa-orderforms/processed/pdf-json/{name}`) | — | Emits pointer event for extracted SOF JSON blobs |
| `bridge_sof.py` | `sa_sub_bridge_sof` | Event Hub | `cg-sof-bridge` | `SOFExtracted` -> `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION` |
| `historical_line_item_scan.py` | `sa_sub_historical_line_item_scan` | Timer | — | Trailing 12-month historical line-item scan & leased reconciliation |
| `historical_outbox_publisher.py` | `sa_sub_historical_outbox_publisher` | Timer | — | Publish historical findings from Snowflake outbox to Event Hub |
| `apex_fiber_invoice.py` | _(domain module)_ | — | — | Reference fiber-carrier PDF invoice line-item & monthly allocation parser |
| `inventory.py` | _(domain module)_ | — | — | Carrier inventory CSV/XLSX normalization & Snowflake `MERGE` builder |
| `usac.py` | _(domain module)_ | — | — | USAC RHC credit parsing, SHA-256 hashing & Snowflake `MERGE` builder |

---

## Snowflake Database Layout (`TELECOM_AUDIT_DB_{ENV}`)

- **`SERVICE_AGREEMENTS`:**
  - Core & governance tables: `CONTRACTS`, `SA_DOCUMENT`, `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION`, `SA_SERVICE_INSTANCE`, `INVOICES_REF`, `SA_INVOICE_CHARGE`, `ANOMALIES`, `SA_RULE_CONFIG`, `DATA_QUALITY_EXCEPTION`, `SA_TELEMETRY_OBSERVATION`, 6 temporal `*_HISTORY` tables, and `SA_HIST_*` ledger/outbox tables.
  - Automated stream/task pipeline (`V1.0.2`, `V1.0.9`, `V1.0.12`): `INVOICES_REF_STREAM` + `LLM_INVOICE_*_STREAM` -> `INVOICES_REF_ANOMALY_TASK` -> `SP_PROCESS_STREAM_ANOMALIES` -> `SP_COMPARE_INVOICE_TO_CONTRACT` & `SP_DETECT_ANOMALIES`.
  - Canonical views (`R__canonical_circuit_views.sql`): `V_CIRCUIT_INVENTORY`, `V_INVOICE_LINE`, `V_CIRCUIT_ORDER_XREF`, `V_CIRCUIT_MASTER`, `V_CIRCUIT_UNMATCHED`, `V_CIRCUIT_COVERAGE`.
- **`VENDOR_INVENTORY`:** `SERVICE_INVENTORY`, `SOF_CIRCUIT_INVENTORY_XREF`.
- **`USAC_RHC_SCHEMA`:** `USAC_FRN`, `USAC_HCP`, `USAC_CREDIT`.
- **`INVOICE_EXTRACT_SCHEMA`:** `LLM_INVOICE_EXTRACT`, `LLM_INVOICE_LINE`.

---

## Runtime Environment Variables

| Group | Key Variables |
|---|---|
| **Snowflake** | `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_HOST`, `SNOWFLAKE_DATABASE`, `SNOWFLAKE_SCHEMA`, `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_ROLE`, `SNOWFLAKE_USER` / `SNOWFLAKE_USER_SECRET_NAME`, `SNOWFLAKE_PRIVATE_KEY` / `SNOWFLAKE_PRIVATE_KEY_SECRET_NAME` |
| **Storage** | `BLOB_ACCOUNT_NAME`, `SA_ORDERFORMS_CONTAINER`, `SA_CONTRACTS_CONTAINER`, `INVENTORY_CONTAINER`, `USAC_CONTAINER` |
| **Event Hubs** | `ANOMALY_EVENT_HUB_*`, `SOF_EVENT_HUB_*`, `SOF_ANALYSIS_EH_*`, `INVENTORY_EVENT_HUB_*`, `INVENTORY_BRIDGED_EH_*`, `USAC_EVENT_HUB_*`, `SA_DLQ_EH_*` |
| **Cosmos DB** | `COSMOS_URL`, `COSMOS_KEY`, `COSMOS_DATABASE_NAME` (`telecom_audit`) |
| **Azure OpenAI & DI** | `OPENAI_ENDPOINT`, `OPENAI_DEPLOYMENT_NAME`, `OPENAI_KEY_SECRET_NAME`, `KEYVAULT_URL`, `OPENAI_KEY`, `AZURE_DI_ENDPOINT`, `AZURE_DI_API_KEY`, `LARGE_PDF_PAGE_THRESHOLD`, `USE_DI_FOR_LARGE_PDFS` |
| **Telemetry & Auth** | `APPLICATIONINSIGHTS_CONNECTION_STRING`, `AZURE_CLIENT_ID` |

See `.env.example` and `apps/function-app/local.settings.json.example` for copy-ready configuration templates.

---

## License

Licensed under the [MIT License](LICENSE).
