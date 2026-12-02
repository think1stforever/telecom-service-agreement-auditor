-- =============================================================================
-- V1.0.4 -- Fix sp_process_stream_anomalies: TEMPORARY -> TRANSIENT
--
-- The 2026-07-07 stage E2E auto-trigger test (synthetic invoice inserted into
-- INVOICES_REF, task INVOICES_REF_ANOMALY_TASK fired on the resulting stream
-- data as expected) surfaced this failure on every task run:
--
--   snowflake.snowpark.exceptions.SnowparkSQLException: (1304): ...
--   090236 (42601): Stored procedure execution error:
--   Unsupported statement type 'temporary TABLE'.
--    in function SP_PROCESS_STREAM_ANOMALIES with handler handler
--
-- Root cause: Snowpark procedures executing inside a scheduled task session
-- cannot create TEMPORARY tables. Transient tables have the same lifecycle
-- shape we need (no fail-safe, cheap, no persistence beyond intended use) and
-- are supported inside owner-rights sproc / task sessions.
--
-- This migration redeploys sp_process_stream_anomalies with TEMPORARY replaced
-- by TRANSIENT. The Snowpark procedure source of truth is
-- db/snowpark/procedures/sp_process_stream_anomalies.py; the inlined body below
-- must match. CI has a regression test asserting the CTAS uses TRANSIENT and
-- not TEMPORARY (db/snowpark/tests/test_sp_process_stream_anomalies.py ::
-- test_stream_ctas_uses_transient_not_temporary).
--
-- Idempotent: CREATE OR REPLACE PROCEDURE. Existing task + stream + grants are
-- untouched.
--
-- =============================================================================

USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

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

    # NOTE: Must be TRANSIENT (not TEMPORARY). Snowpark procedures running in a
    # scheduled task session cannot create TEMPORARY tables -- Snowflake raises
    # "Unsupported statement type 'temporary TABLE'." (error 090236). Transient
    # tables have the same lifecycle characteristics we need here (no fail-safe,
    # cheap, ephemeral) and are supported in owner-rights sproc sessions.
    session.sql(
        "CREATE OR REPLACE TRANSIENT TABLE ANOMALY_PENDING_WORK AS "
        "SELECT DISTINCT invoice_id "
        "FROM INVOICES_REF_STREAM "
        "WHERE METADATA$ACTION = 'INSERT' "
        "AND invoice_id IS NOT NULL"
    ).collect()

    rows = session.sql("SELECT invoice_id FROM ANOMALY_PENDING_WORK").collect()
    invoice_ids = [_row_get(r, "INVOICE_ID") for r in rows if _row_get(r, "INVOICE_ID")]

    # Drop the transient scratch table now that we've captured invoice_ids.
    # TRANSIENT tables persist in the schema until explicitly dropped (unlike
    # TEMPORARY which auto-drops at session end); explicit cleanup keeps the
    # drain truly ephemeral and prevents cross-run contention on the table name.
    session.sql("DROP TABLE IF EXISTS ANOMALY_PENDING_WORK").collect()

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

