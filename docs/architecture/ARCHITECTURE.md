# Healthcare Telecom Service Agreement Auditor — Architecture

> Automated Master Service Agreement (MSA), Service Order Form (SOF), carrier inventory, USAC Rural Health Care (RHC), invoice, and clinical network QoE telemetry reconciliation on Azure Functions and Snowflake.

**Related Documentation:** [Architecture Decision Records](../adr/README.md) · [Anomaly Detection Architecture](anomaly-detection-architecture.md) · [Anomaly Rule Inventory](anomaly-rule-inventory.md) · [Circuit Connection Key](circuit-connection-key.md)

## Contents

1. [Executive Overview](#1-executive-overview)
2. [Domain Model & Four-Way Reconciliation](#2-domain-model--four-way-reconciliation)
3. [High-Level System Architecture](#3-high-level-system-architecture)
4. [Ingestion & API Paths](#4-ingestion--api-paths)
5. [Anomaly Detection & Governance Pipeline](#5-anomaly-detection--governance-pipeline)
6. [Snowflake Database Topology](#6-snowflake-database-topology)
7. [Technology Stack & CI/CD](#7-technology-stack--cicd)
8. [Security & Compliance](#8-security--compliance)
9. [Architecture Decision Records](#9-architecture-decision-records)
10. [Appendix A — Repository Layout](#appendix-a--repository-layout)

---

## 1. Executive Overview

Multi-site healthcare systems rely on carrier WAN/MAN circuits (Dedicated Internet Access, EVPL, MPLS, dark fiber) across hospitals, regional campuses, and ambulatory clinics. Commercial and operational truth for every circuit spans four disconnected data planes:

1. **Master Service Agreements (MSAs)** — governing legal terms, SLAs, indemnity, and notice periods (`CONTRACTS`).
2. **Service Order Forms (SOFs)** — authoritative contracted pricing, speeds, handoffs, and A/Z endpoint addresses (`SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION`).
3. **Carrier Inventory & USAC RHC Disbursements** — provisioned carrier inventory snapshots (`VENDOR_INVENTORY.SERVICE_INVENTORY`) and federal Rural Health Care subsidies (`USAC_RHC_SCHEMA`).
4. **Carrier Invoices & Observed Network Telemetry** — monthly recurring/non-recurring charges (`INVOICES_REF`, `INVOICE_EXTRACT_SCHEMA`, `SA_INVOICE_CHARGE`) and observed clinical SD-WAN QoE/utilization (`SA_TELEMETRY_OBSERVATION` fed by [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe)).

```mermaid
flowchart LR
    UI["Client Portal / API Callers<br/>SOF upload & audit queries"] --> B["Azure Function App<br/>ingest, Event Hub bridge & Cosmos cache"]
    B --> C[("Snowflake TELECOM_AUDIT_DB<br/>SERVICE_AGREEMENTS · VENDOR_INVENTORY<br/>USAC_RHC_SCHEMA · INVOICE_EXTRACT_SCHEMA")]
    D["LLM Invoice Extractor / Carrier CSVs<br/>Blob & Event Hub"] --> B
    QOE["healthcare-network-qoe<br/>QOE_LIVE_FEAT_SDWAN_LINK_5M<br/>QOE_DASHBOARD_LIVE_SCORE"] --> C
    C --> E["Snowpark Engine<br/>sp_compare + sp_detect + four_way_rules"]
    E --> F["Cortex COMPLETE<br/>narrative variance review"]
    E --> G["Event Hub<br/>sa-anomalies"]
    G --> H["Downstream Dispute &<br/>Remediation Consumers"]
    C --> I["Cortex Analyst & Streamlit<br/>semantic_model.yaml"]

    style C fill:#1971c2,color:#fff
    style E fill:#4c6ef5,color:#fff
    style F fill:#4c6ef5,color:#fff
    style QOE fill:#0b6e4f,color:#fff
```

---

## 2. Domain Model & Four-Way Reconciliation

Every contracted service is modeled around its canonical normalized `CIRCUIT_ID` and nested commercial hierarchy: an **MSA** (`CONTRACTS`) governs one or more **Service Orders** (`SA_SERVICE_ORDER`), each Service Order authorizes **Service Lines** (`SA_ORDER_SERVICE`) with endpoint locations (`SA_LOCATION`), and **Service Instances** (`SA_SERVICE_INSTANCE`) bridge contracted terms to **Carrier Inventory**, **Invoice Charges** (`SA_INVOICE_CHARGE`), **USAC Credits** (`USAC_CREDIT`), and **Telemetry Observations** (`SA_TELEMETRY_OBSERVATION`).

```mermaid
classDiagram
    class CONTRACTS {
        contract_id PK
        vendor_id
        msa_reference
        effective_date
        expiry_date
        raw_text VARIANT
        status
    }
    class SA_SERVICE_ORDER {
        so_id PK
        document_id FK
        contract_id FK
        provider
        customer
        order_type
        effective_date
        term_months
        total_mrc
        total_nrc
        validation_passed
    }
    class SA_ORDER_SERVICE {
        service_id PK
        so_id FK
        service_family
        product_type
        bandwidth_mbps
        mrc
        nrc
        service_level
        extraction_confidence
        location_a_id FK
        location_z_id FK
    }
    class INVOICES_REF {
        invoice_id PK
        vendor_id
        account_scope_key
        period_start
        period_end
        line_items VARIANT
        total_amount
    }
    class SA_INVOICE_CHARGE {
        charge_id PK
        invoice_id FK
        so_id FK
        service_id FK
        circuit_id
        charge_type
        invoiced_amount
        contracted_amount
        delta_pct
        match_status
        match_confidence
        raw_record VARIANT
    }
    class SA_TELEMETRY_OBSERVATION {
        observation_id PK
        circuit_id
        normalized_circuit_id
        site_code
        avg_utilization_pct
        active_days_30d
        mean_qoe_score
        availability_pct
    }
    class ANOMALIES {
        anomaly_id PK
        invoice_id FK
        so_id FK
        contract_id FK
        charge_id FK
        circuit_id
        anomaly_type
        severity
        billing_direction
        detection_method
        prompt_version
        prompt_hash
        model_id
        cortex_reasoning VARIANT
        status
    }

    CONTRACTS "1" --> "*" SA_SERVICE_ORDER : governs T&Cs
    SA_SERVICE_ORDER "1" --> "*" SA_ORDER_SERVICE : prices lines
    INVOICES_REF "1" --> "*" SA_INVOICE_CHARGE : line breakdown
    SA_ORDER_SERVICE "0..1" --> "*" SA_INVOICE_CHARGE : matched charge
    SA_INVOICE_CHARGE "1" --> "*" ANOMALIES : triggers
    SA_TELEMETRY_OBSERVATION "*" --> "*" ANOMALIES : observed QoE & utilization
```

---

## 3. High-Level System Architecture

```mermaid
graph TB
    subgraph Callers["API Consumers & Upstream Feeds"]
        UI["Portal / API Clients<br/>SOF upload, queries, replay"]
        InvExt["PDF Invoice Extractor<br/>JSON / Event Hub"]
        QOE["healthcare-network-qoe<br/>SD-WAN 5m features & QoE score"]
    end

    subgraph FA["Azure Function App (Python 3.12 Blueprints)"]
        direction TB
        FuncMain["sa_func_main<br/>HTTP router & Cosmos/Snowflake queries"]
        UploadSOF["sa_sub_upload_orderform<br/>HTTP POST PDF -> sa-orderforms"]
        IngContract["sa_sub_ingest_contract<br/>blob trigger -> IngestSOF"]
        ContractScan["sa_sub_contract_store_scan<br/>timer -> external contract container"]
        IngInv["sa_sub_ingest_inventory<br/>blob trigger -> eh-sa-inventory"]
        IngUSAC["sa_sub_ingest_usac<br/>blob trigger -> eh-sa-usac"]
        IngSO["sa_sub_ingest_service_order<br/>HTTP POST -> SA_SERVICE_ORDER"]
        BridgeInv["sa_sub_bridge_invoice<br/>blob trigger -> INVOICES_REF + hist queue"]
        BridgeInvPipe["sa_sub_bridge_inventory<br/>EH -> SERVICE_INVENTORY + Cosmos"]
        BridgeInvCosmos["sa_sub_bridge_inventory_cosmos<br/>EH -> Cosmos inventory snapshots"]
        BridgeUSAC["sa_sub_bridge_usac<br/>EH -> USAC_RHC_SCHEMA + Cosmos"]
        SofChain["sof_consumer -> sof_analysis -> sof_consumer_result -> bridge_sof"]
        BridgeSOCosmos["sa_sub_bridge_service_orders_cosmos<br/>EH -> Cosmos service-orders"]
        TrigAnalysis["sa_sub_trigger_analysis<br/>HTTP POST -> Snowpark sprocs"]
        PubAnomaly["sa_sub_publish_anomaly<br/>HTTP -> eh-sa-anomalies"]
        HistTimers["historical_line_item_scan &<br/>historical_outbox_publisher"]
        Shared["src/shared<br/>Snowflake RSA · Managed Identity · DLQ · OTel"]
    end

    subgraph Azure["Azure Data & Messaging"]
        Blob["Azure Blob Storage<br/>sa-contracts, sa-orderforms,<br/>sa-inventory, sa-usac, sa-hist-coordination"]
        EHSof["Event Hubs<br/>eh-sa-service-order-form / eh-sa-sof-analysis"]
        EHInv["Event Hubs<br/>eh-sa-inventory / eh-sa-inventory-bridged"]
        EHUSAC["Event Hub: eh-sa-usac"]
        EHOut["Event Hubs: sa-anomalies / sa-dlq"]
        KV["Azure Key Vault"]
        Cosmos["Azure Cosmos DB (telecom_audit)<br/>inventory · service-orders · usac-credits"]
    end

    subgraph SF["Snowflake (TELECOM_AUDIT_DB_{DEV,STAGE,PROD})"]
        Schemas["4 Domain Schemas<br/>SERVICE_AGREEMENTS · VENDOR_INVENTORY<br/>USAC_RHC_SCHEMA · INVOICE_EXTRACT_SCHEMA"]
        Streams["Streams + Task<br/>INVOICES_REF_STREAM & LLM_INVOICE_*_STREAM<br/>-> INVOICES_REF_ANOMALY_TASK"]
        Snowpark["Snowpark Procedures<br/>sp_compare_invoice_to_contract<br/>sp_detect_anomalies + four_way_rules<br/>sp_extract_service_order"]
        Gov["Governance & Config<br/>SA_RULE_CONFIG · DATA_QUALITY_EXCEPTION<br/>SA_TELEMETRY_OBSERVATION"]
        Cortex["Cortex COMPLETE + Cortex Analyst<br/>+ Streamlit Anomaly Explorer"]
    end

    UI -->|POST /orderforms/sas or HTTP| FuncMain
    UI -->|POST PDF| UploadSOF --> Blob
    UI -->|POST structured SOF| IngSO --> Schemas
    Blob -->|PDF| IngContract --> EHSof
    EHSof --> SofChain --> Schemas
    EHSof --> BridgeSOCosmos --> Cosmos
    Blob -->|CSV/XLSX| IngInv --> EHInv --> BridgeInvPipe --> Schemas
    EHInv --> BridgeInvCosmos --> Cosmos
    Blob -->|USAC CSV/XLSX| IngUSAC --> EHUSAC --> BridgeUSAC --> Schemas
    BridgeUSAC --> Cosmos
    InvExt --> Blob
    Blob -->|invoice JSON| BridgeInv --> Schemas
    QOE --> Gov
    Schemas --> Streams --> Snowpark
    Snowpark --> Gov
    Snowpark --> Cortex
    UI -->|POST invoice_id| TrigAnalysis --> Snowpark
    PubAnomaly --> EHOut
    HistTimers --> Schemas
    Shared --> KV

    style Schemas fill:#1971c2,color:#fff
    style Snowpark fill:#4c6ef5,color:#fff
    style Cortex fill:#4c6ef5,color:#fff
    style EHOut fill:#2f9e44,color:#fff
```

---

## 4. Ingestion & API Paths

### 4.1 Service Order Form (SOF) PDF Pipeline
1. **Upload Surface:** Callers mint a short-lived SAS via `sa_func_main` (`POST /api/sa_func_main/orderforms/sas`), upload directly via `sa_sub_upload_orderform` (`POST /api/sa_sub_upload_orderform?vendor_name=...&file_name=...`), or ingest automatically from a contract repository via `sa_sub_contract_store_scan`.
2. **Blob Trigger & Routing:** `sa_sub_ingest_contract` watches `sa-orderforms/incoming/pdf/{name}` and publishes `IngestSOF` to `eh-sa-service-order-form`. `sof_consumer` routes PDFs to `eh-sa-sof-analysis` (`cg-sof-router`).
3. **Hybrid Extraction (`sof_analysis.py`):** Attempts Azure Document Intelligence (`prebuilt-layout`); if unconfigured or a typed `DIError` occurs, falls back to `pdfplumber` (`prepare_pdf`) with 144 DPI multimodal page-image rendering when text layers are thin (`< 200` chars). Calls Azure OpenAI using `strict: true` JSON Schema (`sof_llm_schema.json`, `PROMPT_VERSION = "sof-v1.0"`) and writes `processed/pdf-json/{vendor}/{document_id}.json`.
4. **Persistence & Cosmos Sync:** `sof_consumer_result` re-stamps `SOFExtracted`; `bridge_sof` validates and merges into `SA_SERVICE_ORDER`, replaces `SA_ORDER_SERVICE` lines, and deduplicates `SA_LOCATION` entries (`location_a_id`, `location_z_id`). `sa_sub_bridge_service_orders_cosmos` mirrors `canonical_service_orders[]` into Cosmos DB `service-orders`.

### 4.2 Structured Service Order HTTP API
`sa_sub_ingest_service_order` (`POST /api/sa_sub_ingest_service_order`) accepts normalized JSON payloads, checks family and line-level MRC/NRC reconciliation (`<= $0.01` tolerance, returning HTTP `422` on mismatch), and persists directly via `src/shared/service_order_writer.py`.

### 4.3 Carrier Inventory & USAC RHC Pipelines
- **Inventory (`ingest_inventory` -> `bridge_inventory` -> `bridge_inventory_cosmos`):** Normalizes vendor CSV/XLSX dumps into `VENDOR_INVENTORY.SERVICE_INVENTORY` (composite PK `(CIRCUIT_ID, SNAPSHOT_DATE)`) and upserts latest-wins snapshots per circuit into Cosmos DB `inventory` with an ISO `snapshot_date` freshness guard.
- **USAC RHC (`ingest_usac` -> `bridge_usac`):** Parses USAC credit reports into `USAC_RHC_SCHEMA.{USAC_FRN, USAC_HCP, USAC_CREDIT}` with SHA-256 `source_row_hash` deduplication and mirrors documents to Cosmos DB `usac-credits`. See [USAC RHC Ingestion Guide](../guides/usac-rhc-ingestion.md).

### 4.4 Invoice Ingestion & Operational Query API (`sa_func_main`)
- **Invoice Bridge (`sa_sub_bridge_invoice`):** Consumes normalized invoice JSON from `sa-orderforms/incoming/{name}`, atomically upserts `INVOICES_REF`, and queues `SA_HIST_STAGE_REQUEST` when historical comparison is enabled.
- **LLM Invoice Extract (`INVOICE_EXTRACT_SCHEMA`):** Stores rich PDF-extracted invoice headers and per-line `service_id` / `ship_to_location` / confidence payloads. See [LLM Invoice Ingestion Guide](../guides/llm-invoice-ingestion.md).
- **Operational Query Endpoints (`sa_func_main`):**
  - `GET /health` — liveness check (`{"status": "ok", "service": "sa"}`).
  - `POST /orderforms/sas` — short-lived container SAS minting.
  - `GET /anomalies?invoice_number=...` and `POST /anomalies` (bulk up to 500 `invoice_numbers`) — anomaly lookup against latest `LLM_INVOICE_EXTRACT`.
  - `GET /invoice-charges` — line-level charges, contracted rates, delta %, and linked anomalies.
  - `GET /cost-history` — trailing 12-month recurring (`MRC`) cost trends aggregated per `(circuit, month)`.
  - `GET /service-orders` & `GET /service-orders/pdf` — Cosmos operational lookups and inline PDF streaming (SSRF-validated against `BLOB_ACCOUNT_NAME` and `sa-orderforms/`).
  - `GET /historical-anomalies` — Entra-bearer-authenticated, scope-enforced, HMAC-pseudonymized historical findings endpoint.

---

## 5. Anomaly Detection & Governance Pipeline

Automated execution is driven by Snowflake Streams + Tasks ([ADR-002](../adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md)):

- `INVOICES_REF_STREAM`, `LLM_INVOICE_EXTRACT_STREAM`, and `LLM_INVOICE_LINE_STREAM` trigger `INVOICES_REF_ANOMALY_TASK` (1-minute schedule, `WHEN SYSTEM$STREAM_HAS_DATA(...)`).
- `SP_PROCESS_STREAM_ANOMALIES()` drains distinct pending `invoice_id`s via an ephemeral `TRANSIENT` staging table and calls `SP_COMPARE_INVOICE_TO_CONTRACT(invoice_id)` followed by `SP_DETECT_ANOMALIES(invoice_id)`.
- `POST /api/sa_sub_trigger_analysis` provides synchronous on-demand replay for backfills or late-arriving Service Orders.

### Core Detection, 4-Way Rules, Confidence & Prompt Auditing
- **Matching & Scoring (`sp_compare_invoice_to_contract.py` & `four_way_rules.py`):** Excludes taxes/fees/credits/NRCs without circuit IDs, prorates expected MRC across multi-month or partial billing windows, nets same-month reversal credits, persists deterministic charge IDs (`invoice_id` + `line_index`), and scores candidate matches via `compute_match_confidence` (`>= 0.85` auto-approve threshold in `SA_RULE_CONFIG`).
- **Rule & Governance Layer (`sp_detect_anomalies.py` & `four_way_rules.py`):** Evaluates 12 core billing rules plus 4-way (`INVENTORY_DRIFT`, `DISCONNECTED_STILL_BILLED`), telemetry (`IDLE_CIRCUIT`, `SLA_MISMATCH`), and USAC RHC (`REIMBURSEMENT_GAP`, `DOUBLE_REIMBURSEMENT`, `CREDIT_VS_INVOICE_MISMATCH`, `ORPHAN_CREDIT`) checks under `SA_RULE_CONFIG` thresholds (`5%/15%/30%/50%` asymmetric overbilling vs. `low` underbilling). Low-confidence extractions (`< 0.75`) are quarantined via `evaluate_extraction_gate` into `DATA_QUALITY_EXCEPTION`.
- **LLM Variance Review & Provenance:** Top-10 `PRICE_VARIANCE` anomalies are reviewed by `SNOWFLAKE.CORTEX.COMPLETE` (`mistral-large2`) with pinned `_PROMPT_VERSION = "v2.0.0"`, `_PROMPT_HASH`, and `model_id` persisted onto `ANOMALIES`.

### Historical Line-Item Ledger (Opt-In)
When `SA_HIST_ENABLED=true`, timer workers (`historical_line_item_scan` & `historical_outbox_publisher`) coordinate via renewable Azure Blob leases (`sa-hist-coordination`), commit deterministic trailing 12-month period comparisons (`MISSING`, `NEW_ITEM_ADDED`, `CHANGE_IN_SPEED_OR_COST`) into `SA_HIST_*` tables (`041_historical_line_items.sql`), quarantine incomplete evidence, and publish `sa.historical.finding.v1` events through a durable outbox using HMAC-SHA256 pseudonyms (`SA_HIST_PSEUDONYM_KEY`).

---

## 6. Snowflake Database Topology

Defined across [db/migrations/](../../db/migrations/) (schemachange `V*` / `R*`) and reference DDL under [db/schema/](../../db/schema/) per [ADR-001](../adr/ADR-001-domain-bounded-snowflake-schema-topology.md):

| Schema | Core Tables & Views | Purpose |
|---|---|---|
| `SERVICE_AGREEMENTS` | `CONTRACTS`, `SA_DOCUMENT`, `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION`, `SA_SERVICE_INSTANCE`, `INVOICES_REF`, `SA_INVOICE_CHARGE`, `ANOMALIES`, `SA_RULE_CONFIG`, `DATA_QUALITY_EXCEPTION`, `SA_TELEMETRY_OBSERVATION`, `*_HISTORY` (6 shadow tables), `SA_HIST_*` (ledger/outbox), `V_CIRCUIT_*` / `V_INVOICE_LINE` | Canonical commercial agreements, invoices, governance exceptions, telemetry observations, anomalies, and temporal audit history |
| `VENDOR_INVENTORY` | `SERVICE_INVENTORY`, `SOF_CIRCUIT_INVENTORY_XREF` | Monthly carrier-provisioned circuit snapshots and SOF address cross-references |
| `USAC_RHC_SCHEMA` | `USAC_FRN`, `USAC_HCP`, `USAC_CREDIT` | Federal RHC funding requests, HCP site eligibility/rural status, and credit events |
| `INVOICE_EXTRACT_SCHEMA` | `LLM_INVOICE_EXTRACT`, `LLM_INVOICE_LINE` | Rich LLM-extracted invoice headers, line items, extraction telemetry, and `anomaly_status` |

All internal stages (`SA_CONTRACT_STAGE`, `SA_SERVICE_ORDER_STAGE`, `SA_DOCUMENT_STAGE`) enforce `ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')` per the [Snowflake Data Ingestion Standard](../standards/snowflake_data_ingestion.md).

---

## 7. Technology Stack & CI/CD

| Layer | Technology | Repository Path |
|---|---|---|
| Serverless Compute | Python 3.12, Azure Functions v2 Blueprints | `apps/function-app/` |
| Warehouse & Procedures | Snowflake, Snowpark Python, Streams + Tasks | `db/migrations/`, `db/schema/`, `db/snowpark/` |
| AI & Analytics | Azure OpenAI (`strict` JSON), Document Intelligence, Cortex `COMPLETE`, Cortex Analyst, Streamlit in Snowflake | `apps/function-app/src/shared/`, `db/cortex/`, `db/streamlit/` |
| Operational Cache & Messaging | Azure Cosmos DB (`telecom_audit`), Azure Event Hubs (`Premium`), Azure Blob Storage | `infra/terraform/modules/` |
| Infrastructure as Code | Terraform `>= 1.8.0` (`azurerm ~> 4.0`) | `infra/terraform/environments/{dev,stage,prod}/` |
| CI/CD | GitHub Actions (`ci.yml`, `deploy_snowflake_schema.yml`, `deploy_function_app.yml`, `release_function_app.yml`, `terraform_*.yml`) | `.github/workflows/` |

All unit, schema, migration, and Terraform validation checks run offline without live Azure or Snowflake credentials (`flake8 .`, `pytest`, `terraform fmt -recursive -check`, `terraform validate`).

---

## 8. Security & Compliance

| Control Domain | Implementation |
|---|---|
| **Identity & Secrets** | Azure AD Managed Identity (`DefaultAzureCredential`) across Azure services; Snowflake RSA key-pair auth (`SNOWFLAKE_USER` / `SNOWFLAKE_PRIVATE_KEY`) stored in Azure Key Vault (`SecretClient` closed cleanly after retrieval) |
| **Network & Storage Isolation** | `public_network_access_enabled = false`, `allow_nested_items_to_be_public = false`, `allowed_copy_scope = "PrivateLink"`, VNet/ASE Function App hosting, SSRF URL allowlists on blob hydration and PDF streaming |
| **Least-Privilege Snowflake RBAC** | Composable Database Roles (`DBR_RO`, `DBR_W`, `DBR_ADMIN`) mapped to environment-isolated Functional Roles ([Snowflake Role Hierarchy](../guides/snowflake-role-hierarchy.md)) |
| **Resilience & DLQ** | Mandatory `send_to_dlq` envelopes on every Event Hub consumer for malformed JSON, schema violations, and unrecoverable failures |
| **Telemetry & Prompt Auditability** | W3C `traceparent` propagation (`azure-monitor-opentelemetry`) across Event Hubs; immutable `prompt_version`, `prompt_hash`, `model_id`, and `cortex_reasoning` on `ANOMALIES`; no customer PII forwarded to Cortex LLM calls |
| **Historical Finding Privacy** | Entra ID bearer JWT issuer/audience/role/scope validation plus rotatable HMAC-SHA256 pseudonymization (`SA_HIST_PSEUDONYM_KEY`) |

---

## 9. Architecture Decision Records

All foundational trade-offs and governance controls are formally captured in [docs/adr/](../adr/README.md):

| ADR | Summary |
|---|---|
| [ADR-001](../adr/ADR-001-domain-bounded-snowflake-schema-topology.md) | Four domain-bounded schemas in one database + `DATA_QUALITY_EXCEPTION` + additive lineage/location/confidence columns (`V1.0.61`) |
| [ADR-002](../adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md) | Standardized Snowflake Streams + Tasks, synchronous `_HISTORY` snapshotting, HTTP replay, and single Snowpark detection engine |
| [ADR-003](../adr/ADR-003-configurable-severity-and-asymmetric-price-variance.md) | DB-driven `SA_RULE_CONFIG` thresholds (`5%/15%/30%/50%`), asymmetric overbilling vs. underbilling severity, flat `MRC`/`NRC` + `CHARGE_TYPE` |
| [ADR-004](../adr/ADR-004-hybrid-extraction-and-confidence-review-gates.md) | Hybrid Azure DI/OpenAI + Cortex architecture, weighted match scoring (`>= 0.85`), extraction confidence gate (`< 0.75`), pinned prompt hashing |
| [ADR-005](../adr/ADR-005-four-way-reconciliation-usac-and-telemetry-integration.md) | Completed 4-way model with `SA_TELEMETRY_OBSERVATION`, [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe) integration, and USAC/telemetry rules |

---

## Appendix A — Repository Layout

```text
telecom-service-agreement-auditor/
├── .github/
│   ├── copilot-instructions.md
│   └── workflows/                      CI, Terraform, Function App, and schemachange pipelines
├── README.md
├── apps/function-app/
│   ├── function_app.py                 Registers all Azure Functions v2 blueprints
│   ├── host.json / requirements.txt / pytest.ini / .flake8
│   ├── src/
│   │   ├── functions/                  21 triggered/HTTP handlers + domain parsers (apex_fiber_invoice.py, inventory.py, usac.py) + schemas/
│   │   └── shared/                     Snowflake RSA auth, Key Vault, Blob, Cosmos, DLQ, OTel, PDF/DI extraction
│   └── tests/                          Offline pytest suite
├── db/
│   ├── schemachange.yml                Schemachange configuration
│   ├── migrations/                     Versioned (V1.0.0–V1.0.61+) and repeatable (R__) migrations
│   ├── schema/                         Reference DDL scripts (001–041)
│   ├── snowpark/
│   │   ├── procedures/                 sp_compare_invoice_to_contract.py, sp_detect_anomalies.py,
│   │   │                               four_way_rules.py, sp_extract_service_order.py, sp_process_stream_anomalies.py
│   │   └── tests/                      Offline Snowpark unit suite
│   ├── cortex/                         semantic_model.yaml for Cortex Analyst
│   ├── streamlit/                      Streamlit in Snowflake Anomaly Explorer
│   ├── admin/                          env_reset CLI + role_management helpers
│   └── tests/                          Offline DDL, migration, ASCII, and workflow tests
├── docs/
│   ├── adr/                            Architecture Decision Records (ADR-001 through ADR-005)
│   ├── architecture/                   ARCHITECTURE.md, anomaly-*, circuit-connection-key.md, ROADMAP.md, SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md
│   ├── guides/                         usac-rhc-ingestion.md, llm-invoice-ingestion.md, snowflake-role-hierarchy.md
│   └── standards/                      Snowflake ingestion & role-management standards
├── examples/
│   └── sample_service_order_extract.json
├── infra/
│   ├── scripts/verify-blob-rbac.ps1
│   └── terraform/                      Self-contained modules (cosmos-container, sa-function-app, sa-dlq-alerts) + dev/stage/prod envs
└── test/api-test/                      HTTP request collections for integration smoke testing
```
