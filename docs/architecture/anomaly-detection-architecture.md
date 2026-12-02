# Anomaly Detection Architecture — Telecom Audit Portal

**Audience:** Telecom Audit Portal dev team
**Status:** Living design doc
**Last updated:** 2026-06-30

> This document explains how anomaly detection works in the Service Agreements (SA)
> platform and how it relates to everything else in Telecom Audit Portal: the SA invoice
> microservice, USAC Rural Health Care reimbursements, the LLM invoice-extraction
> pipeline, ServiceNow/CMDB, and Network Telemetry metrics. It is the architecture
> reference for the dev-team design review. Every diagram is Mermaid and renders in
> GitHub.

---

## 1. The core idea in one sentence

Anomaly detection compares **four views of the same network service** — what we
**bought** (contract / service order), what's **deployed** (carrier inventory),
what we're **charged** (invoice), and what's **observed** (telemetry) — and flags
every place those views disagree.

```mermaid
flowchart LR
    subgraph FOUR["Four states of one circuit"]
        E["EXPECTED<br/>Service Order Form<br/><i>what we bought</i>"]
        D["DEPLOYED<br/>Carrier Inventory<br/><i>what's installed</i>"]
        C["CHARGED<br/>Carrier Invoice<br/><i>what we're billed</i>"]
        O["OBSERVED<br/>Network Telemetry<br/><i>is it actually used</i>"]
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

**Legend (used throughout this doc):**

```mermaid
flowchart LR
    A["Implemented today (v1)"]:::have
    B["Schema ready, feed pending (v2)"]:::future
    C["Anomaly output"]:::anom
    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef future fill:#6b7280,stroke:#374151,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
```

Today the **EXPECTED**, **CHARGED**, and **DEPLOYED** (carrier inventory) views are
live. **OBSERVED** (telemetry) is schema-ready but waiting on upstream feeds — see
[§10 Roadmap](#10-what-is-live-vs-pending).

---

## 2. Where SA sits in the Telecom Audit Portal ecosystem

```mermaid
flowchart TB
    subgraph SOURCES["Upstream sources of truth"]
        SOF["Carrier Service Order Forms<br/>(PDF / structured)"]
        INVMS["SA Invoice Microservice<br/>(Event Hub)"]
        LLMX["LLM Invoice Extraction<br/>(Telecom Ops PoC)"]
        USACS["USAC RHC Credit Reports<br/>(CSV)"]
        INV["Carrier Inventory Dumps<br/>(CSV → eh-sa-inventory)"]
        TELE["Network Telemetry"]
        CMDB["ServiceNow / CMDB"]
    end

    subgraph SA["Service Agreements platform (this repo)"]
        FUNC["Azure Function App<br/>(thin orchestrator)"]
        SNOW["Snowflake<br/>TELECOM_AUDIT_DB"]
        COSMOS["Azure Cosmos DB<br/>inventory container<br/>(circuit-level snapshots)"]
        FUNC <--> SNOW
        FUNC <--> COSMOS
    end

    subgraph DOWN["Downstream consumers"]
        DISPUTE["Dispute / Remediation<br/>workflow"]
        BI["Cortex Analyst / BI<br/>(Telecom Audit Portal UI)"]
        FIN["Finance / Vendor Mgmt"]
    end

    SOF --> FUNC
    INVMS --> FUNC
    LLMX --> SNOW
    USACS --> SNOW
    INV --> FUNC
    TELE -. v2 .-> SNOW
    CMDB -. v2 .-> SNOW

    SNOW -->|sa-anomalies Event Hub| DISPUTE
    SNOW --> BI
    SNOW --> FIN

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef future fill:#6b7280,stroke:#374151,color:#fff
    class SOF,INVMS,LLMX,USACS,INV,FUNC,SNOW,COSMOS,DISPUTE,BI,FIN have
    class TELE,CMDB future
```

**Key point for the dev team:** SA is **Snowflake-native** for the heavy lifting.
The Azure Function App is a thin orchestrator — it mints upload SAS tokens, bridges
Event Hub events, and triggers Snowpark procedures. **All comparison and anomaly
logic runs inside Snowflake** as Snowpark stored procedures.

---

## 3. The data model — three schemas, one database

All three schemas live under `TELECOM_AUDIT_DB` (per env: `_DEV`, `_STAGE`,
`_PROD`). They're separate schemas, not separate databases, so
anomaly procedures can join across them.

```mermaid
flowchart TB
    subgraph CORE["SERVICE_AGREEMENTS — the canonical model"]
        direction TB
        CONTRACTS["CONTRACTS<br/><i>MSA terms</i>"]
        DOC["SA_DOCUMENT<br/><i>ingested PDFs</i>"]
        SO["SA_SERVICE_ORDER<br/><i>pricing authority</i>"]
        OS["SA_ORDER_SERVICE<br/><i>service lines</i>"]
        LOC["SA_LOCATION"]
        IREF["INVOICES_REF<br/><i>invoice headers</i>"]
        CHARGE["SA_INVOICE_CHARGE<br/><i>invoice lines</i>"]
        SI["SA_SERVICE_INSTANCE<br/><i>circuit digital twin</i>"]
        ANOM["ANOMALIES<br/><i>detected divergence</i>"]
    end

    subgraph USAC["USAC_RHC_SCHEMA — reimbursement context"]
        FRN["USAC_FRN<br/><i>funding requests</i>"]
        HCP["USAC_HCP<br/><i>provider sites</i>"]
        CREDIT["USAC_CREDIT<br/><i>credit events</i>"]
    end

    subgraph EXT["INVOICE_EXTRACT_SCHEMA — LLM extraction"]
        LEX["LLM_INVOICE_EXTRACT<br/><i>header + telemetry</i>"]
        LLINE["LLM_INVOICE_LINE<br/><i>line items + service_id</i>"]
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
    SO --> ANOM
    CONTRACTS --> ANOM
    SI --> ANOM

    FRN --> CREDIT
    HCP --> CREDIT
    LEX --> LLINE

    CREDIT -. "related_circuit = service_id" .-> CHARGE
    LLINE -. "service_id join" .-> CREDIT
    LLINE -. "service_id join" .-> OS

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef future fill:#6b7280,stroke:#374151,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class CONTRACTS,DOC,SO,OS,LOC,IREF,CHARGE,SI have
    class FRN,HCP,CREDIT,LEX,LLINE have
    class ANOM anom
```

**The join that ties Telecom Audit Portal together:** carrier service identifiers (e.g. Apex Fiber's `900030-INET-AFN`) appear in **all three schemas** —
`SA_INVOICE_CHARGE.circuit_id`, `USAC_CREDIT.related_circuit`, and
`LLM_INVOICE_LINE.service_id`. That common key is what lets anomaly detection
cross-reference billing, reimbursement, and extraction in a single query.

### 3.1 Cosmos DB — circuit-level inventory snapshots

In addition to Snowflake, the inventory pipeline writes one Cosmos document **per
circuit** (partition key: `vendor_name`, document id: `circuit_id`) into the
**`inventory` container**. Each document holds the full circuit record for the
**latest ingested snapshot** — a freshness guard prevents an older upload from
overwriting a newer snapshot already in Cosmos (compares parsed `snapshot_date`
values; requires both to be valid ISO dates before skipping). The document
carries:

- `source_blob_path` — the original blob URL (SAS tokens stripped)
- `processed_blob_path` — URL after the file moves to `processed/csv/`
- `snapshot_date` — ISO date; a freshness guard prevents an older upload from
  overwriting a newer snapshot already in Cosmos

These documents are the fast-lookup operational store for "what does this circuit
look like right now?" without a Snowflake query. The Snowflake `SERVICE_INVENTORY`
table remains the canonical analytics source.

---

## 4. End-to-end data flow

```mermaid
sequenceDiagram
    autonumber
    participant Carrier
    participant Blob as Azure Blob
    participant Func as SA Function App
    participant Snow as Snowflake (Snowpark)
    participant EH as sa-anomalies Event Hub
    participant Down as Dispute / BI

    Note over Carrier,Func: INGEST — expected state
    Carrier->>Func: POST /api/sa_sub_ingest_service_order (structured) OR PDF → Blob
    Func->>Snow: structured → MERGE SA_SERVICE_ORDER + SA_ORDER_SERVICE
    Snow-->>Snow: PDF → INSERT SA_DOCUMENT (extraction deferred to v2)

    Note over Carrier,Func: INGEST — charged state
    Carrier->>Func: invoice (via SA invoice MS Event Hub)
    Func->>Snow: sa_sub_bridge_invoice → MERGE INVOICES_REF

    Note over Func,Snow: ANALYZE
    Func->>Snow: POST /api/sa_sub_trigger_analysis → CALL sp_compare_invoice_to_contract
    Snow-->>Snow: match invoice lines → SA_INVOICE_CHARGE (delta_pct)
    Func->>Snow: CALL sp_detect_anomalies(invoice_id)
    Snow-->>Snow: run rule checks + Cortex LLM review → ANOMALIES

    Note over Func,Down: PUBLISH
    Func->>Snow: POST /api/sa_sub_publish_anomaly → read ANOMALIES rows
    Func->>EH: emit anomaly events
    EH->>Down: dispute workflow + Telecom Audit Portal UI / Cortex Analyst
```

---

## 5. Inside `sp_detect_anomalies` — the engine

This is the heart of the system. It runs **rule-based checks** first (deterministic,
cheap), then a **Cortex LLM narrative review** for price variances (explainable
reasoning for Finance). Every run is idempotent — it purges prior anomalies for the
invoice before inserting, so re-running produces a deterministic set.

```mermaid
flowchart TB
    START(["sp_detect_anomalies(invoice_id)"]):::have
    PURGE["Purge prior ANOMALIES<br/>for this invoice_id<br/>(idempotent re-run)"]:::have
    LOAD["Load SA_INVOICE_CHARGE rows<br/>joined to SA_ORDER_SERVICE<br/>+ SA_SERVICE_ORDER + CONTRACTS"]:::have

    START --> PURGE --> LOAD --> RULES

    subgraph RULES["Rule-based checks (deterministic)"]
        direction TB
        R1["_check_price_variance<br/>→ PRICE_VARIANCE"]
        R2["_check_unauthorized_nrc<br/>→ UNAUTHORIZED_NRC"]
        R3["_check_duplicate_billing<br/>→ DUPLICATE_BILLING"]
        R4["_check_missing_billing<br/>→ MISSING_BILLING"]
        R5["_check_phantom_billing<br/>→ PHANTOM_BILLING"]
        R6["_check_bandwidth_mismatch<br/>→ BANDWIDTH_MISMATCH"]
        R7["_check_contract_expiration<br/>→ CONTRACT_EXPIRATION"]
        R8["_check_orphan_circuit<br/>→ ORPHAN_CIRCUIT"]
    end

    RULES --> LLM
    LLM["Cortex LLM review of price variances<br/>→ PRICE_VARIANCE (detection_method='llm')<br/><i>narrative reasoning for Finance</i>"]:::have
    LLM --> WRITE
    WRITE["INSERT into ANOMALIES<br/>(type, severity, delta_pct,<br/>detection_method, cortex_reasoning)"]:::anom
    WRITE --> DONE(["return JSON summary"]):::have

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class R1,R2,R3,R4,R5,R6,R7,R8 have
```

**Two detection methods, one table:**

- `detection_method = 'rule'` — deterministic SQL/Python logic; fast; no LLM cost.
- `detection_method = 'llm'` — Cortex `COMPLETE` reviews flagged price variances and
  writes a human-readable `cortex_reasoning` VARIANT so Finance gets a "why" with
  each dispute.

---

## 6. The anomaly taxonomy

### 6.1 What each anomaly compares

```mermaid
mindmap
  root((ANOMALIES))
    Commercial (charged vs expected)
      PRICE_VARIANCE
      UNAUTHORIZED_NRC
      DUPLICATE_BILLING
      MISSING_BILLING
      PHANTOM_BILLING
      CONTRACT_EXPIRATION
    Technical (charged vs ordered)
      BANDWIDTH_MISMATCH
      ORPHAN_CIRCUIT
      SLA_MISMATCH
      INVENTORY_DRIFT
    Reimbursement (USAC cross-schema)
      REIMBURSEMENT_GAP
      DOUBLE_REIMBURSEMENT
      CREDIT_VS_INVOICE_MISMATCH
      DISCONNECTED_BILLED
      ORPHAN_CREDIT
    Extraction (LLM quality)
      DUPLICATE_LLM_EXTRACT
      LOW_CONFIDENCE_EXTRACT
      SHIPTO_NOT_IN_HCP
      INVOICE_VS_USAC_REIMBURSEMENT_GAP
```

### 6.2 Status of each anomaly type

| Anomaly | Compares | Data needed | Status |
|---|---|---|---|
| **PRICE_VARIANCE** | invoice amount vs contract MRC | SA_INVOICE_CHARGE + SA_ORDER_SERVICE | ✅ live (rule + LLM) |
| **UNAUTHORIZED_NRC** | invoice NRC vs order | SA_INVOICE_CHARGE | ✅ live |
| **DUPLICATE_BILLING** | multiple charges, same service+period | SA_INVOICE_CHARGE | ✅ live |
| **MISSING_BILLING** | active service, no charge | SA_ORDER_SERVICE + SA_INVOICE_CHARGE | ✅ live |
| **PHANTOM_BILLING** | charge with no contract | SA_INVOICE_CHARGE | ✅ live |
| **BANDWIDTH_MISMATCH** | billed vs ordered bandwidth | SA_INVOICE_CHARGE | ✅ live |
| **CONTRACT_EXPIRATION** | billing past term end | SA_SERVICE_ORDER | ✅ live |
| **ORPHAN_CIRCUIT** | charge references unknown circuit | SA_INVOICE_CHARGE + SA_SERVICE_INSTANCE | ✅ live |
| **SLA_MISMATCH** | billed vs contracted SLA | SA_ORDER_SERVICE (+ carrier SLA) | ⚠️ schema comment only, not emitted |
| **INVENTORY_DRIFT** | provisioned vs ordered | carrier inventory feed | ⚠️ data pipeline live; detection rule pending |
| **REIMBURSEMENT_GAP** | billed but no USAC credit | SA_INVOICE_CHARGE + USAC_CREDIT | 🔜 needs USAC data load |
| **DOUBLE_REIMBURSEMENT** | same circuit+period in 2 credits | USAC_CREDIT | 🔜 needs USAC data load |
| **CREDIT_VS_INVOICE_MISMATCH** | credit ≠ invoice × discount | USAC_CREDIT + SA_INVOICE_CHARGE | 🔜 needs USAC data load |
| **DISCONNECTED_BILLED** | HCP disconnected but credit posted | USAC_HCP + USAC_CREDIT | 🔜 needs USAC data load |
| **ORPHAN_CREDIT** | USAC credit, no matching charge | USAC_CREDIT + SA_INVOICE_CHARGE | 🔜 needs USAC data load |
| **DUPLICATE_LLM_EXTRACT** | same invoice extracted twice, diff total | LLM_INVOICE_EXTRACT | 🔜 needs anomaly code |
| **LOW_CONFIDENCE_EXTRACT** | extraction confidence below threshold | LLM_INVOICE_EXTRACT | 🔜 needs anomaly code |
| **SHIPTO_NOT_IN_HCP** | billed site not a known HCP | LLM_INVOICE_LINE + USAC_HCP | 🔜 needs both feeds |
| **INVOICE_VS_USAC_REIMBURSEMENT_GAP** | LLM line billed, no USAC credit | LLM_INVOICE_LINE + USAC_CREDIT | 🔜 needs both feeds |

---

## 7. Cross-schema enrichment — how the new schemas plug in

Two sibling schemas (`USAC_RHC_SCHEMA`, `INVOICE_EXTRACT_SCHEMA`) are introduced
in companion PRs (#14 and #15). They exist specifically to give anomaly detection
more context than billing-vs-contract alone.

```mermaid
flowchart LR
    subgraph CHARGED["CHARGED state"]
        CHARGE["SA_INVOICE_CHARGE<br/>circuit_id"]
        LLINE["LLM_INVOICE_LINE<br/>service_id"]
    end
    subgraph REIMB["REIMBURSEMENT context"]
        CREDIT["USAC_CREDIT<br/>related_circuit"]
        HCP["USAC_HCP<br/>rural_status"]
    end
    subgraph EXPECTED["EXPECTED state"]
        OS["SA_ORDER_SERVICE<br/>mrc / bandwidth"]
    end

    CHARGE -- "circuit_id = related_circuit" --> CREDIT
    LLINE -- "service_id = related_circuit" --> CREDIT
    LLINE -- "service_id" --> OS
    CREDIT --> HCP

    CHARGE --> A1["REIMBURSEMENT_GAP<br/>DOUBLE_REIMBURSEMENT<br/>CREDIT_VS_INVOICE_MISMATCH"]:::anom
    HCP --> A2["DISCONNECTED_BILLED<br/>SHIPTO_NOT_IN_HCP"]:::anom
    LLINE --> A3["DUPLICATE_LLM_EXTRACT<br/>LOW_CONFIDENCE_EXTRACT"]:::anom

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class CHARGE,LLINE,CREDIT,HCP,OS have
```

**Worked example (from the live data):** the Apex Fiber invoice loaded on
A typical multi-circuit invoice contains multiple distinct `service_id`s. The moment the USAC FY2026 Credit
Report CSV is loaded into `USAC_CREDIT`, the
`service_id = related_circuit` join lights up and every Apex Fiber circuit
that's billed-but-not-reimbursed surfaces as a `REIMBURSEMENT_GAP` anomaly.

---

## 8. Deployment view — what runs where

```mermaid
flowchart TB
    subgraph AZURE["Azure (per environment: dev / stage / prod)"]
        subgraph FUNCAPP["SA Function App (Python 3.12, ASE-hosted)"]
            MAIN["sa_func_main<br/>HTTP router:<br/>/health, /contracts/sas, /anomalies"]
            INGC["sa_sub_ingest_contract<br/>(Blob trigger)"]
            INGINV["sa_sub_ingest_inventory<br/>(Blob trigger — sa-inventory/incoming/csv)"]
            INGSO["sa_sub_ingest_service_order<br/>(HTTP /api/sa_sub_ingest_service_order)"]
            BRIDGE["sa_sub_bridge_invoice<br/>(Event Hub trigger)"]
            BRIDGEINV["sa_sub_bridge_inventory<br/>(Event Hub — eh-sa-inventory)<br/>CSV → Snowflake + emits InventoryBridged"]
            BRIDGEINVC["sa_sub_bridge_inventory_cosmos<br/>(Event Hub — eh-sa-inventory-bridged)<br/>InventoryBridged → Cosmos circuit docs"]
            SOFCON["sa_sub_sof_consumer<br/>(Event Hub — eh-sa-service-order-form)<br/>routes SOF by file type"]
            SOFAN["sa_sub_sof_analysis<br/>(Event Hub — eh-sa-sof-analysis)<br/>Azure OpenAI SOF extraction"]
            SOFRES["sa_sub_sof_consumer_result<br/>(Event Hub) → emits SOFExtracted"]
            SOFBR["sa_sub_bridge_sof<br/>(Event Hub — cg-sof-bridge)<br/>SOFExtracted → SA_SERVICE_ORDER"]
            TRIG["sa_sub_trigger_analysis<br/>(HTTP /api/sa_sub_trigger_analysis)"]
            PUB["sa_sub_publish_anomaly<br/>(HTTP /api/sa_sub_publish_anomaly)"]
            UPL["sa_sub_upload_orderform<br/>(HTTP) mints SAS + uploads SOF PDFs"]
            SHARED["src/shared<br/>(connectors, auth, logging, DLQ)"]
        end
        KV["Key Vault<br/>(Snowflake OAuth, EH conn)"]
        BLOB["Blob: sa-contracts, sa-inventory, sa-orderforms"]
        EHIN["Invoice MS Event Hub"]
        EHINV["eh-sa-inventory / eh-sa-inventory-bridged"]
        EHSOF["eh-sa-service-order-form / eh-sa-sof-analysis"]
        EHOUT["sa-anomalies Event Hub"]
        COSMOSINV["Cosmos DB<br/>inventory container<br/>(circuit-level docs)"]
    end

    subgraph SNOWFLAKE["Snowflake — TELECOM_AUDIT_DB"]
        SCH1["SERVICE_AGREEMENTS<br/>9 tables"]
        SCH2["USAC_RHC_SCHEMA<br/>3 tables"]
        SCH3["INVOICE_EXTRACT_SCHEMA<br/>2 tables"]
        PROCS["Snowpark procedures<br/>sp_extract_service_order<br/>sp_compare_invoice_to_contract<br/>sp_detect_anomalies"]
        CORTEX["Cortex COMPLETE<br/>(LLM narrative review)"]
        ANALYST["Cortex Analyst<br/>(semantic model → Telecom Audit Portal UI)"]
    end

    BLOB --> INGC
    BLOB --> INGINV
    INGC --> EHSOF
    EHINV --> BRIDGEINV
    EHINV --> BRIDGEINVC
    EHSOF --> SOFCON
    EHSOF --> SOFAN
    EHSOF --> SOFRES
    EHSOF --> SOFBR
    EHIN --> BRIDGE
    INGSO --> PROCS
    BRIDGE --> SCH1
    BRIDGEINV --> SCH1
    BRIDGEINV --> EHINV
    BRIDGEINVC --> COSMOSINV
    SOFBR --> SCH1
    TRIG --> PROCS
    PROCS --> SCH1
    PROCS --> CORTEX
    PUB --> SCH1
    PUB --> EHOUT
    FUNCAPP -. OAuth .-> KV
    SHARED -. managed identity .-> SNOWFLAKE
    SCH1 --> ANALYST
    SCH2 --> ANALYST
    SCH3 --> ANALYST

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    class MAIN,INGC,INGINV,INGSO,BRIDGE,BRIDGEINV,BRIDGEINVC,SOFCON,SOFAN,SOFRES,SOFBR,TRIG,PUB,UPL,SHARED,KV,BLOB,EHIN,EHINV,EHSOF,EHOUT,COSMOSINV,SCH1,SCH2,SCH3,PROCS,CORTEX,ANALYST have
```

---

## 9. Azure vs Snowflake — what lives where

The single most important architectural decision in SA is the **responsibility
split between Azure and Snowflake**. Get this wrong and you either (a) pull large
datasets out of Snowflake into Function App memory to compare them, or (b) try to
make HTTP calls and manage secrets from inside Snowpark. Neither scales. The rule:

> **Azure orchestrates and moves bytes. Snowflake stores, compares, and reasons.**
> Data gravity stays in Snowflake; the Function App never holds business data in
> memory longer than one request.

### 9.1 The responsibility boundary

```mermaid
flowchart TB
    subgraph AZ["AZURE — orchestration &amp; transport (stateless)"]
        direction TB
        AZ1["Receive triggers<br/>(HTTP, Blob, Event Hub)"]
        AZ2["AuthN / AuthZ<br/>(managed identity, Key Vault)"]
        AZ3["Mint upload SAS tokens"]
        AZ4["Move bytes to a Snowflake stage<br/>(PUT / blob → stage)"]
        AZ5["CALL Snowpark procedures<br/>(thin RPC, no business logic)"]
        AZ6["Publish anomaly events<br/>→ sa-anomalies Event Hub"]
        AZ7["CORS / SSRF guard / rate limit"]
    end

    subgraph SF["SNOWFLAKE — data, compute &amp; reasoning (stateful)"]
        direction TB
        SF1["Store canonical model<br/>(3 schemas, all tables)"]
        SF2["Extract structured data from PDFs<br/>(Cortex / Document AI)"]
        SF3["Match invoice ↔ contract<br/>(sp_compare_invoice_to_contract)"]
        SF4["Detect anomalies<br/>(sp_detect_anomalies — rules)"]
        SF5["LLM narrative review<br/>(Cortex COMPLETE)"]
        SF6["Cross-schema joins<br/>(USAC, invoice-extract)"]
        SF7["Serve analytics<br/>(Cortex Analyst → Telecom Audit Portal UI)"]
    end

    AZ -->|"CALL ... (proc, args)"| SF
    SF -->|"return JSON summary / result set"| AZ

    classDef az fill:#0b5394,stroke:#073763,color:#fff
    classDef sf fill:#29b5e8,stroke:#0b5e7d,color:#04222e
    class AZ1,AZ2,AZ3,AZ4,AZ5,AZ6,AZ7 az
    class SF1,SF2,SF3,SF4,SF5,SF6,SF7 sf
```

### 9.2 Decision rule — where does a new step belong?

```mermaid
flowchart TD
    Q0(["New processing step to add"]) --> Q1{"Does it need<br/>data already in<br/>Snowflake?"}
    Q1 -->|Yes| Q2{"Is it a comparison,<br/>aggregation, or<br/>LLM reasoning?"}
    Q1 -->|No| Q3{"Is it a trigger,<br/>auth, secret, or<br/>byte transfer?"}

    Q2 -->|Yes| SNOW["➜ SNOWFLAKE<br/>Snowpark procedure / SQL"]:::sf
    Q2 -->|"No — just shaping<br/>one row for transport"| MAYBE{"Single row<br/>or whole set?"}
    MAYBE -->|"Whole set"| SNOW
    MAYBE -->|"Single row"| AZURE["➜ AZURE<br/>Function handler"]:::az

    Q3 -->|Yes| AZURE
    Q3 -->|"No — it's actually<br/>business logic"| SNOW

    classDef az fill:#0b5394,stroke:#073763,color:#fff
    classDef sf fill:#29b5e8,stroke:#0b5e7d,color:#04222e
```

**Plain-English version:** if the step *touches more than one row of business data*
or *makes a decision about that data*, it belongs in Snowflake. If it's a
trigger, a credential, a CORS check, or moving a file, it belongs in Azure.

### 9.3 The split applied to each pipeline stage

```mermaid
flowchart LR
    subgraph INGEST["Stage 1 — Ingest"]
        direction TB
        I_AZ["AZURE<br/>• receive upload / event<br/>• validate envelope<br/>• PUT to stage / MERGE header"]:::az
        I_SF["SNOWFLAKE<br/>• COPY INTO landing<br/>• Cortex extract → canonical rows"]:::sf
        I_AZ --> I_SF
    end
    subgraph ANALYZE["Stage 2 — Analyze"]
        direction TB
        A_AZ["AZURE<br/>• POST /api/sa_sub_trigger_analysis (invoice_id)<br/>• CALL proc, await result"]:::az
        A_SF["SNOWFLAKE<br/>• match invoice ↔ contract<br/>• compute delta_pct<br/>• write SA_INVOICE_CHARGE"]:::sf
        A_AZ --> A_SF
    end
    subgraph DETECT["Stage 3 — Detect"]
        direction TB
        D_AZ["AZURE<br/>• CALL sp_detect_anomalies"]:::az
        D_SF["SNOWFLAKE<br/>• 8 rule checks<br/>• Cortex LLM review<br/>• write ANOMALIES"]:::sf
        D_AZ --> D_SF
    end
    subgraph PUBLISH["Stage 4 — Publish"]
        direction TB
        P_SF["SNOWFLAKE<br/>• SELECT anomalies for invoice"]:::sf
        P_AZ["AZURE<br/>• read result set<br/>• emit to sa-anomalies EH<br/>• never stores the rows"]:::az
        P_SF --> P_AZ
    end

    INGEST --> ANALYZE --> DETECT --> PUBLISH

    classDef az fill:#0b5394,stroke:#073763,color:#fff
    classDef sf fill:#29b5e8,stroke:#0b5e7d,color:#04222e
```

### 9.4 Responsibility matrix

| Concern | Azure (Function App) | Snowflake (Snowpark / Cortex) |
|---|---|---|
| Trigger / scheduling | ✅ HTTP, Blob, Event Hub triggers | ⬜ (future: Streams + Tasks) |
| Authentication / secrets | ✅ managed identity, Key Vault | ⬜ |
| Upload tokens (SAS) | ✅ mint short-lived SAS | ⬜ |
| Byte transport (PDF/CSV/JSON → stage) | ✅ PUT / blob→stage | ⬜ |
| Envelope validation (is this well-formed JSON?) | ✅ at the boundary | ⬜ |
| **Canonical data storage** | ⬜ | ✅ all 3 schemas |
| **PDF → structured extraction** | ⬜ | ✅ Cortex / Document AI |
| **Invoice ↔ contract matching** | ⬜ | ✅ `sp_compare_invoice_to_contract` |
| **Anomaly detection rules** | ⬜ | ✅ `sp_detect_anomalies` |
| **LLM narrative reasoning** | ⬜ | ✅ Cortex `COMPLETE` |
| **Cross-schema enrichment joins** | ⬜ | ✅ USAC / invoice-extract |
| Anomaly event publish | ✅ read result, emit to EH | ⬜ |
| Analytics / NL query | ⬜ | ✅ Cortex Analyst → Telecom Audit Portal UI |
| CORS / SSRF guard / rate limit | ✅ at the HTTP edge | ⬜ |

### 9.5 Anti-patterns to avoid (call these out in review)

```mermaid
flowchart TB
    BAD1["❌ Pull SA_INVOICE_CHARGE rows into<br/>the Function App and compare in Python"]:::bad
    GOOD1["✅ CALL a Snowpark proc that compares<br/>in-database, return only the summary"]:::good
    BAD2["❌ Make outbound HTTP / manage vendor<br/>secrets from inside Snowpark"]:::bad
    GOOD2["✅ Azure holds secrets + makes calls;<br/>Snowflake gets clean rows on a stage"]:::good
    BAD3["❌ Put business thresholds (delta_pct,<br/>severity cutoffs) in Function App code"]:::bad
    GOOD3["✅ Thresholds live with the data in the<br/>Snowpark procedure / config table"]:::good

    BAD1 -.fix.-> GOOD1
    BAD2 -.fix.-> GOOD2
    BAD3 -.fix.-> GOOD3

    classDef bad fill:#7f1d1d,stroke:#450a0a,color:#fff
    classDef good fill:#0b6e4f,stroke:#073b29,color:#fff
```

---

## 10. What is live vs pending

```mermaid
flowchart LR
    subgraph LIVE["✅ Live in v1"]
        L1["EXPECTED: Service Order ingestion (structured + PDF via SOF pipeline); SOF LLM extraction live"]
        L2["CHARGED: invoice bridge + matching"]
        L3["8 rule anomalies + LLM price-variance review; invoice anomaly_status (PASS/WARNING/FAIL)"]
        L4["USAC_RHC_SCHEMA + INVOICE_EXTRACT_SCHEMA (created, Apex Fiber loaded)"]
        L5["sa-anomalies Event Hub publish"]
        L6["DEPLOYED: carrier inventory pipeline live (sa_sub_bridge_inventory → Snowflake + Cosmos per-circuit docs)<br/>One Cosmos doc per circuit (latest snapshot wins); freshness guard prevents older uploads overwriting newer data"]
    end
    subgraph PENDING["🔜 Pending feeds / code"]
        P1["USAC CSV loader → unlocks 5 reimbursement anomalies"]
        P2["INVENTORY_DRIFT anomaly rule (data pipeline exists; detection rule pending)"]
        P3["OBSERVED: Network Telemetry → idle-circuit detection (taxonomy TBD)"]
        P4["ServiceNow/CMDB write-back of anomalies"]
        P5["SLA_MISMATCH rule (schema comment only today)"]
    end
    LIVE --> PENDING

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef future fill:#6b7280,stroke:#374151,color:#fff
    class L1,L2,L3,L4,L5,L6 have
    class P1,P2,P3,P4,P5 future
```

---

## 11. References

| Topic | Document |
|---|---|
| Deployment phases + known spec gaps | [ROADMAP.md](./ROADMAP.md) |
| USAC schema + CSV mapping | [docs/plans/usac-rhc-data-ingestion.md](../plans/usac-rhc-data-ingestion.md) |
| LLM invoice extract schema | [docs/plans/llm-invoice-extract-ingestion.md](../plans/llm-invoice-extract-ingestion.md) |
| Snowflake role hierarchy | [docs/standards/snowflake_role_management_standards.md](../standards/snowflake_role_management_standards.md) |
| Core table DDL | [db/schema/003_tables.sql](../../db/schema/003_tables.sql) |
| Anomaly engine | [db/snowpark/procedures/sp_detect_anomalies.py](../../db/snowpark/procedures/sp_detect_anomalies.py) |

---

## 12. Talking points for the dev-team review

1. **Snowflake-native by design.** The Function App is a thin orchestrator; all
   comparison and anomaly logic is Snowpark inside Snowflake. This keeps data
   gravity where the data is and lets Cortex Analyst expose anomalies to the Telecom Audit Portal
   UI without another hop.
2. **The four-state model is the mental model.** Every anomaly is "two of {expected,
   deployed, charged, observed} disagree." New anomaly types slot into that frame.
3. **Common circuit key is the integration seam.** `circuit_id` / `related_circuit`
   / `service_id` is the same carrier identifier across all three schemas — that's
   what makes cross-schema enrichment a single JOIN, not an ETL project.
4. **Idempotent + explainable.** Re-running detection is deterministic (purge then
   insert); LLM review attaches human-readable reasoning for Finance disputes.
5. **v1 covers commercial anomalies; v2 adds inventory + telemetry + reimbursement.**
   The schema is already shaped for all of them — we're waiting on feeds, not
   redesigns.
6. **Azure orchestrates, Snowflake reasons (see [§9](#9-azure-vs-snowflake--what-lives-where)).**
   The boundary test is simple: if a step touches more than one row of business data
   or makes a decision about it, it's Snowpark; if it's a trigger, a credential, a
   CORS check, or moving a file, it's the Function App. Keep thresholds and matching
   logic out of Azure code so they live with the data.
