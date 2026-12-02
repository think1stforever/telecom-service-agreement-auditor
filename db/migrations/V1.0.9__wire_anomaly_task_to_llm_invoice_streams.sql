-- =============================================================================
-- V1.0.9 -- Wire anomaly task to LLM invoice extract streams
--
-- Root cause from DEV E2E testing:
--   LLM invoice data lands in INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT and
--   LLM_INVOICE_LINE, while the automatic anomaly task only drained
--   SERVICE_AGREEMENTS.INVOICES_REF_STREAM. LLM invoices with complete line
--   data therefore never invoked sp_compare_invoice_to_contract or
--   sp_detect_anomalies automatically.
--
-- Changes:
--   1. Create append-only streams on LLM_INVOICE_EXTRACT and LLM_INVOICE_LINE.
--   2. Redeploy sp_process_stream_anomalies so it drains invoice ids from:
--        - INVOICES_REF_STREAM (legacy JSON bridge path)
--        - INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT_STREAM
--        - INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE_STREAM joined to extract
--   3. Recreate INVOICES_REF_ANOMALY_TASK so it wakes on any of those streams.
--      The task is resumed in V1.0.12 after compare/detect are redeployed.
--
-- Idempotent: CREATE STREAM IF NOT EXISTS + CREATE OR REPLACE.
-- =============================================================================

USE ROLE {{ ddl_role }};
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

CREATE STREAM IF NOT EXISTS INVOICES_REF_STREAM
    ON TABLE INVOICES_REF
    APPEND_ONLY = TRUE
    COMMENT = 'Captures new legacy invoice rows for automatic anomaly detection.';

CREATE STREAM IF NOT EXISTS INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT_STREAM
    ON TABLE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT
    APPEND_ONLY = TRUE
    COMMENT = 'Captures new LLM invoice extract headers for automatic anomaly detection.';

CREATE STREAM IF NOT EXISTS INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE_STREAM
    ON TABLE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE
    APPEND_ONLY = TRUE
    COMMENT = 'Captures new LLM invoice line rows for automatic anomaly detection.';

CREATE OR REPLACE PROCEDURE sp_process_stream_anomalies()
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    COMMENT = 'Drains legacy and LLM invoice streams and runs anomaly detection for each new invoice.'
    AS $$
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from snowflake.snowpark import Session

_LOG = logging.getLogger("sa.sp_process_stream_anomalies")


def _row_get(row: Any, col: str) -> Any:
    if hasattr(row, col):
        return getattr(row, col)
    return row.get(col) if hasattr(row, "get") else row[col]


def _log(event: str, **kwargs: Any) -> None:
    _LOG.info(json.dumps({"event": event, **kwargs}, default=str))


def handler(session: Session) -> str:
    run_id = str(uuid.uuid4())
    started = time.perf_counter()
    _log("process_stream.start", run_id=run_id)

    session.sql(
        "CREATE OR REPLACE TRANSIENT TABLE ANOMALY_PENDING_WORK AS "
        "SELECT DISTINCT invoice_id FROM ("
        "  SELECT invoice_id "
        "  FROM INVOICES_REF_STREAM "
        "  WHERE METADATA$ACTION = 'INSERT' "
        "    AND invoice_id IS NOT NULL "
        "  UNION ALL "
        "  SELECT e.invoice_id "
        "  FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT_STREAM e "
        "  WHERE METADATA$ACTION = 'INSERT' "
        "    AND e.invoice_id IS NOT NULL "
        "    AND EXISTS ("
        "      SELECT 1 FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE l "
        "      WHERE l.invoice_extract_id = e.invoice_extract_id"
        "    ) "
        "  UNION ALL "
        "  SELECT e.invoice_id "
        "  FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE_STREAM l "
        "  JOIN INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT e "
        "    ON e.invoice_extract_id = l.invoice_extract_id "
        "  WHERE l.METADATA$ACTION = 'INSERT' "
        "    AND e.invoice_id IS NOT NULL"
        ") pending_invoice_source"
    ).collect()

    rows = session.sql("SELECT invoice_id FROM ANOMALY_PENDING_WORK").collect()
    invoice_ids = [_row_get(r, "INVOICE_ID") for r in rows if _row_get(r, "INVOICE_ID")]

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
    error_ids: list[str] = []

    for invoice_id in invoice_ids:
        try:
            session.call("sp_compare_invoice_to_contract", invoice_id)
            session.call("sp_detect_anomalies", invoice_id)
            processed += 1
            _log("process_stream.invoice_done", run_id=run_id, invoice_id=invoice_id)
        except Exception as exc:
            _LOG.exception(
                json.dumps({
                    "event": "process_stream.invoice_error",
                    "run_id": run_id,
                    "invoice_id": invoice_id,
                    "error": str(exc),
                })
            )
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

ALTER TASK IF EXISTS INVOICES_REF_ANOMALY_TASK SUSPEND;

CREATE OR REPLACE TASK INVOICES_REF_ANOMALY_TASK
    WAREHOUSE = TELECOM_AUDIT_WH_S
    SCHEDULE = '1 MINUTE'
    COMMENT = 'Auto-triggers anomaly detection when new legacy or LLM invoices arrive.'
    WHEN SYSTEM$STREAM_HAS_DATA('INVOICES_REF_STREAM')
      OR SYSTEM$STREAM_HAS_DATA('INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT_STREAM')
      OR SYSTEM$STREAM_HAS_DATA('INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE_STREAM')
AS
    CALL sp_process_stream_anomalies();

GRANT OPERATE ON TASK INVOICES_REF_ANOMALY_TASK TO ROLE {{ etl_role }};
