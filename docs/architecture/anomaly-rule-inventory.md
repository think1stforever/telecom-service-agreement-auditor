# Anomaly Detection Rule & Governance Inventory

> **Engine Architecture:** Unified Snowflake Snowpark engine (`sp_compare_invoice_to_contract.py` + `sp_detect_anomalies.py` + `four_way_rules.py`)  
> **Configuration Authority:** `SERVICE_AGREEMENTS.SA_RULE_CONFIG` ([V1.0.61](../../db/migrations/V1.0.61__adr_governance_confidence_and_four_way_rules.sql))  
> **Related Docs:** [Anomaly Detection Architecture](./anomaly-detection-architecture.md) · [Task vs. Procedure](./anomaly_detection_task_vs_procedure.md) · [ADRs](../adr/README.md)

---

## 1. Executive Summary

The platform consolidates all commercial, provisioning, federal reimbursement, and telemetry anomaly detection into **one unified Snowpark Python engine** inside Snowflake (`SERVICE_AGREEMENTS`), replacing earlier exploratory SQL scripts ([ADR-002](../adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md)).

Detection reconciles **four circuit views** — **Expected** (`SA_SERVICE_ORDER` / `SA_ORDER_SERVICE`), **Deployed** (`VENDOR_INVENTORY.SERVICE_INVENTORY` / `SA_SERVICE_INSTANCE`), **Charged** (`SA_INVOICE_CHARGE` / `INVOICE_EXTRACT_SCHEMA`), and **Observed** (`SA_TELEMETRY_OBSERVATION` fed by [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe)) — together with **USAC Rural Health Care (RHC)** reimbursement records (`USAC_RHC_SCHEMA`).

### Complete Rule & Governance Matrix

| `anomaly_type` / Gate | Engine Module | `detection_method` | Severity | Threshold / Configuration (`SA_RULE_CONFIG`) |
|---|---|---|---|---|
| `PRICE_VARIANCE` | `sp_detect_anomalies.py` + `four_way_rules.py` | `rule` | Asymmetric: `low`–`critical` (overbilling); `low` (underbilling) | `price_variance_{low,medium,high,critical}_pct` (`5% / 15% / 30% / 50%`), `underbilling_severity='low'` |
| `PRICE_VARIANCE` | `sp_detect_anomalies.py` | `llm` | Cortex-assigned (`low`–`critical`), pinned prompt v2.0.0 | Top-10 variances by `|delta_pct|`; writes `prompt_version`, `prompt_hash`, `model_id` |
| `PRICE_VARIANCE_SOF` | `sp_detect_anomalies.py` | `rule` | Asymmetric: `low`–`critical` | Compares invoiced charge vs. ship-to SOF MRC set |
| `PHANTOM_BILLING` | `sp_detect_anomalies.py` | `rule` | `high` | Unmatched billable line item (`match_status = 'unmatched'`) |
| `DISCONNECTED_BILLING` | `sp_detect_anomalies.py` | `rule` | `high` | Matched line where latest inventory `STATUS != 'Active'` |
| `MISSING_BILLING` | `sp_detect_anomalies.py` | `rule` | `medium` | Active inventory circuit absent from invoice |
| `BANDWIDTH_MISMATCH` | `sp_detect_anomalies.py` | `rule` | `medium` | `invoiced_bandwidth_mbps != contracted_bandwidth_mbps` |
| `duplicate_circuit_on_invoice` | `sp_detect_anomalies.py` | `rule` | `critical` | Overlapping or ambiguous periods on same normalized circuit |
| `INCORRECT_MAPPING` | `sp_detect_anomalies.py` | `rule` | `medium` | Inferred invoice service category != inventory `SERVICE_CATEGORY` |
| `UNKNOWN_CREDIT` | `sp_detect_anomalies.py` | `rule` | `low` | Negative line lacking known credit/adjustment keywords |
| `UNCONTRACTED_SERVICE` | `sp_detect_anomalies.py` | `rule` | `medium` | Active inventory circuit with no matching SOF |
| `MISSING_CONTRACTED_CHARGE` | `sp_detect_anomalies.py` | `rule` | `medium` | Active SOF service (`MRC > 0`) missing from invoice |
| `INVENTORY_DRIFT` | `four_way_rules.py` (`detect_inventory_drift`) | `rule` | `medium` | Expected SOF vs. Deployed inventory bandwidth, product, site, or status divergence |
| `DISCONNECTED_STILL_BILLED` | `four_way_rules.py` (`detect_disconnected_still_billed`) | `rule` | `critical` | Billing continues past lifecycle/inventory/HCP disconnect date |
| `IDLE_CIRCUIT` | `four_way_rules.py` (`detect_idle_circuits`) | `rule` | `medium` | `avg_utilization_pct <= 1.0%` over `idle_circuit_days = 30` |
| `SLA_MISMATCH` | `four_way_rules.py` (`detect_sla_mismatch`) | `rule` | `high` | Contracted SLA/availability vs. observed telemetry (`mean_qoe_score < 6.0` floor) |
| `REIMBURSEMENT_GAP` | `four_way_rules.py` (`detect_usac_reimbursement_anomalies`) | `rule` | `high` | RHC-eligible billed charge with no matching `USAC_CREDIT` |
| `DOUBLE_REIMBURSEMENT` | `four_way_rules.py` (`detect_usac_reimbursement_anomalies`) | `rule` | `critical` | Multiple `USAC_CREDIT` rows for same circuit and period |
| `CREDIT_VS_INVOICE_MISMATCH` | `four_way_rules.py` (`detect_usac_reimbursement_anomalies`) | `rule` | `high` | `credit_amount` diverges from invoice credit / billed charge beyond tolerance |
| `ORPHAN_CREDIT` | `four_way_rules.py` (`detect_usac_reimbursement_anomalies`) | `rule` | `medium` | `USAC_CREDIT` with no matching `SA_INVOICE_CHARGE` or inventory circuit |
| **Match Confidence Gate** | `four_way_rules.py` (`compute_match_confidence`) | governance | score `0.0–1.0` | Weighted `+0.40` circuit, `+0.20` provider, `+0.15` bandwidth, `+0.15` location, `+0.10` amount; auto-approve `>= 0.85` |
| **Extraction Review Gate** | `four_way_rules.py` (`evaluate_extraction_gate`) | governance | `needs_review` + `DATA_QUALITY_EXCEPTION` | Triggers when `extraction_confidence < 0.75` (`extraction_review_threshold`) |

---

## 2. End-to-End Execution Pipeline

```mermaid
flowchart TB
    START(["New Invoice Arrives<br/>INVOICES_REF or INVOICE_EXTRACT_SCHEMA"]) --> TRIG["Snowflake Streams + Task<br/>INVOICES_REF_ANOMALY_TASK -> SP_PROCESS_STREAM_ANOMALIES()<br/>(or HTTP POST /api/sa_sub_trigger_analysis)"]

    TRIG --> CMP["SP_COMPARE_INVOICE_TO_CONTRACT(invoice_id)<br/>prorate periods, net reversal credits,<br/>score match_confidence, persist SA_INVOICE_CHARGE"]

    CMP --> DET["SP_DETECT_ANOMALIES(invoice_id) + four_way_rules.py"]

    subgraph CORE["Core Invoice & SOF Rules (sp_detect_anomalies.py)"]
        direction TB
        R1["1 PRICE_VARIANCE (asymmetric)"]
        R12["12 PRICE_VARIANCE_SOF"]
        R2["2 PHANTOM_BILLING"]
        R3["3 DISCONNECTED_BILLING"]
        R4["4 MISSING_BILLING"]
        R5["5 BANDWIDTH_MISMATCH"]
        R6["6 duplicate_circuit_on_invoice"]
        R7["7 INCORRECT_MAPPING"]
        R8["8 UNKNOWN_CREDIT"]
        R9["9 UNCONTRACTED_SERVICE"]
        R10["10 MISSING_CONTRACTED_CHARGE"]
    end

    subgraph FOURWAY["4-Way, Telemetry & USAC Rules (four_way_rules.py)"]
        direction TB
        FW1["INVENTORY_DRIFT"]
        FW2["DISCONNECTED_STILL_BILLED"]
        FW3["IDLE_CIRCUIT (QoE / utilization)"]
        FW4["SLA_MISMATCH (mean_qoe_score < 6.0)"]
        FW5["USAC: REIMBURSEMENT_GAP / DOUBLE_REIMBURSEMENT /<br/>CREDIT_VS_INVOICE_MISMATCH / ORPHAN_CREDIT"]
    end

    DET --> CORE
    DET --> FOURWAY
    CORE --> LLM["11 Cortex LLM Review (top-10 PRICE_VARIANCE)<br/>mistral-large2 · _PROMPT_VERSION=v2.0.0 · _PROMPT_HASH"]

    LLM --> WRITE["MERGE INTO ANOMALIES<br/>(preserve duplicate-circuit natural keys & prompt lineage)"]
    FOURWAY --> WRITE

    WRITE --> STATUS{"Invoice Status<br/>(threshold $25,000)"}
    STATUS -->|"0 anomalies"| PASS["PASS"]
    STATUS -->|"any critical<br/>OR total > $25,000"| FAIL["FAIL"]
    STATUS -->|"otherwise"| WARN["WARNING"]

    PASS --> UPD["UPDATE LLM_INVOICE_EXTRACT.anomaly_status"]
    FAIL --> UPD
    WARN --> UPD

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class R1,R12,R2,R3,R4,R5,R6,R7,R8,R9,R10,FW1,FW2,FW3,FW4,FW5,LLM,CMP,DET have
    class PASS,FAIL,WARN,STATUS anom
```

### 2.1 Independent Per-Line Evaluation
Rules are evaluated independently rather than short-circuiting as a tree, allowing a single charge line to emit multiple orthogonal anomalies (e.g., `PRICE_VARIANCE` + `BANDWIDTH_MISMATCH` + `DISCONNECTED_BILLING`). Only two deliberate guards prevent duplicate semantic noise:
- `_check_disconnected_billing` skips `unmatched` lines already flagged as `PHANTOM_BILLING`.
- `_check_price_variance` skips lines without a `contracted_amount` (`unmatched` lines).

---

## 3. Shared Data Sources & Snapshot Scoping

| Table / View | Schema | Role in Detection |
|---|---|---|
| `SA_INVOICE_CHARGE` | `SERVICE_AGREEMENTS` | Invoice charge lines enriched with `match_status`, `match_confidence`, `contracted_amount`, `delta_pct`, bandwidths, `ship_to_location`, and `raw_record` |
| `SA_SERVICE_ORDER` + `SA_ORDER_SERVICE` + `SA_LOCATION` | `SERVICE_AGREEMENTS` | Contracted pricing authority (`MRC`, `NRC`, `PRODUCT_TYPE`, `BANDWIDTH_MBPS`, `RAW_ADDRESS`, `normalized_address_key`, `extraction_confidence`) |
| `SA_SERVICE_INSTANCE` | `SERVICE_AGREEMENTS` | Circuit digital twin (`circuit_id`, `status`, `activated_date`, `deactivated_date`, `match_confidence`) |
| `SA_TELEMETRY_OBSERVATION` | `SERVICE_AGREEMENTS` | Observed clinical network utilization and QoE (`avg_utilization_pct`, `active_days_30d`, `mean_qoe_score`, `availability_pct`) synced from `healthcare-network-qoe` |
| `SA_RULE_CONFIG` | `SERVICE_AGREEMENTS` | Runtime threshold and gate configuration (`V1.0.61`) |
| `DATA_QUALITY_EXCEPTION` | `SERVICE_AGREEMENTS` | Governance quarantine log for low-confidence extractions and completeness violations |
| `SERVICE_INVENTORY` | `VENDOR_INVENTORY` | Carrier-deployed circuit snapshots scoped by `DATE_TRUNC('MONTH', invoice_date)` |
| `USAC_FRN`, `USAC_HCP`, `USAC_CREDIT` | `USAC_RHC_SCHEMA` | Federal RHC funding requests, HCP site rural/disconnect status, and credit disbursements |
| `LLM_INVOICE_EXTRACT`, `LLM_INVOICE_LINE` | `INVOICE_EXTRACT_SCHEMA` | Invoice header metadata, line items, and `anomaly_status` target |
| `SNOWFLAKE.CORTEX.COMPLETE` | Cortex | `mistral-large2` model for narrative variance analysis |

Inventory reads anchor strictly on `DATE_TRUNC('MONTH', invoice_date)`; if `invoice_date` is absent, snapshot-scoped rules are skipped rather than falling back to proxy dates.

---

## 4. Core Rules (`sp_detect_anomalies.py`)

Implemented in [`db/snowpark/procedures/sp_detect_anomalies.py`](../../db/snowpark/procedures/sp_detect_anomalies.py):

1. **`PRICE_VARIANCE` (`_check_price_variance`):** Exact comparison of `invoiced_amount` vs. inventory-matched `contracted_amount`. Uses configurable thresholds (`5% / 15% / 30% / 50%`) and asymmetric severity via `classify_price_variance_severity` ([ADR-003](../adr/ADR-003-configurable-severity-and-asymmetric-price-variance.md)), persisting `billing_direction` (`'overbilling'` vs. `'underbilling'`).
2. **`PRICE_VARIANCE_SOF` (`_check_price_variance_sof`):** Executed immediately after Rule 1. Compares billable lines carrying `ship_to_location` and either a recognized product family (`_infer_product_family`) or non-null bandwidth against the location-scoped SOF `MRC` candidate set (disambiguated via invoice-month vendor MRC when multiple candidates exist). Deduplicated per circuit with `PRICE_VARIANCE` in financial exposure summaries.
3. **`PHANTOM_BILLING` (`_check_phantom_billing`):** Flags billable charges with `match_status = 'unmatched'` (severity `high`).
4. **`DISCONNECTED_BILLING` (`_check_disconnected_billing`):** Flags matched charges where the latest monthly inventory `STATUS != 'Active'` (severity `high`).
5. **`MISSING_BILLING` (`_check_missing_billing`):** Set difference of active vendor inventory circuits minus billed normalized `circuit_id`s (severity `medium`).
6. **`BANDWIDTH_MISMATCH` (`_check_bandwidth_mismatch`):** Flags discrepancies between `invoiced_bandwidth_mbps` and `contracted_bandwidth_mbps` (severity `medium`).
7. **`duplicate_circuit_on_invoice` (`_check_duplicate_circuit_on_invoice`):** Flags repeated normalized `circuit_id`s on the same invoice when service periods overlap or are ambiguous (severity `critical`, deterministic UUIDv5 natural key preserving operator status).
8. **`INCORRECT_MAPPING` (`_check_incorrect_mapping`):** Compares description-inferred service category (`Internet`, `Ethernet`, `Dark Fiber`, `Voice`) against inventory `SERVICE_CATEGORY` (severity `medium`).
9. **`UNKNOWN_CREDIT` (`_check_unknown_credit`):** Flags negative credit lines lacking recognized credit keywords (`usac`, `e-rate`, `rhc`, `discount`, `promo`, `adjustment`, `rebate`, `refund`, `credit`) (severity `low`).
10. **`UNCONTRACTED_SERVICE` (`_check_uncontracted_service`):** Flags active inventory circuits whose `(address, MRC)` signature (with multi-stage address fallback) matches no active SOF (severity `medium`).
11. **`MISSING_CONTRACTED_CHARGE` (`_check_missing_contracted_charge`):** Flags active SOF services with `MRC > 0` absent from invoice billing after address-to-inventory resolution (severity `medium`).
12. **`PRICE_VARIANCE` LLM Review (`_llm_review_price_variances`):** Evaluates top-10 `PRICE_VARIANCE` lines via `SNOWFLAKE.CORTEX.COMPLETE` (`mistral-large2`) returning `{legitimate, reasoning, severity, prompt_version, prompt_hash, model_id}` inside `cortex_reasoning` (`_PROMPT_VERSION = "v2.0.0"`, `_PROMPT_HASH`).

---

## 5. Four-Way, Telemetry, USAC & Governance Rules (`four_way_rules.py`)

Implemented in [`db/snowpark/procedures/four_way_rules.py`](../../db/snowpark/procedures/four_way_rules.py) and tested in [`db/snowpark/tests/test_four_way_rules.py`](../../db/snowpark/tests/test_four_way_rules.py):

### Governance & Scoring Helpers
- **`classify_price_variance_severity`:** Applies `SA_RULE_CONFIG` tiers (`5%` low, `15%` medium, `30%` high, `50%` critical) to positive overbilling deltas while capping underbilling at `underbilling_severity = 'low'` and annotating `billing_direction`.
- **`compute_match_confidence`:** Computes a bounded `[0.0, 1.0]` weighted confidence score (`+0.40` normalized `circuit_id`, `+0.20` `provider`, `+0.15` `bandwidth`, `+0.15` normalized `location`, `+0.10` `amount` tolerance), gating automated anomaly closure at `>= 0.85` (`match_auto_approve_threshold`).
- **`evaluate_extraction_gate`:** Inspects `extraction_confidence` against `extraction_review_threshold` (`0.75`); scores below threshold set `extraction_status = 'needs_review'` and emit a structured record to `DATA_QUALITY_EXCEPTION`.

### Four-Way, Telemetry & USAC Detection Functions
- **`detect_inventory_drift` (`INVENTORY_DRIFT`, severity `medium`):** Compares contracted `SA_ORDER_SERVICE` speed, product family, and location attributes against deployed `VENDOR_INVENTORY.SERVICE_INVENTORY` snapshots.
- **`detect_disconnected_still_billed` (`DISCONNECTED_STILL_BILLED`, severity `critical`):** Flags charges billed after circuit disconnect (`SA_SERVICE_INSTANCE.deactivated_date`, non-active inventory status, or disconnected HCP site).
- **`detect_idle_circuits` (`IDLE_CIRCUIT`, severity `medium`):** Reconciles active billed circuits against `SA_TELEMETRY_OBSERVATION` (`QOE_LIVE_FEAT_SDWAN_LINK_5M`), flagging circuits averaging `<= 1.0%` utilization (`idle_circuit_max_utilization_pct`) over `>= 30` days (`idle_circuit_days`).
- **`detect_sla_mismatch` (`SLA_MISMATCH`, severity `high`):** Compares contracted service-level availability/performance commitments against observed `SA_TELEMETRY_OBSERVATION` availability and `mean_qoe_score < 6.0` (`sla_min_qoe_score`).
- **`detect_usac_reimbursement_anomalies`:** Reconciles `SA_INVOICE_CHARGE` against `USAC_RHC_SCHEMA` on normalized `CIRCUIT_ID`:
  - `REIMBURSEMENT_GAP` (`high`) — billed eligible circuit missing a `USAC_CREDIT` (or shortfall below expected subsidy).
  - `DOUBLE_REIMBURSEMENT` (`critical`) — duplicate `USAC_CREDIT` disbursements for one circuit/period.
  - `CREDIT_VS_INVOICE_MISMATCH` (`high`) — posted credit diverges from invoice credit / billed charge.
  - `ORPHAN_CREDIT` (`medium`) — `USAC_CREDIT` with no matching billed invoice charge or inventory circuit.

---

## 6. Invoice Status & `ANOMALIES` Schema Contract

After all rules complete, `sp_detect_anomalies` computes invoice-level `anomaly_status` and updates `LLM_INVOICE_EXTRACT`:

| Condition | Status |
|---|---|
| `0` anomalies | `PASS` |
| Any `critical` anomaly **OR** invoice total `> $25,000` (`invoice_approval_threshold_usd`) | `FAIL` |
| Non-critical anomalies and total `<= $25,000` | `WARNING` |

### `ANOMALIES` Table Columns (`003_tables.sql` + `V1.0.61`)
`anomaly_id` (PK), `invoice_id`, `so_id`, `contract_id`, `charge_id`, `circuit_id` (normalized uppercase alphanumeric), `service_instance_id`, `anomaly_type`, `severity`, `description`, `invoice_amount`, `expected_amount`, `delta_pct`, `detection_method` (`'rule'` | `'llm'`), `cortex_reasoning` (`VARIANT`), `prompt_version`, `prompt_hash`, `model_id`, `billing_direction`, `status` (default `'open'`), `event_hub_sequence_number`, `detected_at`, `updated_at`.

---

## 7. Technical Reference Index

| Component | Repository Path | Purpose |
|---|---|---|
| Core detection engine | `db/snowpark/procedures/sp_detect_anomalies.py` | Rules 1–12, Cortex LLM review with prompt hashing, status & persistence |
| Four-way, telemetry & USAC rules | `db/snowpark/procedures/four_way_rules.py` | Asymmetric severity, match/extraction confidence gates, 4-way, QoE & USAC rules |
| Invoice ↔ inventory matcher | `db/snowpark/procedures/sp_compare_invoice_to_contract.py` | Enriches `SA_INVOICE_CHARGE` & match fields |
| Stream drainer | `db/snowpark/procedures/sp_process_stream_anomalies.py` | Batches new stream invoice IDs into detection |
| Canonical circuit views | `db/migrations/R__canonical_circuit_views.sql` | `V_CIRCUIT_*`, `V_INVOICE_LINE`, `NORMALIZE_CIRCUIT_ID`, `NORMALIZE_STREET_ADDR` |
| Governance & 4-way DDL | `db/migrations/V1.0.61__adr_governance_confidence_and_four_way_rules.sql` | `SA_RULE_CONFIG`, `DATA_QUALITY_EXCEPTION`, `SA_TELEMETRY_OBSERVATION`, additive columns |
| Core table reference DDL | `db/schema/003_tables.sql` | Full `SERVICE_AGREEMENTS` DDL |
| Semantic layer | `db/cortex/semantic_model.yaml` | Cortex Analyst model across core, rule config, exception & telemetry tables |
