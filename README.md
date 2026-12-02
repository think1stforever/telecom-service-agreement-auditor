# Telecom Service Agreement Auditor

Healthcare network operations & telecom billing anomaly detection platform (**Telecom Audit Portal**). Reconciles carrier invoices, deployed circuit inventory, and Network Telemetry utilization against **Service Order Forms (SOFs)** (the contractual pricing authority for rates, locations, speeds, and feeds) and surfaces SLA / T&C drift relative to governing Master Service Agreements (MSAs).

> **Plug-and-play ready:** All organization-specific identifiers are parameterized, Terraform modules (`modules/cosmos-container/`, `modules/sa-function-app/`, `modules/sa-dlq-alerts/`) are 100% self-contained locally, and unit/DDL test suites run offline with zero cloud credentials required.

See [ROADMAP.md](docs/architecture/ROADMAP.md) for deployment status and [SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md](docs/architecture/SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md) for the target Snowflake-native architecture specification.

---

## Healthcare Telecom 4-Way Reconciliation

Anomaly detection compares **four views of the same healthcare WAN/MAN circuit** and flags every place those views disagree (price variance, phantom billing, bandwidth mismatch, orphan circuits, SLA/term drift, USAC RHC subsidy misattribution, and idle-circuit waste):

```mermaid
flowchart LR
    subgraph FOUR["Four states of one healthcare telecom circuit"]
        E["EXPECTED<br/>Service Order Form<br/><i>what was contracted</i>"]
        D["DEPLOYED<br/>Carrier Inventory<br/><i>what is provisioned</i>"]
        C["CHARGED<br/>Carrier Invoice<br/><i>what is billed</i>"]
        O["OBSERVED<br/>Network Telemetry<br/><i>is it actively utilized</i>"]
    end

    E -. "divergence" .-> ANOM
    D -. "divergence" .-> ANOM
    C -. "divergence" .-> ANOM
    O -. "divergence" .-> ANOM

    ANOM["ANOMALY<br/>(expected vs deployed vs charged vs observed)"]

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef future fill:#6b7280,stroke:#374151,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class E,C have
    class D,O future
    class ANOM anom
```

> **Green** = active in v1 pipeline | **Grey** = schema-ready / telemetry integration hook | **Amber** = reconciled anomaly output

```mermaid
flowchart LR
    A[Telecom Audit Portal UI<br/>upload contract / SOF] --> B[Azure Function App<br/>ingest + Event Hub bridge]
    B --> C[(Snowflake<br/>SA_SERVICE_ORDER · SA_ORDER_SERVICE<br/>INVOICES_REF · SA_INVOICE_CHARGE · ANOMALIES)]
    D[Invoice Extraction / Carrier CSV<br/>Event Hub / Blob] --> B
    C --> E[Snowpark Python<br/>compare + classify]
    E --> F[Cortex LLM<br/>unstructured term review]
    E --> G[Event Hub<br/>sa-anomalies]
    G --> H[Dispute Workflow<br/>downstream consumer]
    C --> I[Cortex Analyst<br/>semantic layer for Portal UI]
    O[Network Telemetry<br/>utilization metrics] -.-> E

    style C fill:#1971c2,color:#fff
    style E fill:#4c6ef5,color:#fff
    style F fill:#4c6ef5,color:#fff
```

See [anomaly-detection-architecture.md](docs/architecture/anomaly-detection-architecture.md) for detailed pipeline diagrams and [anomaly-rule-inventory.md](docs/architecture/anomaly-rule-inventory.md) for rule definitions.

---

## Plug-and-Play Quickstart

### 1. Prerequisites
- Python **3.12** (with `uv` or `pip`)
- Terraform **>= 1.8.0** (verified with `1.11.4`, `azurerm ~> 4.0`)
- Azure subscription + Key Vault + OpenAI deployment + (optional) Azure Document Intelligence
- Snowflake account with database (`TELECOM_AUDIT_DB_{DEV,STAGE,PROD}`), warehouse (`TELECOM_AUDIT_WH_S` / `TELECOM_AUDIT_WH_M`), and schemachange/ETL roles
- Optional: Network Telemetry connector feeding utilization metrics for `IDLE_CIRCUIT` detection

### 2. Local Configuration (`.env` and `local.settings.json`)
Copy the provided templates and populate your target environment values:

```bash
cp .env.example .env
cp apps/function-app/local.settings.json.example apps/function-app/local.settings.json
cp db/admin/env_reset/.env.example db/admin/env_reset/.env
```

For Terraform deployments, copy the environment template and configure your backend state storage:

```bash
cp infra/terraform/environments/dev/terraform.tfvars.example infra/terraform/environments/dev/terraform.tfvars
```

### 3. Azure Setup (`infra/terraform/`)
All Terraform modules are self-contained under `infra/terraform/modules/`:
1. Edit `infra/terraform/shared.tfvars` (`tenant_id`, Key Vault / ASE placeholders as needed).
2. Configure `infra/terraform/backend-config/{dev,stage,prod}.backend.hcl` with your Terraform state storage account and subscription ID.
3. Populate `infra/terraform/environments/{dev,stage,prod}/terraform.tfvars` (copy from `terraform.tfvars.example`).
4. Validate & deploy:
   ```bash
   cd infra/terraform
   terraform fmt -recursive -check
   cd environments/dev
   terraform init -backend=false && terraform validate
   ```

### 4. Snowflake Setup (`db/`)
1. Provision database, roles, and warehouses following [snowflake_role_management_standards.md](docs/standards/snowflake_role_management_standards.md) and [dev-role-hierarchy-reference.md](docs/plans/dev-role-hierarchy-reference.md).
2. Run **schemachange** migrations under `db/migrations/` (or emergency DDL under `db/schema/`):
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
3. See [VENDOR_ONBOARDING_EXAMPLE.md](docs/VENDOR_ONBOARDING_EXAMPLE.md) for onboarding a sample carrier dataset (`Apex Fiber`) and [sample_service_order_extract.json](examples/sample_service_order_extract.json) for an illustrative SOF payload.

### 5. Network Telemetry Integration Hook
Circuit utilization observations join against `V_CIRCUIT_MASTER` and `SERVICE_INVENTORY` on normalized `CIRCUIT_ID` via the Network Telemetry ingestion stream (schema specification in [SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md](docs/architecture/SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md)), surfacing zero-traffic or chronically underutilized hospital circuits alongside billing anomalies.

### 6. GitHub Actions Variables & Secrets
To enable the workflows in `.github/workflows/`:
- **Repository/Environment Variables (`vars.*`):** `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `AZURE_DEV_SUBSCRIPTION_ID`, `AZURE_STAGE_SUBSCRIPTION_ID`, `AZURE_PROD_SUBSCRIPTION_ID`, `AZURE_RESOURCE_GROUP`, `AZURE_FUNCTIONAPP_NAME`, `TFSTATE_STORAGE_ACCOUNT`, `SNOWFLAKE_ACCOUNT`.
- **Secrets (`secrets.*`):** `SNOWFLAKE_DDL_USERNAME_NONPROD`, `SNOWFLAKE_DDL_PKEY_NONPROD`, `SNOWFLAKE_DDL_USERNAME_PROD`, `SNOWFLAKE_DDL_PKEY_PROD`.

---

## Local Testing & Verification

All unit and schema tests use mocks / static SQL assertions -- **no live Azure or Snowflake connection is required**:

```bash
# 1. Function App lint & unit tests
cd apps/function-app
pip install -r requirements.txt pytest flake8
flake8 .
pytest

# 2. Snowflake DDL, env_reset & Snowpark procedure tests
cd ../../db
pip install -r requirements.txt pytest flake8
flake8 .
pytest

# 3. Terraform formatting & module validation
cd ../infra/terraform
terraform fmt -recursive -check
cd environments/dev && terraform init -backend=false && terraform validate
```

---

## Workflows

| Workflow | File | Trigger | What it does |
|---|---|---|---|
| **CI** | `ci.yml` | Every PR | `flake8 .`, `pytest` (`apps/function-app` & `db`), `terraform fmt` + `validate` for `dev`/`stage`/`prod` |
| **Terraform Deploy** | `terraform_apply.yml` | Push to `main` (infra paths) or `workflow_dispatch` | Plan + apply Azure infra for `dev`/`stage`/`prod` with approval gates |
| **Terraform Plans** | `terraform_plan.yml` | PRs touching `infra/terraform/**` | Runs environment plans and posts PR diff summaries |
| **Deploy Function App** | `deploy_function_app.yml` | Push to `main` (`apps/`) or `workflow_dispatch` | Builds Python zip package and deploys to Azure Function App |
| **Promote to Stage & Prod** | `release_function_app.yml` | GitHub Release publish | Promotes a dev-tested build run ID through `stage -> prod` after schema migration |
| **Snowflake Schema** | `deploy_snowflake_schema.yml` | Push to `main` (`db/migrations/`) or `workflow_dispatch` | Runs `schemachange` plan & apply against Snowflake |

### Approval gates

| Environment | Terraform apply | Function App deploy | Snowflake schema |
|---|---|---|---|
| **dev** | Auto on merge | Auto on merge | Auto on merge |
| **stage** | Required reviewers (GitHub Environment) | same | same |
| **prod** | Required reviewers (GitHub Environment) | same | same |

---

## Repository Structure

```
.github/
  workflows/                    CI/CD pipelines
apps/function-app/              Azure Functions (Python v2 blueprint model)
  function_app.py               Registers every function blueprint
  src/functions/                One module per function (HTTP, Blob, Timer, Event Hub)
  src/shared/                   Shared utilities (Snowflake, Azure auth, Event Hub, telemetry)
  tests/                        Offline pytest unit suite
db/                             Snowflake DDL, migrations, Snowpark, Streamlit, tooling
  migrations/                   schemachange versioned migrations (V = once, R = repeatable)
  schema/                       Reference DDL scripts
  schemachange.yml              schemachange configuration
  snowpark/                     Snowpark stored procedures + unit tests
  cortex/                       Cortex Analyst semantic model
  streamlit/                    Anomaly Explorer Streamlit app
  admin/env_reset/              Safe non-prod Snowflake/Cosmos/Blob reset CLI + tests
  tests/                        Schema DDL, ASCII-only, and workflow assertion tests
docs/
  architecture/                 Architecture, roadmap, connection key, rule inventory, native spec
  plans/                        Phased rollout guides & role hierarchy reference
  standards/                    Snowflake ingestion & role-management standards
  VENDOR_ONBOARDING_EXAMPLE.md  Sample carrier onboarding walkthrough
examples/
  sample_service_order_extract.json  Sanitized SOF extraction JSON example
infra/
  scripts/verify-blob-rbac.ps1  RBAC verification helper
  terraform/
    backend-config/             Azure Storage backend configs (dev/stage/prod)
    environments/{dev,stage,prod}/  Root Terraform configs + tfvars templates
    modules/
      cosmos-container/         Self-contained Azure Cosmos DB SQL database/container module
      sa-function-app/          Function App, Event Hubs, Storage, Key Vault wiring
      sa-dlq-alerts/            Dead-letter queue spike alert rules
plans/                          Testing plans
test/api-test/                  HTTP client test requests & sample environment file
```

### Function App Modules (`apps/function-app/src/functions/`)

| Module | Deployed name | Trigger | Consumer group | Purpose |
|---|---|---|---|---|
| `func_main.py` | `sa_func_main` | HTTP `GET\|POST /api/sa_func_main/{*path}` | -- | Health, SAS mint (`POST /orderforms/sas`), anomaly & SO query, historical findings API |
| `ingest_contract.py` | `sa_sub_ingest_contract` | Blob (`sa-orderforms/incoming/pdf/{name}`) | -- | Contract/SOF PDF routing + `IngestSOF` event |
| `contract_store_scan.py` | `sa_sub_contract_store_scan` | Timer | -- | Contract Store scanner for Apex Fiber SOFs |
| `upload_orderform.py` | `sa_sub_upload_orderform` | HTTP `POST /api/sa_sub_upload_orderform` | -- | Upload SOF PDF to `sa-orderforms/incoming/pdf/{vendor}/{file}.pdf` |
| `ingest_service_order.py` | `sa_sub_ingest_service_order` | HTTP | -- | Structured service-order ingest -> Snowflake |
| `ingest_inventory.py` | `sa_sub_ingest_inventory` | Blob (`{INVENTORY_CONTAINER}/incoming/csv/{name}`) | -- | CSV/XLSX carrier inventory -> `IngestInventory` event |
| `ingest_usac.py` | `sa_sub_ingest_usac` | Blob (`{USAC_CONTAINER}/incoming/{name}`) | -- | USAC RHC report CSV/XLSX -> `IngestUSAC` event |
| `bridge_invoice.py` | `sa_sub_bridge_invoice` | Blob (`sa-orderforms/incoming/{name}`) | -- | Invoice JSON -> `INVOICES_REF` in Snowflake |
| `bridge_inventory.py` | `sa_sub_bridge_inventory` | Event Hub | `%INVENTORY_EVENT_HUB_CONSUMER_GROUP%` | `IngestInventory` -> `VENDOR_INVENTORY.SERVICE_INVENTORY` + `InventoryBridged` |
| `bridge_inventory_cosmos.py` | `sa_sub_bridge_inventory_cosmos` | Event Hub | `%INVENTORY_BRIDGED_EH_CONSUMER_GROUP%` | `InventoryBridged` -> Cosmos `inventory` container |
| `bridge_service_orders_cosmos.py` | `sa_sub_bridge_service_orders_cosmos` | Event Hub | `%SERVICE_ORDERS_COSMOS_EH_CONSUMER_GROUP%` | SOF/order events -> Cosmos `service-orders` container |
| `bridge_usac.py` | `sa_sub_bridge_usac` | Event Hub | `%USAC_EVENT_HUB_CONSUMER_GROUP%` | `IngestUSAC` -> `USAC_RHC_SCHEMA.{USAC_FRN,USAC_HCP,USAC_CREDIT}` |
| `detect_invoice_anomalies.py` | `sa_sub_trigger_analysis` | HTTP `POST /api/sa_sub_trigger_analysis` | -- | Compare invoice to contract and detect billing anomalies |
| `publish_anomaly.py` | `sa_sub_publish_anomaly` | HTTP | -- | Publish detected anomaly to Event Hub |
| `sof_consumer.py` | `sa_sub_sof_consumer` | Event Hub | `cg-sof-router` | Route SOF blob by file type -> analysis hub |
| `sof_analysis.py` | `sa_sub_sof_analysis` | Event Hub | `cg-sof-llm` | Azure OpenAI SOF extraction -> `sof_analysis_result` event |
| `sof_consumer_result.py` | `sa_sub_sof_consumer_result` | Event Hub | `cg-sof-result` | Forward LLM result as `SOFExtracted` |
| `sof_pdf_json_trigger.py` | `sa_sub_sof_pdf_json_trigger` | Blob (`sa-orderforms/processed/pdf-json/{name}`) | -- | PDF-extracted JSON blob -> emits SOF analysis event |
| `bridge_sof.py` | `sa_sub_bridge_sof` | Event Hub | `cg-sof-bridge` | `SOFExtracted` -> `SA_SERVICE_ORDER` / `SA_ORDER_SERVICE` / `SA_LOCATION` |
| `historical_line_item_scan.py` | `sa_sub_historical_line_item_scan` | Timer | -- | Historical line-item scan & pseudonymized reconciliation |
| `historical_outbox_publisher.py` | `sa_sub_historical_outbox_publisher` | Timer | -- | Publish historical findings from Snowflake outbox to Event Hub |
| `apex_fiber_invoice.py` | _(domain module)_ | -- | -- | Carrier PDF invoice line-item & monthly allocation parser |
| `inventory.py` | _(domain module)_ | -- | -- | CSV/XLSX parse, normalization, and Snowflake MERGE logic |
| `usac.py` | _(domain module)_ | -- | -- | USAC RHC parsing, normalization, and MERGE logic |

---

## Snowflake Database Layout (`TELECOM_AUDIT_DB_{ENV}`)

### `SERVICE_AGREEMENTS` -- core tables & reconciliation views
- **Tables:** `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION`, `SA_SERVICE_INSTANCE`, `ANOMALIES`, `INVOICES_REF`, `SA_DOCUMENT`, `SA_INVOICE_CHARGE`, `CONTRACTS`
- **Auto-trigger stream/task (V1.0.2 -- V1.0.9):** `INVOICES_REF_STREAM` -> `INVOICES_REF_ANOMALY_TASK` -> `sp_process_stream_anomalies` -> `sp_compare_invoice_to_contract` & `sp_detect_anomalies`
- **Canonical circuit views (`R__canonical_circuit_views.sql`):** `V_CIRCUIT_INVENTORY`, `V_INVOICE_LINE`, `V_CIRCUIT_ORDER_XREF`, `V_CIRCUIT_MASTER`, `V_CIRCUIT_UNMATCHED`, `V_CIRCUIT_COVERAGE`

### `VENDOR_INVENTORY`, `USAC_RHC_SCHEMA`, `INVOICE_EXTRACT_SCHEMA`
- `VENDOR_INVENTORY.SERVICE_INVENTORY`, `SOF_CIRCUIT_INVENTORY_XREF`
- `USAC_RHC_SCHEMA.{USAC_FRN, USAC_HCP, USAC_CREDIT}`
- `INVOICE_EXTRACT_SCHEMA.{LLM_INVOICE_EXTRACT, LLM_INVOICE_LINE}`

---

## Runtime Environment Variables

| Group | Key Variables |
|---|---|
| **Snowflake** | `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_HOST`, `SNOWFLAKE_DATABASE`, `SNOWFLAKE_SCHEMA`, `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_ROLE`, `SNOWFLAKE_USER` / `SNOWFLAKE_USER_SECRET_NAME`, `SNOWFLAKE_PRIVATE_KEY` / `SNOWFLAKE_PRIVATE_KEY_SECRET_NAME` |
| **Storage** | `BLOB_ACCOUNT_NAME`, `SA_ORDERFORMS_CONTAINER`, `SA_CONTRACTS_CONTAINER`, `INVENTORY_CONTAINER`, `USAC_CONTAINER` |
| **Event Hub** | `ANOMALY_EVENT_HUB_*`, `SOF_EVENT_HUB_*`, `SOF_ANALYSIS_EH_*`, `INVENTORY_EVENT_HUB_*`, `INVENTORY_BRIDGED_EH_*`, `USAC_EVENT_HUB_*`, `SA_DLQ_EH_*` |
| **Cosmos DB** | `COSMOS_URL`, `COSMOS_KEY`, `COSMOS_DATABASE_NAME` (always `telecom_audit`) |
| **Azure OpenAI & DI** | `OPENAI_ENDPOINT`, `OPENAI_DEPLOYMENT_NAME`, `OPENAI_KEY_SECRET_NAME`, `KEYVAULT_URL`, `OPENAI_KEY`, `AZURE_DI_ENDPOINT`, `AZURE_DI_API_KEY`, `LARGE_PDF_PAGE_THRESHOLD`, `USE_DI_FOR_LARGE_PDFS` |
| **Telemetry & Auth** | `APPLICATIONINSIGHTS_CONNECTION_STRING`, `AZURE_CLIENT_ID` |

See `.env.example` and `apps/function-app/local.settings.json.example` for copy-ready templates.

---

## License

Licensed under the [MIT License](LICENSE).
