# ADR-002: Snowflake Streams + Tasks & Single-Engine Anomaly Consolidation

- **Status:** Accepted
- **Date:** 2026-07-15
- **Extends:** [Anomaly Detection Trigger: Snowflake Task vs. Application-Invoked Procedure](../architecture/anomaly_detection_task_vs_procedure.md)

---

## Context

Two architectural questions governed pipeline execution and detection ownership:
1. **Trigger & Capture Mechanics:** Whether anomaly detection and temporal history capture should rely solely on Function App orchestration or standardize on Snowflake-native Streams + Tasks across `DEV`, `STAGE`, and `PROD`.
2. **Engine Overlap:** Earlier exploratory work introduced a standalone SQL detector script alongside the Snowpark detection engine (`sp_detect_anomalies.py` + `sp_compare_invoice_to_contract.py`), creating overlapping anomaly semantics (`PRICE_MISMATCH` vs. `PRICE_VARIANCE`, `ORPHAN_INVOICE_LINE` vs. `PHANTOM_BILLING`, `UNORDERED_BILLED_SERVICE` vs. `UNCONTRACTED_SERVICE`) under a separate `SQL_RULE_LLM_v1` tag.

---

## Decision

We standardize on **Snowflake-native Streams + Tasks for automated event-driven detection, synchronous `_HISTORY` snapshotting for temporal auditability, HTTP replay for manual recovery, and a single unified Snowpark detection engine**:

1. **Standardized Snowflake Streams + Tasks Across All Environments (`DEV`, `STAGE`, `PROD`):**
   - Append-only streams (`INVOICES_REF_STREAM`, `INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT_STREAM`, `INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE_STREAM`) capture new invoice arrivals from both legacy JSON bridges and LLM PDF extract pipelines (`V1.0.2`, `V1.0.9`).
   - `INVOICES_REF_ANOMALY_TASK` (1-minute schedule on `TELECOM_AUDIT_WH_S`, gated by `SYSTEM$STREAM_HAS_DATA(...)`, resumed in `V1.0.3` and `V1.0.12`) executes `SP_PROCESS_STREAM_ANOMALIES()`, consuming zero warehouse credits when no new invoices have arrived.
   - `SP_PROCESS_STREAM_ANOMALIES` uses an ephemeral `TRANSIENT` staging table (`ANOMALY_PENDING_WORK`, required inside owner-rights task sessions instead of `TEMPORARY` tables per `V1.0.4`) and calls `sp_compare_invoice_to_contract` followed by `sp_detect_anomalies` per invoice.
   - `POST /api/sa_sub_trigger_analysis` remains supported as an idempotent synchronous replay endpoint for backfills and late-arriving Service Order Forms.

2. **Synchronous `_HISTORY` Temporal Versioning (`006_history_tables.sql`, `V1.0.35`):**
   - Entity history snapshots across the six tracked tables (`CONTRACTS`, `INVOICES_REF`, `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_INVOICE_CHARGE`, `SA_SERVICE_INSTANCE`) execute synchronously inside procedure `MERGE` transactions so `is_current` and `version_no` remain strictly atomic with updates.

3. **Single-Engine Consolidation (Retirement of Exploratory SQL Detector):**
   - The exploratory SQL detector script (formerly emitting `SQL_RULE_LLM_v1` types) and standalone legacy agent reference file are **formally retired** from `db/`.
   - `sp_compare_invoice_to_contract.py`, `sp_detect_anomalies.py`, and `four_way_rules.py` constitute the sole authoritative detection engine across all environments.

---

## Alternatives Considered

### Alternative A: Application-Invoked Detection Only (No Streams / Tasks)
- **Rejected.** Coupling detection synchronously to `bridge_invoice` leaves bulk loads, direct LLM invoice writes into `INVOICE_EXTRACT_SCHEMA`, and manual backfills unprotected, and spins up a warehouse per individual invoice instead of batching arrivals.

### Alternative B: Maintaining Parallel SQL + Snowpark Engines
- **Rejected.** Maintaining two overlapping anomaly engines caused taxonomy drift in `ANOMALIES`, duplicated threshold maintenance, and created environment divergence between `DEV` and `STAGE`/`PROD`.

---

## Consequences

- **Positive:** One deterministic detection engine across `DEV`, `STAGE`, and `PROD`; zero warehouse spin-up on idle intervals; guaranteed capture regardless of which pipeline writes to `INVOICES_REF` or `INVOICE_EXTRACT_SCHEMA`.
- **Operational:** Task-owner roles (`TELECOM_AUDIT_{ENV}_ADMIN_ROLE`) must retain `EXECUTE TASK ON ACCOUNT`, while runtime ETL roles (`TELECOM_AUDIT_{ENV}_ETL_ROLE`) hold `OPERATE ON TASK` (`V1.0.12`).
- **Artifacts Retired / Updated:** Exploratory SQL detector script and legacy schema agent file removed from `db/`; canonical architecture and rule inventory consolidated around `sp_detect_anomalies.py` + `four_way_rules.py`.
