# ADR-005: Four-Way Reconciliation, USAC RHC Audit & Telemetry Integration

- **Status:** Accepted
- **Date:** 2026-07-15
- **Companion Repository:** [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe)

---

## Context

Healthcare WAN/MAN billing integrity cannot be validated from carrier invoices alone. A hospital or clinic circuit can appear clean against an invoice rate table while:
1. Carrier-provisioned inventory diverges from contracted Service Order Form (SOF) speed, service family, or address (**Expected vs. Deployed**).
2. Disconnected circuits or deactivated clinic sites continue accruing monthly recurring fees (**Deployed vs. Charged**).
3. Active, fully billed WAN circuits pass zero clinical traffic or fail contracted availability and Quality-of-Experience SLAs (**Expected / Charged vs. Observed**).
4. Federal USAC Rural Health Care (RHC) subsidies are missed, double-claimed, miscalculated, or posted to disconnected Health Care Providers (**Charged vs. USAC Reimbursement**).

Earlier platform releases had ingested `VENDOR_INVENTORY.SERVICE_INVENTORY` and `USAC_RHC_SCHEMA`, and carried placeholders for `INVENTORY_DRIFT`, `SLA_MISMATCH`, `IDLE_CIRCUIT`, `DISCONNECTED_STILL_BILLED`, and the USAC reimbursement rules, without executable Snowpark rules or an integrated telemetry landing table.

---

## Decision

We complete the **Healthcare Telecom 4-Way Reconciliation model (`EXPECTED` vs. `DEPLOYED` vs. `CHARGED` vs. `OBSERVED`)** and cross-schema USAC RHC audit via `SA_TELEMETRY_OBSERVATION` and `db/snowpark/procedures/four_way_rules.py`:

1. **Fourth Pillar — `SA_TELEMETRY_OBSERVATION` Wired to [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe):**
   - Added `SERVICE_AGREEMENTS.SA_TELEMETRY_OBSERVATION` in `V1.0.61__adr_governance_confidence_and_four_way_rules.sql` and `003_tables.sql` (and registered in `db/cortex/semantic_model.yaml`) capturing `observation_id`, `circuit_id`, `normalized_circuit_id`, `site_code`, `window_start`, `window_end`, `avg_utilization_pct`, `active_days_30d`, `mean_qoe_score`, `availability_pct`, `last_seen_at`, `source_system` (`'healthcare_network_qoe'`), `ingested_at`, and `updated_at`.
   - Defines an explicit, plug-and-play integration seam from the companion open-source observability platform [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe) (`HEALTH_OPS_DB.STG_OBSERVE`):
     - **`QOE_LIVE_FEAT_SDWAN_LINK_5M`** supplies per-link operational availability (`link_up`, `link_silent`, `link_state`), latency/jitter/packet-loss telemetry, and poll counts keyed by `site_code` / `edge_id` / `link_id`.
     - **`QOE_DASHBOARD_LIVE_SCORE`** supplies calibrated 0–10 composite `QOE_SCORE` (`QOE_BAND`: `GOOD` / `FAIR` / `POOR`) and component scores (`CONNECTIVITY_SCORE`, `NETWORK_QUALITY_SCORE`, `WIRELESS_SCORE`).
   - Telemetry records join to `SA_SERVICE_INSTANCE` and `V_CIRCUIT_MASTER` via `normalized_circuit_id` (`NORMALIZE_CIRCUIT_ID(circuit_id)`) so commercial disputes are immediately enriched with clinical network evidence.

2. **Four-Way & Telemetry Detection Rules (`db/snowpark/procedures/four_way_rules.py`):**

   | Function (`four_way_rules.py`) | Anomaly Type | Pillars Reconciled | Logic & Threshold (`SA_RULE_CONFIG`) |
   |---|---|---|---|
   | `detect_inventory_drift` | `INVENTORY_DRIFT` | Expected (SOF) vs. Deployed (Inventory) | Flags bandwidth, product family, status, or site divergence between `SA_ORDER_SERVICE` and `SERVICE_INVENTORY` |
   | `detect_disconnected_still_billed` | `DISCONNECTED_STILL_BILLED` | Deployed / Lifecycle vs. Charged | Flags invoice charges billed after circuit disconnect/deactivation (`SA_SERVICE_INSTANCE.deactivated_date`, inventory status, or disconnected HCP) |
   | `detect_idle_circuits` | `IDLE_CIRCUIT` | Charged vs. Observed (Telemetry) | Flags billed active circuits whose utilization remains `<= 1.0%` (`idle_circuit_max_utilization_pct`) across `>= 30` days (`idle_circuit_days`) in `SA_TELEMETRY_OBSERVATION` |
   | `detect_sla_mismatch` | `SLA_MISMATCH` | Expected (SOF/MSA) vs. Observed (Telemetry) | Flags circuits violating contracted availability SLA or falling below `sla_min_qoe_score = 6.0` |

3. **USAC RHC Reimbursement Rules (`detect_usac_reimbursement_anomalies` in `four_way_rules.py`):**
   - `REIMBURSEMENT_GAP` — Billed eligible circuit charge with no corresponding `USAC_CREDIT` entry.
   - `DOUBLE_REIMBURSEMENT` — Multiple `USAC_CREDIT` records covering the same circuit and billing period.
   - `CREDIT_VS_INVOICE_MISMATCH` — Credit amount diverges from expected discount percentage of invoiced amount.
   - `ORPHAN_CREDIT` — `USAC_CREDIT` row present with no matching `SA_INVOICE_CHARGE` line item.

---

## Alternatives Considered

### Alternative A: Defer Telemetry Integration to External BI Dashboards Only
- **Rejected.** Keeping QoE and link-utilization signals isolated in dashboards fails to surface idle WAN spend (`IDLE_CIRCUIT`) or EHR/telehealth SLA credits (`SLA_MISMATCH`) directly inside Finance's automated `ANOMALIES` dispute queue.

### Alternative B: Ingest Raw Observe OPAL Telemetry Directly into `TELECOM_AUDIT_DB`
- **Rejected.** Duplicating raw 5-minute OPAL acquisition and quantile calibration inside the billing auditor would violate separation of concerns. Consuming curated 5-minute link features and live QoE scores from [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe) keeps telemetry calibration decoupled while preserving a clean Snowflake-to-Snowflake contract.

---

## Consequences

- **Positive:** All four reconciliation pillars (**Expected**, **Deployed**, **Charged**, **Observed**) plus federal USAC RHC verification operate end-to-end under unified Snowpark governance and offline pytest coverage (`db/snowpark/tests/test_four_way_rules.py`, `db/tests/test_adr_governance_schema.py`).
- **Artifacts Updated:** `db/migrations/V1.0.61__adr_governance_confidence_and_four_way_rules.sql`, `db/schema/003_tables.sql`, `db/cortex/semantic_model.yaml`, `db/snowpark/procedures/four_way_rules.py`, `db/snowpark/tests/test_four_way_rules.py`, `db/tests/test_adr_governance_schema.py`.
