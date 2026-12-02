# Anomaly Detection Architecture

> **Scope:** Full-stack anomaly detection design across Azure Functions, Snowflake Snowpark, Cortex AI, USAC Rural Health Care (RHC) subsidies, and observed clinical network telemetry.  
> **Companion Telemetry Platform:** [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe)  
> **Related Docs:** [Anomaly Rule Inventory](./anomaly-rule-inventory.md) · [Architecture Overview](./ARCHITECTURE.md) · [Architecture Decision Records](../adr/README.md)

---

## 1. The Four-Way Reconciliation Principle

Anomaly detection reconciles **four independent views of every healthcare WAN/MAN circuit** — what was **bought** (Service Order Form), what is **deployed** (carrier inventory), what is **charged** (carrier invoice), and what is **observed** (live clinical network telemetry) — plus federal **USAC RHC reimbursement** accuracy, flagging every divergence in `SERVICE_AGREEMENTS.ANOMALIES`.

```mermaid
flowchart LR
    subgraph FOUR["Four states of one healthcare telecom circuit"]
        E["EXPECTED<br/>Service Order Form<br/><i>contracted rate, speed & SLA</i>"]
        D["DEPLOYED<br/>Carrier Inventory<br/><i>provisioned circuit & status</i>"]
        C["CHARGED<br/>Carrier Invoice<br/><i>billed MRC, NRC & line items</i>"]
        O["OBSERVED<br/>healthcare-network-qoe<br/><i>utilization, availability & QoE</i>"]
    end

    E -. "divergence" .-> ANOM
    D -. "divergence" .-> ANOM
    C -. "divergence" .-> ANOM
    O -. "divergence" .-> ANOM

    ANOM["ANOMALY<br/>(four-way + USAC RHC reconciliation)"]

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class E,D,C,O have
    class ANOM anom
```

All four pillars are wired in schema and Snowpark rule code (`V1.0.61__adr_governance_confidence_and_four_way_rules.sql`, `sp_detect_anomalies.py`, and `four_way_rules.py`), backed by configurable thresholds in `SA_RULE_CONFIG` and structured governance logging in `DATA_QUALITY_EXCEPTION`.

---

## 2. Ecosystem & Upstream Integrations

```mermaid
flowchart TB
    subgraph SOURCES["Upstream Sources of Truth"]
        SOF["Carrier Service Order Forms<br/>(PDF / structured JSON)"]
        INVMS["Normalized Invoice Feed<br/>(Blob / Event Hub)"]
        LLMX["LLM Invoice Extractor<br/>(INVOICE_EXTRACT_SCHEMA)"]
        USACS["USAC RHC Credit Reports<br/>(CSV / XLSX -> eh-sa-usac)"]
        INV["Carrier Inventory Dumps<br/>(CSV / XLSX -> eh-sa-inventory)"]
        TELE["healthcare-network-qoe<br/>QOE_LIVE_FEAT_SDWAN_LINK_5M<br/>QOE_DASHBOARD_LIVE_SCORE"]
    end

    subgraph SA["Service Agreements Platform"]
        FUNC["Azure Function App<br/>(stateless orchestrator & bridges)"]
        SNOW["Snowflake TELECOM_AUDIT_DB<br/>(4 domain schemas + Snowpark + Streams/Tasks)"]
        COSMOS["Azure Cosmos DB<br/>(inventory, service-orders, usac-credits)"]
        FUNC <--> SNOW
        FUNC <--> COSMOS
    end

    subgraph DOWN["Downstream Consumers"]
        DISPUTE["Dispute & Remediation<br/>Workflow (sa-anomalies EH)"]
        BI["Cortex Analyst &<br/>Streamlit Anomaly Explorer"]
        FIN["Healthcare Finance &<br/>Vendor Management"]
    end

    SOF --> FUNC
    INVMS --> FUNC
    LLMX --> SNOW
    USACS --> FUNC
    INV --> FUNC
    TELE --> SNOW

    SNOW -->|sa-anomalies Event Hub| DISPUTE
    SNOW --> BI
    SNOW --> FIN

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    class SOF,INVMS,LLMX,USACS,INV,TELE,FUNC,SNOW,COSMOS,DISPUTE,BI,FIN have
```

---

## 3. Four Domain-Bounded Schemas, One Database

Per [ADR-001](../adr/ADR-001-domain-bounded-snowflake-schema-topology.md), all data planes reside in four domain-bounded schemas inside `TELECOM_AUDIT_DB_{DEV,STAGE,PROD}` so Snowpark procedures join across contracts, inventory, billing, USAC credits, and telemetry without cross-database ETL hops:

```mermaid
flowchart TB
    subgraph CORE["SERVICE_AGREEMENTS — Canonical Model & Governance"]
        direction TB
        CONTRACTS["CONTRACTS<br/><i>MSA terms</i>"]
        DOC["SA_DOCUMENT<br/><i>hash & confidence</i>"]
        SO["SA_SERVICE_ORDER<br/><i>pricing authority</i>"]
        OS["SA_ORDER_SERVICE<br/><i>contracted lines</i>"]
        LOC["SA_LOCATION<br/><i>normalized key + geo</i>"]
        IREF["INVOICES_REF<br/><i>invoice headers</i>"]
        CHARGE["SA_INVOICE_CHARGE<br/><i>enriched lines + raw_record</i>"]
        SI["SA_SERVICE_INSTANCE<br/><i>circuit digital twin</i>"]
        OBS["SA_TELEMETRY_OBSERVATION<br/><i>QoE & utilization</i>"]
        CFG["SA_RULE_CONFIG &<br/>DATA_QUALITY_EXCEPTION"]
        ANOM["ANOMALIES<br/><i>prompt hash + direction</i>"]
    end

    subgraph VINV["VENDOR_INVENTORY"]
        SINV["SERVICE_INVENTORY<br/><i>monthly circuit snapshots</i>"]
        XREF["SOF_CIRCUIT_INVENTORY_XREF"]
    end

    subgraph USAC["USAC_RHC_SCHEMA"]
        FRN["USAC_FRN"]
        HCP["USAC_HCP"]
        CREDIT["USAC_CREDIT"]
    end

    subgraph EXT["INVOICE_EXTRACT_SCHEMA"]
        LEX["LLM_INVOICE_EXTRACT"]
        LLINE["LLM_INVOICE_LINE"]
    end

    DOC --> SO
    CONTRACTS --> SO
    SO --> OS
    OS --> LOC
    OS --> SI
    IREF --> CHARGE
    CHARGE --> OS
    SI --> CHARGE

    CHARGE --> ANOM
    SINV --> ANOM
    OBS --> ANOM
    CFG --> ANOM
    CREDIT -. "related_circuit = circuit_id" .-> CHARGE
    LLINE -. "service_id join" .-> CREDIT
    LLINE -. "service_id join" .-> OS

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class CONTRACTS,DOC,SO,OS,LOC,IREF,CHARGE,SI,OBS,CFG,SINV,XREF,FRN,HCP,CREDIT,LEX,LLINE have
    class ANOM anom
```

### Operational Fast-Lookup Store (Azure Cosmos DB)
Alongside Snowflake analytical storage, Event Hub bridges maintain single-document circuit and credit views in Cosmos DB (`telecom_audit` database):
- `inventory` (partitioned by `vendor_name`, ID `circuit_id`) — latest snapshot per circuit protected by an ISO `snapshot_date` freshness guard so older uploads never overwrite newer snapshots.
- `service-orders` (partitioned by `vendor_name`, ID `circuit_id`) — canonical contracted terms and inline PDF URL attachments.
- `usac-credits` (partitioned by `vendor_name`, ID `source_row_hash`) — deduplicated USAC credit records.

---

## 4. End-to-End Execution Flow

```mermaid
sequenceDiagram
    autonumber
    participant Source as Carrier / Telemetry / USAC
    participant Blob as Azure Blob Storage
    participant Func as Azure Function App
    participant Snow as Snowflake (Streams + Snowpark)
    participant EH as sa-anomalies Event Hub
    participant Down as Downstream UI & Dispute Ops

    Note over Source,Func: INGEST — Expected, Deployed, USAC & Telemetry
    Source->>Blob: Upload SOF PDF / Inventory CSV / USAC CSV
    Blob-->>Func: Blob triggers -> Event Hubs
    Func->>Snow: MERGE SA_SERVICE_ORDER, SERVICE_INVENTORY, USAC_*
    Source->>Snow: Sync QOE_LIVE_FEAT_SDWAN_LINK_5M & LIVE_SCORE -> SA_TELEMETRY_OBSERVATION

    Note over Source,Snow: INGEST — Charged State
    Source->>Snow: INVOICES_REF or LLM_INVOICE_EXTRACT / LLM_INVOICE_LINE
    Snow-->>Snow: Streams wake INVOICES_REF_ANOMALY_TASK (<= 1m)

    Note over Snow: COMPARE, DETECT & AUDIT
    Snow->>Snow: SP_PROCESS_STREAM_ANOMALIES() -> SP_COMPARE_INVOICE_TO_CONTRACT
    Snow->>Snow: SP_DETECT_ANOMALIES + four_way_rules + SA_RULE_CONFIG
    Snow->>Snow: Top-10 PRICE_VARIANCE -> Cortex COMPLETE (prompt v2.0.0 + hash)
    Snow-->>Snow: MERGE ANOMALIES + writeback anomaly_status (PASS/WARNING/FAIL)

    Note over Func,Down: PUBLISH & ANALYZE
    Func->>Snow: POST /api/sa_sub_publish_anomaly -> read ANOMALIES
    Func->>EH: Emit anomaly events with OTel trace context
    EH->>Down: Dispute workflow, Cortex Analyst & Streamlit Explorer
```

---

## 5. Inside the Unified Detection Engine

Per [ADR-002](../adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md), detection runs exclusively in Snowpark (`sp_detect_anomalies.py` + `four_way_rules.py`):

1. **Snapshot Alignment & Line Enrichment:** `sp_compare_invoice_to_contract` anchors inventory lookups to `DATE_TRUNC('MONTH', invoice_date)`, nets same-month reversal credits, prorates partial billing periods, computes weighted `match_confidence` ([ADR-004](../adr/ADR-004-hybrid-extraction-and-confidence-review-gates.md)), and upserts `SA_INVOICE_CHARGE` keyed by `(invoice_id, line_index)`.
2. **Deterministic Rules (`detection_method = 'rule'`):** Runs 12 core invoice/SOF/inventory rules (`sp_detect_anomalies.py`) plus 4-way, telemetry, and USAC rules (`four_way_rules.py`) governed by `SA_RULE_CONFIG` thresholds ([ADR-003](../adr/ADR-003-configurable-severity-and-asymmetric-price-variance.md), [ADR-005](../adr/ADR-005-four-way-reconciliation-usac-and-telemetry-integration.md)).
3. **Asymmetric Price Variance (`billing_direction`):** Overbilling escalates across `5% / 15% / 30% / 50%` (`low -> medium -> high -> critical`); underbilling logs at `low` (`billing_direction = 'underbilling'`) so finance tracks true-ups without distorting dispute risk.
4. **Cortex LLM Review (`detection_method = 'llm'`):** Evaluates top-10 `PRICE_VARIANCE` rows using `SNOWFLAKE.CORTEX.COMPLETE` (`mistral-large2`), persisting `cortex_reasoning`, `_PROMPT_VERSION = "v2.0.0"`, `_PROMPT_HASH`, and `model_id` onto `ANOMALIES`.
5. **Idempotent Persistence:** Refreshes `rule`/`llm` anomalies transactionally while preserving duplicate-circuit natural keys (`invoice_id`, `anomaly_type`, `detection_method`, `charge_id`) and operator status.

---

## 6. Anomaly Taxonomy Overview

```mermaid
mindmap
  root((ANOMALIES))
    Commercial (Charged vs Expected)
      PRICE_VARIANCE
      PRICE_VARIANCE_SOF
      DUPLICATE_CIRCUIT_ON_INVOICE
      MISSING_BILLING
      MISSING_CONTRACTED_CHARGE
      PHANTOM_BILLING
      UNCONTRACTED_SERVICE
      UNKNOWN_CREDIT
    Provisioning & Lifecycle (Expected vs Deployed vs Charged)
      BANDWIDTH_MISMATCH
      INCORRECT_MAPPING
      INVENTORY_DRIFT
      DISCONNECTED_BILLING
      DISCONNECTED_STILL_BILLED
    Telemetry & SLA (Observed vs Expected & Charged)
      IDLE_CIRCUIT
      SLA_MISMATCH
    Federal Subsidy (Charged vs USAC RHC)
      REIMBURSEMENT_GAP
      DOUBLE_REIMBURSEMENT
      CREDIT_VS_INVOICE_MISMATCH
      ORPHAN_CREDIT
```

See [Anomaly Rule Inventory](./anomaly-rule-inventory.md) for rule-by-rule implementation details, tables, thresholds, and confidence gates.

---

## 7. Companion Telemetry Integration (`healthcare-network-qoe`)

The fourth reconciliation pillar (**OBSERVED**) connects directly to the open-source [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe) Snowflake tables inside `HEALTH_OPS_DB.STG_OBSERVE`:

| Companion Source Table | Key Telemetry Signals | Target Column(s) in `SA_TELEMETRY_OBSERVATION` | Anomaly Rules Driven |
|---|---|---|---|
| `QOE_LIVE_FEAT_SDWAN_LINK_5M` | `link_up`, `link_silent`, `link_state`, `n_link_success_polls`, latency/jitter/loss percentiles, `site_code`, `link_id` | `availability_pct`, `avg_utilization_pct`, `active_days_30d`, `last_seen_at`, `site_code` | `IDLE_CIRCUIT`, `SLA_MISMATCH`, `DISCONNECTED_STILL_BILLED` |
| `QOE_DASHBOARD_LIVE_SCORE` | Composite `QOE_SCORE` (`0–10`), `QOE_BAND` (`GOOD`/`FAIR`/`POOR`), `CONNECTIVITY_SCORE`, `NETWORK_QUALITY_SCORE` | `mean_qoe_score` | `SLA_MISMATCH` (`mean_qoe_score < 6.0` floor) |

---

## 8. Azure vs. Snowflake — Responsibility Boundary

The platform enforces a clean architectural split between Azure and Snowflake:

> **Azure orchestrates, authenticates, and moves bytes. Snowflake stores, triggers, compares, and reasons.**  
> Data gravity stays in Snowflake; the Function App never pulls multi-row invoice or inventory datasets into application memory for business comparison.

### 8.1 Responsibility Boundary Diagram

```mermaid
flowchart TB
    subgraph AZ["AZURE — Orchestration & Transport (Stateless)"]
        direction TB
        AZ1["Receive external triggers<br/>(HTTP, Blob, Event Hub, Timer)"]
        AZ2["AuthN / AuthZ & Secrets<br/>(Managed Identity, Entra JWT, Key Vault)"]
        AZ3["Mint short-lived upload SAS tokens"]
        AZ4["Parse/normalize ingress files -> Snowflake MERGE"]
        AZ5["Cosmos operational cache & replay RPC<br/>(sa_sub_trigger_analysis)"]
        AZ6["Publish anomaly & historical outbox events<br/>-> sa-anomalies Event Hub & DLQ"]
        AZ7["CORS / SSRF allowlists / boundary validation"]
    end

    subgraph SF["SNOWFLAKE — Data, Automation & Reasoning (Stateful)"]
        direction TB
        SF1["Store 4-schema canonical model + _HISTORY"]
        SF2["Stream + Task auto-orchestration<br/>(INVOICES_REF_ANOMALY_TASK)"]
        SF3["Match invoice <-> inventory <-> SOF<br/>(sp_compare_invoice_to_contract)"]
        SF4["Detect billing, 4-way, USAC & QoE anomalies<br/>(sp_detect_anomalies + four_way_rules)"]
        SF5["LLM narrative review & prompt audit<br/>(Cortex COMPLETE + prompt_hash)"]
        SF6["Governance config & quarantine<br/>(SA_RULE_CONFIG + DATA_QUALITY_EXCEPTION)"]
        SF7["Serve NL & visual analytics<br/>(Cortex Analyst + Streamlit Explorer)"]
    end

    AZ -->|"MERGE / CALL proc(args)"| SF
    SF -->|"Return JSON summary / anomaly rows"| AZ

    classDef az fill:#0b5394,stroke:#073763,color:#fff
    classDef sf fill:#29b5e8,stroke:#0b5e7d,color:#04222e
    class AZ1,AZ2,AZ3,AZ4,AZ5,AZ6,AZ7 az
    class SF1,SF2,SF3,SF4,SF5,SF6,SF7 sf
```

### 8.2 Placement Decision Rule

```mermaid
flowchart TD
    Q0(["New processing step to add"]) --> Q1{"Does it compare multiple rows<br/>or data already in Snowflake?"}
    Q1 -->|Yes| Q2{"Is it matching, aggregation,<br/>rule evaluation, or LLM reasoning?"}
    Q1 -->|No| Q3{"Is it an external webhook, auth,<br/>secret, or blob/Event Hub transport?"}

    Q2 -->|Yes| SNOW["SNOWFLAKE<br/>Snowpark procedure / SQL / Task"]:::sf
    Q2 -->|"No — single-row transport"| AZURE["AZURE<br/>Function App handler"]:::az

    Q3 -->|Yes| AZURE
    Q3 -->|"No — stateful business logic"| SNOW

    classDef az fill:#0b5394,stroke:#073763,color:#fff
    classDef sf fill:#29b5e8,stroke:#0b5e7d,color:#04222e
```

### 8.3 Responsibility Matrix

| Concern | Azure (Function App) | Snowflake (Snowpark / Streams / Cortex) |
|---|---|---|
| External HTTP, Blob & Event Hub ingress | ✅ Triggers & envelope validation | — |
| Internal change-driven scheduling | — | ✅ Streams + `INVOICES_REF_ANOMALY_TASK` |
| AuthN / AuthZ, Key Vault & SAS minting | ✅ Managed Identity, Entra JWT, Key Vault | — |
| PDF layout OCR & structured SOF JSON extraction | ✅ Document Intelligence + Azure OpenAI (`sof_analysis.py`) | ✅ Fallback extraction (`sp_extract_service_order`) |
| Canonical storage, history & governance exceptions | — | ✅ All 4 schemas + `DATA_QUALITY_EXCEPTION` |
| Invoice ↔ inventory ↔ SOF matching & scoring | — | ✅ `sp_compare_invoice_to_contract` + `compute_match_confidence` |
| Configurable thresholds (`SA_RULE_CONFIG`) | — | ✅ Database-driven config table |
| Billing, 4-way, USAC & telemetry rules | — | ✅ `sp_detect_anomalies` + `four_way_rules.py` |
| Narrative variance reasoning & prompt audit | — | ✅ Cortex `COMPLETE` + `prompt_version` / `prompt_hash` |
| Outbound Event Hub & DLQ dispatch | ✅ `sa_sub_publish_anomaly` + `send_to_dlq` | — |
| Natural-language BI & anomaly dashboard | — | ✅ Cortex Analyst + Streamlit Anomaly Explorer |

---

## 9. References

| Topic | Document |
|---|---|
| Architecture Decision Records (ADR-001 – ADR-005) | [docs/adr/README.md](../adr/README.md) |
| Rule-by-rule implementation catalog | [docs/architecture/anomaly-rule-inventory.md](./anomaly-rule-inventory.md) |
| Circuit ID & address normalization contract | [docs/architecture/circuit-connection-key.md](./circuit-connection-key.md) |
| USAC RHC ingestion & reimbursement audit | [docs/guides/usac-rhc-ingestion.md](../guides/usac-rhc-ingestion.md) |
| LLM invoice ingestion & stream triggers | [docs/guides/llm-invoice-ingestion.md](../guides/llm-invoice-ingestion.md) |
| Snowflake role hierarchy & schema grants | [docs/guides/snowflake-role-hierarchy.md](../guides/snowflake-role-hierarchy.md) |
| Core table DDL & migration `V1.0.61` | [003_tables.sql](../../db/schema/003_tables.sql), [V1.0.61](../../db/migrations/V1.0.61__adr_governance_confidence_and_four_way_rules.sql) |
| Snowpark detection & 4-way rule engines | [sp_detect_anomalies.py](../../db/snowpark/procedures/sp_detect_anomalies.py), [four_way_rules.py](../../db/snowpark/procedures/four_way_rules.py) |
