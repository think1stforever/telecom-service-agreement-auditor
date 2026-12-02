# Anomaly Detection Trigger: Snowflake Streams + Tasks with HTTP Replay

**Status:** Accepted across all environments (`DEV`, `STAGE`, `PROD`) — see [ADR-002](../adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md)

---

## Context

Whenever new invoice headers or extracted line items land in Snowflake (`SERVICE_AGREEMENTS.INVOICES_REF` or `INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT` / `LLM_INVOICE_LINE`), the platform runs `SP_COMPARE_INVOICE_TO_CONTRACT` and `SP_DETECT_ANOMALIES` to reconcile billed charges against carrier inventory, contracted SOFs, USAC credits, and telemetry observations.

Two complementary invocation paths exist for those Snowpark stored procedures:

- **Primary Automated Path — Snowflake Streams + Task (`INVOICES_REF_ANOMALY_TASK`):** Append-only streams wake a scheduled Snowflake Task (`1 MINUTE` cadence, gated by `SYSTEM$STREAM_HAS_DATA`) to batch new invoices through `SP_PROCESS_STREAM_ANOMALIES()`.
- **On-Demand Replay Path — HTTP Endpoint (`sa_sub_trigger_analysis`):** Synchronous RPC via `POST /api/sa_sub_trigger_analysis` for targeted re-evaluation when a late Service Order Form or corrected inventory snapshot lands.

---

## Primary Architecture — Streams + Task (`V1.0.2`, `V1.0.9`, `V1.0.12`)

```sql
-- Append-only streams across both invoice ingress planes
CREATE STREAM IF NOT EXISTS INVOICES_REF_STREAM
    ON TABLE INVOICES_REF APPEND_ONLY = TRUE;

CREATE STREAM IF NOT EXISTS INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT_STREAM
    ON TABLE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT APPEND_ONLY = TRUE;

CREATE STREAM IF NOT EXISTS INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE_STREAM
    ON TABLE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE APPEND_ONLY = TRUE;

CREATE OR REPLACE TASK INVOICES_REF_ANOMALY_TASK
    WAREHOUSE = TELECOM_AUDIT_WH_S
    SCHEDULE  = '1 MINUTE'
    WHEN SYSTEM$STREAM_HAS_DATA('INVOICES_REF_STREAM')
      OR SYSTEM$STREAM_HAS_DATA('INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT_STREAM')
      OR SYSTEM$STREAM_HAS_DATA('INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE_STREAM')
AS
    CALL sp_process_stream_anomalies();
```

### Operational Advantages
- **Writer-Agnostic Capture:** Automatically processes every new invoice regardless of whether it originated from `sa_sub_bridge_invoice`, LLM PDF extraction, bulk historical loads, or manual backfills.
- **Zero Idle Compute Cost:** `SYSTEM$STREAM_HAS_DATA(...)` skips warehouse spin-up whenever all three streams are empty.
- **Ingestion Decoupling:** Extraction latency or temporary comparison errors never block blob/Event Hub acknowledgement.
- **Task-Safe Ephemeral Staging (`V1.0.4`):** `sp_process_stream_anomalies.py` drains streams via a short-lived `TRANSIENT` table (`ANOMALY_PENDING_WORK`, immediately dropped after collecting `invoice_id`s), complying with Snowflake owner-rights task restrictions.

---

## Comparison Matrix

| Dimension | Streams + Task (Primary Automated) | HTTP Replay (`sa_sub_trigger_analysis`) |
|---|---|---|
| Covers bulk & out-of-band writers | ✅ Yes (exactly-once stream offset) | Only invoked `invoice_id` |
| Warehouse cost efficiency | ✅ Batched; zero cost when idle | Spins up per request |
| Ingestion decoupling | ✅ Asynchronous | Synchronous |
| Late SOF / backfill re-evaluation | Re-run via HTTP replay | ✅ Immediate on demand |

---

## Environment Role Bindings

Per [ADR-002](../adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md) and the [Snowflake Role Hierarchy](../guides/snowflake-role-hierarchy.md), all three environments run `INVOICES_REF_ANOMALY_TASK` under consistent role bindings:

| Environment | Database | Task Owner (`EXECUTE TASK ON ACCOUNT`) | `OPERATE` Grantee |
|---|---|---|---|
| **dev** | `TELECOM_AUDIT_DB_DEV` | `TELECOM_AUDIT_DEV_ADMIN_ROLE` | `TELECOM_AUDIT_DEV_ETL_ROLE` |
| **stage** | `TELECOM_AUDIT_DB_STAGE` | `TELECOM_AUDIT_STAGE_ADMIN_ROLE` | `TELECOM_AUDIT_STAGE_ETL_ROLE` |
| **prod** | `TELECOM_AUDIT_DB_PROD` | `TELECOM_AUDIT_PROD_ADMIN_ROLE` | `TELECOM_AUDIT_PROD_ETL_ROLE` |
