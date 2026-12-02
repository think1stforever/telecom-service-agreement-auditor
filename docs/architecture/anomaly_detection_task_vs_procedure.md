# Anomaly Detection Trigger: Snowflake Task vs. Application-Invoked Procedure

**Status:** Accepted (Task approach in use) — revisit if a second writer to `INVOICES_REF` appears
**Date:** 2026-07-07

---

## Context

When a new invoice lands in `INVOICES_REF`, the system runs anomaly detection
(`sp_compare_invoice_to_contract` + `sp_detect_anomalies`) to reconcile the
invoice against its contract / service order.

The **detection logic is already a set of stored procedures**. The open question
is only *how those procedures get invoked*:

- **Option A — Snowflake Task (current):** a scheduled task, gated by a stream,
  calls a wrapper procedure that drains new invoice rows and runs detection.
- **Option B — Application-invoked procedure:** the ingestion function calls the
  detection procedures directly, right after it writes the invoice.

So this is **not** "task vs. stored procedure" — the procedures exist either way.
It is **"task-based trigger vs. application-based trigger."**

---

## Option A — Snowflake Task (current implementation)

Created by migration `V1.0.2` and resumed by `V1.0.3`.

```sql
CREATE STREAM IF NOT EXISTS INVOICES_REF_STREAM
    ON TABLE INVOICES_REF APPEND_ONLY = TRUE;

CREATE OR REPLACE TASK INVOICES_REF_ANOMALY_TASK
    WAREHOUSE = TELECOM_AUDIT_WH_S
    SCHEDULE  = '1 MINUTE'
    WHEN SYSTEM$STREAM_HAS_DATA('INVOICES_REF_STREAM')
AS
    CALL sp_process_stream_anomalies();   -- drains stream, runs detection per invoice
```

**Flow:** `INVOICES_REF` insert → captured by `INVOICES_REF_STREAM` → task fires
(≤ 1 min, only when stream has data) → `sp_process_stream_anomalies` → detection procs.

### Pros
- **Catches every new row regardless of writer.** Any path that inserts into
  `INVOICES_REF` (function app, bulk load, backfill, manual insert, another
  service) is picked up exactly once via the stream offset.
- **Decoupled from ingestion.** Detection latency or failure never blocks or
  fails the invoice write.
- **Batched.** All pending rows are processed in a single warehouse spin-up.
- **Self-contained in Snowflake** — no external orchestration.

### Cons
- **Requires `EXECUTE TASK ON ACCOUNT` on the task-owner role.** This is an
  account-level grant that must be issued by an account admin and maintained per
  environment. (It was missing on `TELECOM_AUDIT_DEV_ADMIN_ROLE` and had to be added.)
- Ownership / `OPERATE` grant management (owner = DDL admin, `OPERATE` = ETL role).
- A warehouse (`TELECOM_AUDIT_WH_S`) must exist and the owner must have `USAGE` on it.
- Up to ~1 minute of trigger latency.

---

## Option B — Application-Invoked Procedure

The single writer of `INVOICES_REF` is the `bridge_invoice` function
(`sa_sub_bridge_invoice`), which `MERGE`s the invoice and already holds an open
Snowflake connection as the ETL role. It would call the detection procedures for
the just-written `invoice_id` immediately after the `MERGE` (errors logged,
non-fatal).

### Pros
- **No task, no stream, no `EXECUTE TASK` grant, no ownership/resume management.**
  The account-level privilege dependency disappears entirely.
- **Works identically in every environment** with only `EXECUTE` on the
  procedures — which the ETL role already has (this is how dev's manual path
  runs today).
- **Immediate** — detection runs synchronously with ingestion, no poll lag.
- Simpler deploy: the stream + task migrations go away.

### Cons
- **Only covers invoices written by `bridge_invoice`.** Any other write path
  (bulk load, backfill, another service, manual insert) would be **missed** —
  there is no exactly-once safety net.
- Couples detection to the ingestion path; a detection issue adds latency to (or
  must be carefully isolated from) the ingestion call.
- No batching — the warehouse spins up per invoice, which is more churn/cost at
  high volume.

---

## Comparison

| Dimension | Option A — Task + Stream | Option B — App-invoked procedure |
|---|---|---|
| Catches non-app writers | ✅ yes (exactly-once via stream) | ❌ no (only `bridge_invoice`) |
| Account-level privilege needed | ⚠️ `EXECUTE TASK ON ACCOUNT` per owner role | ✅ none (just `EXECUTE` on procs) |
| Ownership / resume management | ⚠️ required | ✅ none |
| Coupling to ingestion | ✅ decoupled | ⚠️ coupled |
| Batching / cost at volume | ✅ batched, stream-gated | ⚠️ per-invoice warehouse spin-up |
| Trigger latency | ~1 minute | immediate |
| Deploy complexity | migrations for stream + task | none beyond app code |
| Self-alignable without a DBA | ❌ dev needed an admin grant | ✅ yes |

---

## Decision

**Keep Option A (Task) for now.** It provides exactly-once processing of every
new `INVOICES_REF` row independent of the writer, which is the safer default while
the ingestion topology may still evolve.

**Switch to Option B if all of the following hold:**
1. `bridge_invoice` is confirmed to be the **only** writer of `INVOICES_REF`.
2. Per-invoice warehouse spin-up cost is acceptable at expected volume.
3. Removing the `EXECUTE TASK ON ACCOUNT` dependency is desirable (e.g., the DBA
   prefers not to maintain that account-level grant across environments).

If Option B is adopted, retire `INVOICES_REF_STREAM` + `INVOICES_REF_ANOMALY_TASK`
(strip from `V1.0.2`, drop `V1.0.3`) and add the procedure call to
`bridge_invoice` after the `MERGE`.

---

## Current status (2026-07-07)

Option A is deployed and running (`state = started`) in all three environments:

| Env | Database | Task owner | `OPERATE` grantee |
|---|---|---|---|
| dev | `TELECOM_AUDIT_DB_DEV` | `TELECOM_AUDIT_DEV_ADMIN_ROLE` | `TELECOM_AUDIT_DEV_ETL_ROLE` |
| stage | `TELECOM_AUDIT_DB_STAGE` | `TELECOM_AUDIT_STAGE_ADMIN_ROLE` | `TELECOM_AUDIT_STAGE_ETL_ROLE` |
| prod | `TELECOM_AUDIT_DB_PROD` | `TELECOM_AUDIT_PROD_ADMIN_ROLE` | `TELECOM_AUDIT_PROD_ETL_ROLE` |

All three admin (owner) roles hold `EXECUTE TASK ON ACCOUNT`.

