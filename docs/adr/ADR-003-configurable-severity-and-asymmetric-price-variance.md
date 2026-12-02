# ADR-003: Configurable Severity Thresholds & Asymmetric Price Variance

- **Status:** Accepted
- **Date:** 2026-07-15

---

## Context

Three commercial pricing questions remained open in earlier design reviews:
1. **Hardcoded Thresholds:** Variance severity cutoffs (`>10%`, `>20%`, `>50%`) and invoice approval limits (`$25,000`) were hardcoded inside `sp_detect_anomalies.py`, preventing Finance and Vendor Management teams from tuning sensitivity per environment or carrier without redeploying stored procedures.
2. **Symmetric vs. One-Sided Price Variance:** Flagging negative billing deltas (underbilling) at the same `critical` or `high` severity as carrier overcharges inflated `FAIL` invoice rates and created unnecessary dispute triage noise, yet suppressing underbilling altogether risked hiding true-up liabilities and unapplied contractual credits.
3. **Pricing Decomposition Schema:** Whether to retain flat `MRC`/`NRC` columns on `SA_ORDER_SERVICE` + `CHARGE_TYPE` on `SA_INVOICE_CHARGE` or introduce a normalized Entity-Attribute-Value (EAV) `PRICING_COMPONENT` table.

---

## Decision

We adopt **database-driven threshold configuration (`SA_RULE_CONFIG`), symmetric detection with asymmetric severity (`classify_price_variance_severity`), and flat `MRC`/`NRC` + extensible `CHARGE_TYPE` modeling**:

1. **Database-Driven Rule Configuration (`SA_RULE_CONFIG`):**
   Added in `V1.0.61__adr_governance_confidence_and_four_way_rules.sql` and `003_tables.sql` (and exposed in `db/cortex/semantic_model.yaml`) with production defaults:

   | Parameter (`SA_RULE_CONFIG`) | Default Value | Purpose |
   |---|---|---|
   | Price variance `low` threshold | `5.0%` | Minimum variance tier (`5%`–`<15%`) |
   | Price variance `medium` threshold | `15.0%` | Medium variance tier (`15%`–`<30%`) |
   | Price variance `high` threshold | `30.0%` | High variance tier (`30%`–`<50%`) |
   | Price variance `critical` threshold | `50.0%` | Critical variance tier (`>= 50%`) |
   | `underbilling_severity` | `'low'` | Fixed severity ceiling for underbilling deltas |
   | `extraction_review_threshold` | `0.95` | Minimum Document Intelligence / LLM extraction confidence before `needs_review` gate |
   | `match_auto_approve_threshold` | `0.95` | Minimum weighted match confidence for automated billing reconciliation |
   | `idle_circuit_days` | `30` | Observation window for idle-circuit evaluation |
   | `idle_circuit_max_utilization_pct` | `1.0%` | Utilization ceiling for `IDLE_CIRCUIT` anomaly |
   | `sla_min_qoe_score` | `6.0` | Minimum acceptable QoE score (`0–10`) before `SLA_MISMATCH` |
   | `invoice_approval_threshold_usd` | `$25,000.00` | Invoice total ceiling forcing `FAIL` when anomalies exist |

2. **Symmetric Detection, Asymmetric Severity (`classify_price_variance_severity`):**
   - Implemented in `db/snowpark/procedures/four_way_rules.py` and persisted with `ANOMALIES.billing_direction`:
     - **Overbilling (`invoiced > contracted`, `billing_direction = 'overbilling'`):** Escalates symmetrically with positive delta magnitude across `SA_RULE_CONFIG` cutoffs (`5%` low, `15%` medium, `30%` high, `50%` critical). Drives `potential_financial_impact` and triggers invoice `FAIL` at `critical`.
     - **Underbilling (`invoiced < contracted`, `billing_direction = 'underbilling'`):** Detected and recorded for financial completeness and true-up forecasting, but capped at `underbilling_severity = 'low'` and isolated into `potential_underbilling` in finance summaries.

3. **Flat `MRC`/`NRC` + Extensible `CHARGE_TYPE`:**
   - Retain `mrc` and `nrc` numeric columns on `SA_ORDER_SERVICE` alongside extensible `SA_INVOICE_CHARGE.charge_type` (`MRC`, `NRC`, `usage`, `adjustment`), avoiding EAV pricing-component join complexity for single-circuit rate checks.

---

## Alternatives Considered

### Alternative A: One-Sided Overbilling Detection Only
- **Rejected.** Ignoring underbilling conceals unbilled installs, missing true-ups, and misapplied promotional credits that distort healthcare IT telecom accruals.

### Alternative B: EAV `PRICING_COMPONENT` Table
- **Rejected.** Decomposing single-circuit MRC/NRC attributes into row-per-fee EAV records forces multi-row pivoting inside every comparison run while non-MRC lines (`tax`, `surcharge`, `usage`, `adjustment`) are already cleanly typed via `SA_INVOICE_CHARGE.charge_type`.

---

## Consequences

- **Positive:** Finance and Vendor Ops can tune variance bands, QoE floors, and confidence gates via SQL configuration updates without code deployments; overbilling escalations remain crisp while underbilling stays auditable without inflating `FAIL` queues.
- **Artifacts Updated:** `db/migrations/V1.0.61__adr_governance_confidence_and_four_way_rules.sql`, `db/schema/003_tables.sql`, `db/snowpark/procedures/four_way_rules.py`, `db/snowpark/tests/test_four_way_rules.py`, `db/cortex/semantic_model.yaml`.
