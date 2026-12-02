-- =============================================================================
-- V1.0.2 -- Anomaly detection stream and task
--
-- Creates the Snowflake objects that satisfy pipeline requirements:
--   "Anomaly detection procedure runs automatically after invoice JSON ingestion"
--
-- Objects created:
--   INVOICES_REF_STREAM          - append-only stream on INVOICES_REF
--   sp_process_stream_anomalies  - drains the stream, calls the two detection sprocs
--   INVOICES_REF_ANOMALY_TASK    - scheduled task; fires when the stream has data
--
-- Design notes:
--   The task fires every minute but only executes when SYSTEM$STREAM_HAS_DATA
--   returns TRUE, so there is no warehouse cost when no new invoices have arrived.
--
--   Inside sp_process_stream_anomalies the stream is consumed via a CTAS
--   (CREATE ... AS SELECT FROM INVOICES_REF_STREAM). This is the Snowflake-
--   recommended pattern for advancing the stream offset inside a stored procedure.
--   If the procedure fails after the CTAS, the offset is already advanced and
--   the failed invoices will not be retried automatically; use the HTTP endpoint
--   sa_sub_trigger_analysis for manual re-runs.
--
--   SOF ordering: sp_detect_anomalies is idempotent (it purges before inserting).
--   Invoices that arrive before their matching SOF will be flagged as
--   PHANTOM_BILLING or ORPHAN_INVOICE_LINE. Once the SOF lands, a manual
--   re-run via sa_sub_trigger_analysis corrects the record. A separate
--   SA_SERVICE_ORDER stream/task for automatic SOF-arrival re-trigger is
--   tracked as follow-up work.
--
-- Task ownership:
--   The task is created by the DDL admin role (TELECOM_AUDIT_*_ADMIN_ROLE).
--   OPERATE is granted to {{ etl_role }} at the end of this migration so the
--   function app can suspend/resume the task independently of schemachange
--   deployments.
--
-- =============================================================================

USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

-- ---------------------------------------------------------------------------
-- 1. Append-only stream on INVOICES_REF
--    APPEND_ONLY = TRUE: captures INSERT rows only (new invoices).
--    UPDATEs (e.g. anomaly_status writeback) do not re-trigger detection.
-- ---------------------------------------------------------------------------
CREATE STREAM IF NOT EXISTS INVOICES_REF_STREAM
    ON TABLE INVOICES_REF
    APPEND_ONLY = TRUE
    COMMENT = 'Captures new invoice rows for automatic anomaly detection.';

-- ---------------------------------------------------------------------------
-- 2. Wrapper stored procedure
--    Drains INVOICES_REF_STREAM via CTAS (advances offset), then calls
--    sp_compare_invoice_to_contract and sp_detect_anomalies per invoice.
--    Returns a JSON summary: {"processed": N, "errors": M, "error_ids": [...]}
-- ---------------------------------------------------------------------------
CREATE OR REPLACE PROCEDURE sp_process_stream_anomalies()
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    COMMENT = 'Drains INVOICES_REF_STREAM and runs anomaly detection for each new invoice.'
    AS $$
import json
import logging
import time
import uuid

_LOG = logging.getLogger("sa.sp_process_stream_anomalies")


def _row_get(row, col):
    if hasattr(row, col):
        return getattr(row, col)
    return row.get(col) if hasattr(row, "get") else row[col]


def _log(event, **kwargs):
    _LOG.info(json.dumps({"event": event, **kwargs}, default=str))


def handler(session):
    run_id = str(uuid.uuid4())
    started = time.perf_counter()
    _log("process_stream.start", run_id=run_id)

    session.sql(
        "CREATE OR REPLACE TEMPORARY TABLE ANOMALY_PENDING_WORK AS "
        "SELECT DISTINCT invoice_id "
        "FROM INVOICES_REF_STREAM "
        "WHERE METADATA$ACTION = 'INSERT' "
        "AND invoice_id IS NOT NULL"
    ).collect()

    rows = session.sql("SELECT invoice_id FROM ANOMALY_PENDING_WORK").collect()
    invoice_ids = [_row_get(r, "INVOICE_ID") for r in rows if _row_get(r, "INVOICE_ID")]

    if not invoice_ids:
        _log("process_stream.nothing_to_process", run_id=run_id)
        return json.dumps({
            "run_id": run_id,
            "processed": 0,
            "errors": 0,
            "error_ids": [],
            "duration_ms": int((time.perf_counter() - started) * 1000),
        })

    processed = 0
    errors = 0
    error_ids = []

    for invoice_id in invoice_ids:
        try:
            session.call("sp_compare_invoice_to_contract", invoice_id)
            session.call("sp_detect_anomalies", invoice_id)
            processed += 1
            _log("process_stream.invoice_done", run_id=run_id, invoice_id=invoice_id)
        except Exception as exc:
            _LOG.exception(json.dumps({
                "event": "process_stream.invoice_error",
                "run_id": run_id,
                "invoice_id": invoice_id,
                "error": str(exc),
            }))
            errors += 1
            error_ids.append(invoice_id)

    result = {
        "run_id": run_id,
        "processed": processed,
        "errors": errors,
        "error_ids": error_ids,
        "duration_ms": int((time.perf_counter() - started) * 1000),
    }
    _log("process_stream.done", run_id=run_id, processed=processed, errors=errors)
    return json.dumps(result)
$$;

-- ---------------------------------------------------------------------------
-- 3. Scheduled task
--    WAREHOUSE: TELECOM_AUDIT_WH_S (XSmall) -- lightweight; sp_compare_invoice_to_contract
--    and sp_detect_anomalies run as session.call() within this same task warehouse.
--    SCHEDULE: every 1 minute; Snowflake skips execution (no credit consumed)
--    when SYSTEM$STREAM_HAS_DATA returns FALSE.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE TASK INVOICES_REF_ANOMALY_TASK
    WAREHOUSE = TELECOM_AUDIT_WH_S
    SCHEDULE = '1 MINUTE'
    COMMENT = 'Auto-triggers anomaly detection when new invoices arrive in INVOICES_REF.'
    WHEN SYSTEM$STREAM_HAS_DATA('INVOICES_REF_STREAM')
AS
    CALL sp_process_stream_anomalies();

-- ---------------------------------------------------------------------------
-- 4. RESUME moved to V1.0.3.
--    ALTER TASK RESUME requires EXECUTE TASK on the account held by the task
--    owner role. V1.0.2 creates the task under the DDL admin role which lacks
--    EXECUTE TASK in stage/prod. V1.0.3 transfers ownership to the ETL role
--    (which has EXECUTE TASK) and performs the RESUME there.
--    GRANT OPERATE below (step 5) stays in this migration and succeeds under
--    the DDL admin role as the current task owner.
-- ---------------------------------------------------------------------------

-- ---------------------------------------------------------------------------
-- 5. Grant OPERATE to the ETL role so the function app can suspend/resume
--    the task independently of schemachange deployments.
-- ---------------------------------------------------------------------------
GRANT OPERATE ON TASK INVOICES_REF_ANOMALY_TASK TO ROLE {{ etl_role }};

