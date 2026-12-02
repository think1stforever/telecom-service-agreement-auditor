# Service Agreements — Architecture

> Vendor MSA / Service Order ingest, Snowflake-native invoice anomaly detection, and dispute-queue dispatch for the Telecom Audit Portal (SA) program.

**Related:** [SOF Data Pipeline Retrospective](sof-pipeline-retrospective.md) — as-built SOF pipeline, design decisions, what tripped us up, and known gaps.

## Contents

1. [Executive overview](#1-executive-overview)
2. [Domain model](#2-domain-model)
3. [High-level architecture](#3-high-level-architecture)
4. [Ingestion paths](#4-ingestion-paths)
5. [Anomaly detection pipeline](#5-anomaly-detection-pipeline)
6. [Snowflake schema](#6-snowflake-schema)
7. [Tech stack & deployment](#7-tech-stack--deployment)
8. [Security & compliance](#8-security--compliance)
9. [ADO story map](#9-ado-story-map)
10. [Open questions](#10-open-questions)
11. [Appendix A — Folder reference](#appendix-a--folder-reference)

---

## 1. Executive overview

> **Status: live (dev/stage/prod deployed).** Function App, canonical Snowflake schema, Snowpark procedures, Terraform, and the full inventory pipeline are deployed. The system is actively ingesting Apex Fiber carrier inventory CSVs, bridging invoices from the SA Invoice MS, and writing circuit-level docs to Cosmos DB. Smoke tests have passed against live Apex Fiber data in dev. The diagrams below reflect the running architecture as of 2026-06-30.

Vendor billing for Meridian Health telecom services produces three document types that today live in disconnected systems: **Master Service Agreements** (terms and conditions — SLAs, indemnity, governance), **Service Order Forms** (the pricing authority for specific contracted services — rates, locations, speeds and feeds, MRC/NRC), and **invoices** (bills issued against those SOs). Drift between any pair — invoice price vs SO rate, SO terms vs MSA SLAs/indemnity, new line items not on any SO — is detected manually today, if at all.

This monorepo owns the full stack to fix that:

```mermaid
flowchart LR
    A[Telecom Audit Portal UI<br/>upload contract / SO] --> B[Function App<br/>ingest + bridge]
    B --> C[(Snowflake<br/>CONTRACTS · SA_SERVICE_ORDER<br/>SA_ORDER_SERVICE · INVOICES_REF<br/>SA_INVOICE_CHARGE · ANOMALIES)]
    D[Invoice MS<br/>Event Hub output] --> B
    C --> E[Snowpark Python<br/>compare + classify]
    E --> F[Cortex LLM<br/>unstructured term review]
    E --> G[Event Hub<br/>sa-anomalies]
    G --> H[Dispute workflow<br/>downstream consumer]
    C --> I[Cortex Analyst<br/>semantic layer for Telecom Audit Portal UI]

    style C fill:#1971c2,color:#fff
    style E fill:#4c6ef5,color:#fff
    style F fill:#4c6ef5,color:#fff
```

**Key decisions locked**

| Area | Decision |
|---|---|
| Source of truth for raw PDFs | Azure Blob (backup); Snowflake internal stage (primary going forward) |
| Source of truth for normalized data | Snowflake tables under `TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS` |
| Comparison runtime | Snowpark Python procedures (no Azure compute for analytics) |
| Anomaly detection approach | Hybrid — rules for structured fields, Cortex LLM for unstructured terms |
| Invoice data input | Consumed from existing invoice MS Event Hub output (no re-ingest of raw PDFs) |
| Anomaly output | Azure Event Hub (`sa-anomalies`) for downstream dispute workflow |
| Repo shape | Monorepo (Function App + Snowflake DDL + Snowpark + IaC) |

---

## 2. Domain model

The hierarchy is strictly nested: every Service Order belongs to one MSA (governance / T&Cs), every invoice line item maps to at most one Service Order (which carries the contracted price).

```mermaid
classDiagram
    class Contract_MSA {
        contract_id PK
        vendor_id
        msa_reference
        effective_date
        expiry_date
        blob_path
        raw_text VARIANT
        status
        note "T&Cs only — SLAs, indemnity, governance"
    }
    class ServiceOrder {
        so_id PK
        contract_id FK
        provider
        customer
        order_type
        effective_date
        term_months
        ethernet_mrc
        ethernet_nrc
        internet_mrc
        internet_nrc
        total_mrc
        total_nrc
        validation_passed
        note "Pricing authority"
    }
    class OrderService {
        service_id PK
        so_id FK
        service_family
        product_type
        bandwidth_mbps
        mrc
        nrc
        service_level
        handoff_a
        handoff_z
        confidence_scores VARIANT
        location_a_id FK
        location_z_id FK
    }
    class InvoiceRef {
        invoice_id PK
        vendor_id
        account_scope_key
        period_start
        period_end
        line_items VARIANT
        total_amount
        blob_path
    }
    class InvoiceCharge {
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
    }
    class Anomaly {
        anomaly_id PK
        invoice_id FK
        so_id FK
        contract_id FK
        charge_id FK
        anomaly_type
        severity
        invoice_amount
        expected_amount
        delta_pct
        detection_method
        cortex_reasoning VARIANT
        status
        event_hub_sequence_number
    }

    Contract_MSA "1" --> "*" ServiceOrder : governs (T&Cs)
    ServiceOrder "1" --> "*" OrderService : prices each line
    InvoiceRef "1" --> "*" InvoiceCharge : composed of
    OrderService "0..1" --> "*" InvoiceCharge : matched by
    InvoiceCharge "1" --> "*" Anomaly : flagged
    ServiceOrder "0..1" --> "*" Anomaly : expected
    Contract_MSA "0..1" --> "*" Anomaly : referenced
```

**Comparison chain at runtime:**

`Invoice line item → find matching Service Order → read contracted rate from the SO → compare invoice price/qty/charges against the SO (MSA consulted only for SLA/T&C context) → if delta exceeds threshold OR LLM flags narrative deviation → write Anomaly → publish to Event Hub`

---

## 3. High-level architecture

```mermaid
graph TB
    subgraph Telecom Audit Portal["Telecom Audit Portal UI (separate repo)"]
        UI["Contract & SO upload<br/>Anomaly review"]
    end

    subgraph FA["Azure Function App (Python)"]
        direction TB
        FuncMain["sa_func_main<br/>HTTP router"]
        UploadSOF["sa_sub_upload_orderform<br/>HTTP POST PDF → Blob sa-orderforms"]
        IngContract["sa_sub_ingest_contract<br/>blob trigger → emits IngestSOF to EH"]
        ContractStoreScan["sa_sub_contract_store_scan<br/>timer → Contract Store PDFs → IngestSOF"]
        IngInv["sa_sub_ingest_inventory<br/>blob trigger → EH sa-inventory"]
        IngSO["sa_sub_ingest_service_order<br/>HTTP POST → SF table"]
        BridgeInv["sa_sub_bridge_invoice<br/>blob trigger → invoice + stage request"]
        BridgeInvPipe["sa_sub_bridge_inventory<br/>EH trigger → SF + Cosmos circuits"]
        BridgeInvCosmos["sa_sub_bridge_inventory_cosmos<br/>EH trigger → Cosmos snapshot (opt-in)"]
        SofCon["sa_sub_sof_consumer<br/>EH trigger → routes SOF by type"]
        SofAn["sa_sub_sof_analysis<br/>EH trigger → Azure OpenAI extraction"]
        SofRes["sa_sub_sof_consumer_result<br/>EH trigger → emits SOFExtracted"]
        SofBr["sa_sub_bridge_sof<br/>EH trigger → SA_SERVICE_ORDER"]
        BridgeSOCosmos["sa_sub_bridge_service_orders_cosmos<br/>EH trigger → Cosmos service-orders"]
        TrigAnalysis["sa_sub_trigger_analysis<br/>HTTP POST → Snowpark sproc"]
        PubAnomaly["sa_sub_publish_anomaly<br/>Snowpark webhook → Event Hub"]
        HistScan["sa_sub_historical_line_item_scan<br/>timer → leased ledger/outbox"]
        Shared["src/shared<br/>SF conn · Azure cred · EH producer · DLQ · log"]
    end

    subgraph Azure["Azure resources"]
        Blob["Blob<br/>sa-contracts, sa-orderforms, sa-inventory,<br/>sa-hist-coordination"]
        ContractStoreBlob["Contract Store Blob<br/><contract-store-account>/<container>"]
        EHIn["Event Hub<br/>invoice MS output"]
        EHInv["eh-sa-inventory / eh-sa-inventory-bridged"]
        EHSof["eh-sa-service-order-form / eh-sa-sof-analysis"]
        EHOut["Event Hub<br/>sa-anomalies"]
        KV["Key Vault<br/>SF creds + EH conns"]
        Cosmos["Cosmos DB<br/>inventory + service-orders containers<br/>(circuit-level docs)"]
    end

    subgraph SF["Snowflake (TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS)"]
        Stage["@SA_CONTRACT_STAGE<br/>@SA_SERVICE_ORDER_STAGE"]
        Tables["CONTRACTS · SA_SERVICE_ORDER<br/>SA_ORDER_SERVICE · SA_LOCATION<br/>INVOICES_REF · SA_INVOICE_CHARGE<br/>SA_SERVICE_INSTANCE · ANOMALIES"]
        Pipe["SA_CONTRACT_PIPE<br/>SA_SERVICE_ORDER_PIPE<br/>(AUTO_INGEST=FALSE — manual REFRESH)"]
        Snowpark["Snowpark procedures<br/>sp_compare_invoice_to_contract<br/>sp_detect_anomalies"]
        HistLedger["SA_HIST_* ledger<br/>stage requests · period pairs · findings · outbox"]
        Cortex["Cortex LLM<br/>+ Cortex Analyst"]
    end

    subgraph Invoices["Invoice MS (existing)"]
        InvMS["DI extraction<br/>+ structured invoice JSON output"]
    end

    UI -->|PUT contract PDF via SAS| Blob
    UI -->|POST SO data| IngSO
    UI -->|GET anomalies via Cortex Analyst| Cortex

    Blob -->|blob created event| IngContract
    Blob -->|blob created event| IngInv
    EcmsBlob -->|timer scan Contract PDFs| EcmsScan
    IngContract --> EHSof
    EcmsScan --> EHSof
    EHSof --> SofCon
    EHSof --> SofAn
    EHSof --> SofRes
    EHSof --> SofBr --> Tables
    EHSof --> BridgeSOCosmos --> Cosmos
    EHIn --> Tables
    Blob -->|invoice JSON: sa-orderforms/incoming| BridgeInv --> Tables
    EHInv --> BridgeInvPipe --> Tables
    EHInv --> BridgeInvCosmos --> Cosmos
    BridgeInvPipe --> EHInv
    IngInv --> EHInv

    UI -->|POST analyze invoice_id| TrigAnalysis
    TrigAnalysis --> Snowpark
    Snowpark --> Cortex
    Snowpark --> Tables
    HistScan --> HistLedger

    Snowpark -->|webhook| PubAnomaly
    PubAnomaly --> EHOut
    EHOut -->|consumed by| Disputes["Dispute workflow<br/>(downstream)"]

    FuncMain -.shared logger.- Shared
    IngContract -.- Shared
    IngSO -.- Shared
    BridgeInv -.- Shared
    TrigAnalysis -.- Shared
    PubAnomaly -.- Shared

    Shared --> KV

    style Tables fill:#1971c2,color:#fff
    style Snowpark fill:#4c6ef5,color:#fff
    style Cortex fill:#4c6ef5,color:#fff
    style EHOut fill:#2f9e44,color:#fff
```

---

## 4. Ingestion paths

### 4.1 Contract (MSA) PDF

The upload surface is the Azure Blob container `sa-contracts` (Telecom Audit Portal UI uses a short-lived SAS minted by `sa_func_main`). `sa_sub_ingest_contract` is a `blobTrigger` that fires on blob create. When the uploaded file is detected as a Service Order Form (by path/extension), it publishes an `IngestSOF` event to `eh-sa-service-order-form`. The SOF pipeline (`sof_consumer` → `sof_analysis` → `sof_consumer_result` → `bridge_sof`) then extracts and persists structured data to `SA_SERVICE_ORDER` + `SA_ORDER_SERVICE`. Raw PDFs stay in Blob as the system of record.

For Service Order Forms, `sa_sub_upload_orderform` (`POST /sa/v1/sa_sub_upload_orderform?vendor_name=…&file_name=….pdf`, body = PDF bytes) is a server-side alternative to direct-to-blob SAS upload: it validates `vendor_name`/content-type/size, then writes the PDF to `sa-orderforms/incoming/pdf/{vendor}/{file}.pdf` using the Function App managed identity. Because the function runs inside the VNet, callers reach it via APIM without needing PrivateLink access or a SAS. The drop location is the same path the SOF pipeline consumes, so downstream processing is unchanged.

For Apex Fiber PDFs already stored in the Contract Store, `sa_sub_contract_store_scan` polls `<contract-store-account>/<container>/contracts/site-files/` on a timer once the environment explicitly enables the scanner and configures Contract Store Blob access. It first filters `Contract` attachments by filename, DLQs non-PDF Contract attachments, then identifies Apex Fiber by filename evidence (`Apex Fiber` / `ApexFiber` / `AFN`) or by PDF text content. Matching PDFs are copied into `sa-orderforms/incoming/pdf/apex-fiber/{document_id}.pdf` and emitted as `IngestSOF`, so the same `sof_consumer → sof_analysis → sof_consumer_result` path extracts canonical fields. The scanner uses a deterministic source-derived `document_id` and skips blobs whose processed JSON already exists, making timer re-runs idempotent. Each timer run caps the number of source blobs evaluated with `CONTRACT_STORE_SCAN_BATCH_SIZE` to bound runtime and Blob listing cost.

The LLM extraction result includes `canonical_service_orders[]` with one record per circuit: `circuit_id`, `negotiated_price`, `service_type`, `address`, `vendor_name`, and `effective_date`. `sa_sub_bridge_service_orders_cosmos` consumes `SOFExtracted` events independently of the Snowflake bridge and upserts each canonical circuit into Cosmos DB `telecom_audit/service-orders` with `id = circuit_id` and partition field `vendor_name`. Parse failures, missing canonical fields, blob hydration failures, and Cosmos write failures go to the SA DLQ.

Operational lookup uses `sa_func_main` `GET /service-orders?circuit_id=...` or `GET /service-orders?vendor_name=...`. Passing both `circuit_id` and `vendor_name` performs a Cosmos point read; `circuit_id` alone performs a bounded cross-partition lookup.

Viewing the saved Service Order Form PDF uses `sa_func_main` `GET /service-orders/pdf?circuit_id=...&vendor_name=...`. Both parameters are required (400 otherwise); the handler point-reads the Cosmos `service-orders` document, resolves the stored `url_attachments.pdf` blob URL, and streams the bytes back as `application/pdf` with `Content-Disposition: inline; filename="SOF-<circuit_id>.pdf"` so the browser renders it inline. The blob URL is validated against the configured `BLOB_ACCOUNT_NAME` storage account and the `sa-orderforms/` container prefix before any managed-identity download; a missing document, missing PDF attachment, or a URL that fails validation returns 404.

Per-line invoice detail uses `sa_func_main` `GET /invoice-charges`, which accepts either `invoice_number` or `invoice_id` (if both are supplied, `invoice_number` takes precedence). It returns each line charge with its invoiced amount, SOF contracted amount, delta percent, match status, and any linked anomaly (type, severity, status, description).

Trailing cost context for the invoice-detail trend chart and the per-line "vs last month / vs 12-mo avg" columns uses `sa_func_main` `GET /cost-history`, which accepts either `invoice_number` (preferred) or `invoice_id` and echoes back whichever was supplied as `invoiceNumber`/`invoiceId` (the other is `null`). For the circuits on the target invoice, it returns the last 12 months of recurring (`charge_type = 'MRC'`) `SA_INVOICE_CHARGE` activity as `monthlyTotals[] {month, total}` (summed per extract month) and `circuitAverages[] {circuit_id, last_month_cost, avg_12_month_cost}`, plus `previousCost`/`previousTotal` (prior month) and `avg12MonthCost`/`avg12MonthTotal` (trailing mean). Per-circuit figures are aggregated to a `(circuit, month)` total before averaging, so a circuit with multiple MRC lines in one month is not double-weighted. Only recurring charges are counted (NRC/usage/adjustment are excluded), and `SA_INVOICE_CHARGE` does not carry tax, so all `*Tax` fields are `0`. Callers treat this endpoint as optional enrichment: the Telecom Audit Portal detail page degrades to a single current-period bar and MRC-based line comparisons when it is unavailable.

Aggregated anomaly counts for a list of invoices use `sa_func_main` `POST /anomalies` with body `{ "invoice_numbers": ["1001005", "1001006", ...] }`. It resolves each `invoice_number` to its most recent extract (`LLM_INVOICE_EXTRACT`, latest `ingested_at` per number) and returns `{ "1001005": { "has_anomaly": true, "count": 2 }, ... }`. Every requested number appears in the response; numbers with no matching extract or no anomalies default to `{ "has_anomaly": false, "count": 0 }`. Input is deduped server-side, capped at 500 numbers per request, and an empty or non-array `invoice_numbers` returns 400. This single-query endpoint replaces the per-invoice fan-out from Telecom Audit Portal; the existing `GET /anomalies?invoice_number=X` route remains available for backward compatibility.

The Function App managed identity must have `Storage Blob Data Reader` on the Contract Store source container `<contract-store-account>/<container>` (or the storage account scope if container-scoped RBAC is not available). Terraform exposes `contract_store_scan_enabled`, the Contract Store source settings, and `contract_store_blob_container_resource_id` for environments where this grant can be managed from this repo; otherwise the grant must be applied by the Contract Store storage owner before enabling the scanner.


```mermaid
sequenceDiagram
    participant UI as Telecom Audit Portal UI
    participant Blob as Azure Blob\nsa-contracts
    participant FA as sa_sub_ingest_contract\n(blobTrigger)
    participant Stage as @SA_CONTRACT_STAGE
    participant Pipe as SA_CONTRACT_PIPE\n(AUTO_INGEST=FALSE)
    participant T as CONTRACTS table

    UI->>Blob: PUT {vendor}/{contract_id}.pdf (via SAS)
    Blob-->>FA: blob created event
    FA->>FA: extract { contract_id, vendor_id, blob_path, raw_text }
    FA->>Stage: PUT @SA_CONTRACT_STAGE/{contract_id}.json
    FA->>Pipe: ALTER PIPE SA_CONTRACT_PIPE REFRESH
    Pipe->>T: COPY INTO CONTRACTS (FILE_FORMAT=JSON)
```

Blob is the **system of record for the raw PDF**; the Snowflake stage holds an extracted JSON sidecar that the pipe COPYs into `CONTRACTS`. Deeper PDF parsing (full clause extraction) happens later via Cortex Document AI — out of scope for v1, where `raw_text VARIANT` stays as the lightweight metadata payload written at ingest time.

### 4.2 Service Order (structured)

Service Orders arrive as structured payloads (EDI / portal export / manual entry) — no PDF parse step:

```mermaid
sequenceDiagram
    participant UI as Telecom Audit Portal UI
    participant FA as sa_sub_ingest_service_order
    participant T as SA_SERVICE_ORDER table

    UI->>FA: POST /service-order { contract_id, circuit_ids, unit_price, ... }
    FA->>FA: validate against CONTRACTS.contract_id
    FA->>T: INSERT row
    FA-->>UI: 201 { so_id }
```

### 4.3 Invoice bridge (consume existing MS output)

The invoice MS already extracts structured invoice line items via Document Intelligence and writes
normalized JSON to `sa-orderforms/incoming/{name}`. We **do not** re-process the raw PDFs:

```mermaid
sequenceDiagram
    participant InvMS as Invoice MS
    participant Blob as Blob sa-orderforms/incoming
    participant FA as sa_sub_bridge_invoice
    participant T as INVOICES_REF table
    participant R as SA_HIST_STAGE_REQUEST
    participant Scan as historical timer + Blob lease

    InvMS->>Blob: write normalized invoice JSON
    Blob->>FA: trigger (at-least-once)
    FA->>T: MERGE invoice_id (idempotent)
    FA->>R: MERGE scope request in the same transaction
    FA-->>Blob: acknowledge after transaction commit
    Scan->>Scan: acquire finite renewable Blob lease
    Scan->>R: claim/reconcile pending scope
```

The `blob_path` is preserved as a backup pointer to the raw invoice PDF in case manual re-extraction is needed during dispute resolution.

---

## 5. Anomaly detection pipeline

> **Rule-by-rule inventory:** for the full catalog of implemented rules (business
> purpose, data sources, fields, methodology, technical references, and live Stage
> evidence), see [anomaly-rule-inventory.md](./anomaly-rule-inventory.md).

Detection is **hybrid**:

| Layer | Runtime | Catches |
|---|---|---|
| Rules (deterministic) | Snowpark Python `sp_compare_invoice_to_contract` | Unit-price delta vs SO rate; quantity drift; charge codes not on any SO; total-amount math errors |
| LLM (probabilistic) | Cortex (`SNOWFLAKE.CORTEX.COMPLETE`) called from `sp_detect_anomalies` | Narrative rate amendments on the SO; footnote amendments; SLA / indemnity language drift relative to the governing MSA; unstructured charge descriptions that don't match any SO line |

```mermaid
flowchart TB
    Trigger[sa_sub_trigger_analysis<br/>HTTP POST {invoice_id}] --> Sproc[sp_compare_invoice_to_contract]
    Sproc --> JoinPath[JOIN SA_INVOICE_CHARGE<br/>→ SA_ORDER_SERVICE<br/>→ SA_SERVICE_ORDER<br/>→ CONTRACTS]
    JoinPath --> Rules{For each line item<br/>apply rules}
    Rules -->|delta_pct > threshold| WriteRule[Write ANOMALY<br/>detection_method='rule']
    Rules -->|narrative term suspicious| LLMCall[CORTEX.COMPLETE<br/>contract excerpt + invoice excerpt]
    LLMCall --> Reason[Parse Cortex reasoning]
    Reason --> WriteLLM[Write ANOMALY<br/>detection_method='llm'<br/>cortex_reasoning VARIANT]
    WriteRule --> Pub[Webhook → sa_sub_publish_anomaly]
    WriteLLM --> Pub
    Pub --> EH[(Event Hub<br/>sa-anomalies)]

    style WriteRule fill:#fab005
    style WriteLLM fill:#4c6ef5,color:#fff
    style EH fill:#2f9e44,color:#fff
```

**Duplicate anomaly idempotency.** Duplicate-circuit writes use a stable identity
derived from the invoice, anomaly type, detection method, and source charge. The
`MERGE` matches the fully guarded natural key `(invoice_id, exact anomaly_type,
detection_method, nullable-safe charge_id)` so exact-new-type random-ID rows retain
their `anomaly_id` and operator `status`. A point lookup detects an unrelated row
that already owns the deterministic candidate ID; that new natural key receives a
UUID fallback while replay remains idempotent through the natural key.

Historical `DUPLICATE_BILLING` rows are not alias-matched or migrated: the previous
unordered occurrence sequence cannot be reconstructed, so every legacy row remains
separately visible with its original identity, status, and source charge. An
explicit transaction locks the invoice header row before refresh writes, serializing
successful procedure replays for one invoice. The standard-table primary key remains
unenforced, so direct table writers or callers that bypass this transaction lock
remain residual risks.

Duplicate-circuit findings, including legacy rows, are excluded from refresh purges
and are not auto-resolved or deleted when a later replay no longer detects the
source condition. Other rule/LLM findings retain the prior refresh behavior. The
Event Hub publish step records `event_hub_sequence_number` back onto the row to
prove the dispatch happened.

**Severity classification.** Rule-based anomalies set severity from configurable thresholds (e.g. `delta_pct >= 10%` → `high`). LLM anomalies inherit severity from a `cortex_reasoning.severity` field returned in the structured prompt response.

**Duplicate circuits.** Rule 6 in `sp_detect_anomalies` uppercases circuit IDs and strips non-alphanumeric characters to apply the canonical connection-key contract. It flags additional occurrences only when service periods overlap or a period date is ambiguous; adjacent non-overlapping periods on a multi-month back-billed/true-up invoice are not duplicate billing. Blank and punctuation-only IDs are ignored. Each finding description includes the canonical circuit ID, total occurrence count, occurrence number, all occurrence amounts in deterministic charge-ID order, and the flagged charge's own `billing_period_start=<ISO-or-unknown>; billing_period_end=<ISO-or-unknown>`.

**Charge identity and finance summaries.** `sp_compare_invoice_to_contract` persists each
invoice line with an atomic `MERGE` keyed by `invoice_id + line_index` and a
deterministic charge identity, so replay does not use a read-then-random-ID insert.
Detector and inventory summaries report positive overcharge exposure separately
from underbilling and include before/after review-population counts.

### Historical line-item findings (additive, disabled by default)

When `SA_HIST_ENABLED=true`, the Blob bridge atomically upserts `INVOICES_REF`
and a versioned `SA_HIST_STAGE_REQUEST`; it never synchronously writes
`SA_HIST_RUN` or propagates a historical lock error to Blob redelivery. The
feature-gated timer reconciles requestless historical scopes from
`INVOICES_REF`, claims due requests, and uses a finite renewable lease on the
private `sa-hist-coordination` container before staging the trailing 12-month
window. A claimed request commits one deterministic period pair, stores the
next pair ID in `NEXT_PERIOD_PAIR_ID`, and returns to `PENDING`; only the
terminal pair marks the request `COMPLETE`. A newer ingress version resets that
cursor, so an older worker cannot mark newer work complete. The worker renews
its owner-checked durable request claim at staging boundaries and with a
rate-limited heartbeat while a bounded Snowflake statement is in flight. Failed
work remains `RETRY` with bounded backoff and non-sensitive error
classification. Every timer-worker Snowflake session sets
`STATEMENT_TIMEOUT_IN_SECONDS` to a maximum of 300 seconds and
`ABORT_DETACHED_QUERY=true`; `LOCK_TIMEOUT` defaults to 60 seconds. The worker
uses `SA_HIST_INVOCATION_BUDGET_SECONDS` (1200 seconds by default) and reserves
two statement timeouts plus 120 seconds for cleanup before the 30-minute
Function host timeout. Terraform validates these bounds, so lock contention
becomes a durable retry and an abrupt worker loss cannot leave a query running
indefinitely.

The same lease gates existing `PENDING`/`RETRY` period-pair scanning. Each pair
is committed through one Snowflake ledger transaction, which creates durable
outbox intents. The path never calls Cortex or writes `ANOMALIES`. The
deterministic comparator emits only `MISSING`, `NEW_ITEM_ADDED`, and
`CHANGE_IN_SPEED_OR_COST` findings after identity, completeness, watermark, and
tolerance checks. Incomplete, ambiguous, conflicting, or late evidence is
quarantined with a typed data-quality state.

Historical evidence is persisted atomically to the `SA_HIST_*` ledger tables
and published through an idempotent outbox as
`sa.historical.finding.v1`. The additive
`GET /api/sa_func_main/historical-anomalies` route requires a Function key plus
a signed Microsoft Entra bearer token for the finance-review role and exact
account/vendor scope claims. APIM and the Function App independently validate
the token issuer, audience, signature, expiry, role, and scope claims; forwarded
client-principal headers are never trusted. Its projection is allowlisted and
masks account, vendor, line, identity, and source references; `affects_payment`
is always `false`. The Terraform module and each dev/stage/prod root set
`SA_HIST_ENABLED=false`; enabling it is an explicit, environment-scoped
change. `SA_HIST_SCAN_SCHEDULE`, `SA_HIST_SCAN_BATCH_SIZE`,
`SA_HIST_STAGE_BATCH_SIZE`, and `SA_HIST_STATEMENT_TIMEOUT_SECONDS` control
timer cadence and bounded work; `SA_HIST_INVOCATION_BUDGET_SECONDS` reserves
time for transaction cleanup, and `SA_HIST_LOCK_TIMEOUT_SECONDS` bounds only
Snowflake lock waits. Public
pseudonyms use the rotatable `SA_HIST_PSEUDONYM_KEY` Key Vault secret and fail
closed if the feature is enabled without that secret. Existing `/anomalies`
behavior remains unchanged.

During a planned HMAC rotation, operators may set
`SA_HIST_PSEUDONYM_KEY_PREVIOUS` (or the comma-separated
`SA_HIST_PSEUDONYM_KEYS`) for the bounded compatibility window. Historical
queries accept aliases generated by the current and explicitly configured
previous keys, while new direct and Event Hub output is always generated with
the current key. The previous key must remain a resolved secret until all
persisted public aliases have been backfilled or the owner-approved retention
window expires; the application does not broaden scope authorization or
silently fall back to an unresolved Key Vault reference.

---

## 6. Snowflake schema

Defined in [db/schema/](../../db/schema/) as ordered DDL files:

| File | Purpose |
|---|---|
| `001_database_and_schema.sql` | `TELECOM_AUDIT_DB_DEV`, `SERVICE_AGREEMENTS`, default warehouse |
| `002_stages.sql` | Internal stages for contract PDFs and SO files |
| `003_tables.sql` | `CONTRACTS`, `SA_DOCUMENT`, `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION`, `SA_INVOICE_CHARGE`, `SA_SERVICE_INSTANCE`, `INVOICES_REF`, `ANOMALIES` |
| `004_snowpipe.sql` | Snowpipe definitions for contract + SO ingest |
| `005_roles_and_grants.sql` | Least-privilege roles: `SA_INGEST_ROLE`, `SA_READ_ROLE`, `SA_PROC_ROLE`, `SA_EXTRACT_ROLE` |
| `041_historical_line_items.sql` | Additive source-preserving historical run, pair, lineage, finding, quarantine, and outbox ledger |

**Key columns and relationships:**

```mermaid
erDiagram
    CONTRACTS ||--o{ SA_SERVICE_ORDER : "contract_id (T&Cs only)"
    SA_SERVICE_ORDER ||--o{ SA_ORDER_SERVICE : "so_id (pricing per line)"
    SA_SERVICE_ORDER ||--o{ ANOMALIES : "so_id"
    CONTRACTS ||--o{ ANOMALIES : "contract_id"
    INVOICES_REF ||--o{ SA_INVOICE_CHARGE : "invoice_id"
    SA_INVOICE_CHARGE ||--o{ ANOMALIES : "charge_id"
    SA_ORDER_SERVICE ||--o{ SA_INVOICE_CHARGE : "service_id (matched)"

    CONTRACTS {
        string contract_id PK
        string vendor_id
        string msa_reference
        date effective_date
        date expiry_date
        string blob_path
        variant raw_text
        string status
    }
    SA_SERVICE_ORDER {
        string so_id PK
        string contract_id FK
        string provider
        string customer
        string order_type
        date effective_date
        int term_months
        number ethernet_mrc
        number ethernet_nrc
        number internet_mrc
        number internet_nrc
        number total_mrc
        number total_nrc
        boolean validation_passed
        variant raw_extraction
    }
    SA_ORDER_SERVICE {
        string service_id PK
        string so_id FK
        string service_family
        string product_type
        number bandwidth_mbps
        number mrc
        number nrc
        string service_level
        string handoff_a
        string handoff_z
        variant confidence_scores
    }
    INVOICES_REF {
        string invoice_id PK
        string vendor_id
        date period_start
        date period_end
        variant line_items
        number total_amount
        string blob_path
        string source_event_id
        string anomaly_status
        timestamp updated_at
    }
    SA_INVOICE_CHARGE {
        string charge_id PK
        string invoice_id FK
        string so_id FK
        string service_id FK
        string circuit_id
        string charge_type
        number invoiced_amount
        number contracted_amount
        number delta_pct
        string match_status
    }
    ANOMALIES {
        string anomaly_id PK
        string invoice_id FK
        string so_id FK
        string contract_id FK
        string charge_id FK
        string anomaly_type
        string severity
        number invoice_amount
        number expected_amount
        number delta_pct
        string detection_method
        variant cortex_reasoning
        string status
        bigint event_hub_sequence_number
    }
```

`raw_text`, `line_items`, `confidence_scores`, `raw_extraction`, and `cortex_reasoning` are `VARIANT` columns — fully queryable via Snowflake JSON path syntax without a schema migration when shape evolves.

---

## 7. Tech stack & deployment

| Layer | Technology | Repo location |
|---|---|---|
| Upload + bridge surface | Python 3.12 Azure Function App | `apps/function-app/src/functions/` |
| Shared utilities | Python | `apps/function-app/src/shared/` |
| Schema / migrations | Snowflake DDL (SQL) + schemachange | `db/schema/`, `db/migrations/` |
| Comparison & detection | Snowpark Python procedures | `db/snowpark/procedures/` |
| Semantic layer (UI consumption) | Cortex Analyst YAML | `db/cortex/` |
| Inventory snapshots | Azure Cosmos DB (`inventory` container) | Written by `bridge_inventory.py` |
| Service-order lookup | Azure Cosmos DB (`service-orders` container) | Written by `bridge_service_orders_cosmos.py` |
| Cloud infra | Terraform (`azurerm`) | `infra/terraform/environments/{dev,stage,prod}/` |
| CI | GitHub Actions | `.github/workflows/` |
| Tests | Pytest | `apps/function-app/tests/`, `db/snowpark/tests/` |

**Branch protection.** Protect `main` with PR approval, deletion protection, non-fast-forward blocking, automated code scanning (`CodeQL`), and secret scanning.

**TDD.** Per [.github/copilot-instructions.md](../../.github/copilot-instructions.md), every Snowpark procedure and Function App handler ships with failing-first tests. Test directories: `apps/function-app/tests/` (Function App units) and `db/snowpark/tests/` (procedure units, with `conftest.py` injecting `procedures/` onto `sys.path` to avoid colliding with the installed `snowflake` namespace package).

---

## 8. Security & compliance

| Concern | Control |
|---|---|
| Snowflake credentials | Stored in Azure Key Vault; loaded into Function App via Managed Identity at startup; never in repo |
| Event Hub `send` permissions | Function App MI gets a `send`-only authorization rule scoped to `sa-anomalies` (not the namespace-level connection string) |
| Blob writes | MI with least-privilege `Storage Blob Data Contributor` on the `sa-contracts` container only |
| Contract PDFs | Considered **commercial-sensitive**; private endpoints, no public access, no SAS in logs |
| Dispute audit trail | Every `ANOMALIES` row records `detection_method` and (for LLM) the full `cortex_reasoning` VARIANT for legal review |
| Cortex LLM input | Only contract excerpts + invoice line excerpts — no PII (customer-side identifiers excluded by the Snowpark query layer) |
| Code scanning | CodeQL static analysis on pull requests and `main` |
| Secret scanning | Repository secret scanning enabled |

---

## 9. Module Implementation Map

| Feature | Implementation location |
|---|---|
| Upload contract PDF → Blob + Snowflake | `sa_sub_ingest_contract/`, `db/schema/002_stages.sql` |
| Convert PDF → text persisted on contract record | Document Intelligence / pdfplumber + `SOF_ANALYSIS` |
| Associate contracts ↔ invoices / circuits | `sa_sub_ingest_service_order/`, `db/schema/003_tables.sql` |
| Detect anomalies vs invoice line items | `db/snowpark/procedures/sp_compare_invoice_to_contract.py`, `sp_detect_anomalies.py` |

---

## 10. Open questions

| # | Question | Owner | Status |
|---|---|---|---|
| 1 | Snowflake account provisioning timeline | Platform Ops | ✅ Resolved — provisioned (dev/stage/prod) |
| 2 | Cortex Document AI vs lazy `raw_text VARIANT` for v1 contract parsing | TBD | ✅ Resolved — lazy v1 (SOF LLM pipeline live; PDF clause extraction deferred) |
| 3 | Severity threshold defaults (delta_pct cutoffs for low/medium/high) | Finance + Vendor Mgmt | Not started |
| 4 | Dispute workflow consumer — service repo and authentication shape | TBD | Out of scope for v1; Event Hub contract documented here |
| 5 | Vendor scope for v1 (all Telecom Audit Portal vendors vs pilot subset) | Vendor Mgmt | Apex Fiber pilot active in dev |
| 6 | Cortex prompt versioning + replay strategy for legal review | TBD | Will follow [docs/architecture/ARCHITECTURE.md](ARCHITECTURE.md) idempotency + audit patterns |

---

## Appendix A — Folder reference

```
telecom-service-agreement-auditor/
├── .github/
│   ├── copilot-instructions.md
│   └── workflows/              CI + Terraform deploy workflows
├── README.md
│
├── apps/
│   └── function-app/
│       ├── function_app.py     Registers all blueprints
│       ├── host.json
│       ├── requirements.txt
│       ├── pytest.ini
│       ├── .flake8
│       ├── src/
│       │   ├── functions/      One module per Azure Function
│       │   │   ├── bridge_inventory.py        EH → Snowflake + Cosmos circuits
│       │   │   ├── bridge_inventory_cosmos.py EH → Cosmos snapshot (opt-in)
│       │   │   ├── bridge_invoice.py          EH → INVOICES_REF
│       │   │   ├── bridge_service_orders_cosmos.py EH → Cosmos service-orders
│       │   │   ├── bridge_sof.py              EH → SA_SERVICE_ORDER
│       │   │   ├── detect_invoice_anomalies.py HTTP
│       │   │   ├── contract_store_scan.py      Timer → Contract Store PDFs
│       │   │   ├── func_main.py               HTTP router
│       │   │   ├── ingest_contract.py          Blob trigger
│       │   │   ├── ingest_inventory.py         Blob trigger → EH
│       │   │   ├── ingest_service_order.py     HTTP
│       │   │   ├── inventory.py                CSV parsing helpers
│       │   │   ├── publish_anomaly.py          HTTP
│       │   │   ├── sof_analysis.py             EH → Azure OpenAI
│       │   │   ├── sof_consumer.py             EH SOF router
│       │   │   ├── sof_consumer_result.py      EH → SOFExtracted
│       │   │   ├── sof_pdf_json_trigger.py     Blob trigger
│       │   │   └── upload_orderform.py         HTTP SAS mint
│       │   └── shared/         Connection helpers, DLQ, auth, logging
│       └── tests/              Pytest (303 tests)
│
├── db/
│   ├── schema/                 Ordered DDL files
│   ├── migrations/             Schemachange migration files
│   ├── snowpark/
│   │   ├── procedures/         sp_compare_invoice_to_contract.py
│   │   │                       sp_detect_anomalies.py
│   │   │                       sp_extract_service_order.py
│   │   └── tests/              Snowpark procedure tests
│   ├── cortex/                 Cortex Analyst semantic model
│   └── tests/                  Schema / view tests
│
├── infra/
│   └── terraform/
│       ├── environments/
│       │   ├── dev/            main.tf, variables.tf, outputs.tf
│       │   ├── stage/
│       │   └── prod/
│       └── modules/
│           └── sa-function-app/  Function App, plan, MI, app settings
│
└── docs/
    ├── architecture/           ARCHITECTURE.md, ROADMAP.md, anomaly-*.md, … (see folder for full list)
    ├── plans/                  Per-phase agent plans
    └── standards/              Snowflake standards
```
