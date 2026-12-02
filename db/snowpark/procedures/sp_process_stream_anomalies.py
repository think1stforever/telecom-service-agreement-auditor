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

    # NOTE: Must be TRANSIENT (not TEMPORARY). Snowpark procedures running in a
    # scheduled task session cannot create TEMPORARY tables -- Snowflake raises
    # "Unsupported statement type 'temporary TABLE'." (error 090236). Transient
    # tables have the same lifecycle characteristics we need here (no fail-safe,
    # cheap, ephemeral) and are supported in owner-rights sproc sessions.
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
