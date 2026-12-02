from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_PROCEDURES_PATH = Path(__file__).resolve().parent.parent / "procedures"
if str(_PROCEDURES_PATH) not in sys.path:
    sys.path.insert(0, str(_PROCEDURES_PATH))

import sp_process_stream_anomalies as sut


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def collect(self) -> list[Any]:
        return list(self._rows)


class StreamFakeSession:
    def __init__(self) -> None:
        self._sql_handlers: list[tuple[str, Any]] = []
        self._call_errors: dict[str, Exception] = {}
        self.sql_calls: list[dict[str, Any]] = []
        self.proc_calls: list[tuple[str, tuple]] = []

    def on_sql(self, pattern: str, response: Any) -> "StreamFakeSession":
        self._sql_handlers.insert(0, (pattern, response))
        return self

    def fail_call(self, proc_name: str, exc: Exception) -> "StreamFakeSession":
        self._call_errors[proc_name] = exc
        return self

    def sql(self, query: str, params: list[Any] | None = None) -> _FakeResult:
        self.sql_calls.append({"sql": query, "params": list(params or [])})
        for pattern, response in self._sql_handlers:
            if pattern in query:
                rows = response(query, params) if callable(response) else response
                return _FakeResult(rows)
        return _FakeResult([])

    def call(self, proc_name: str, *args: Any) -> Any:
        self.proc_calls.append((proc_name, args))
        if proc_name in self._call_errors:
            raise self._call_errors[proc_name]
        return None


class _FirstInvoiceFailSession(StreamFakeSession):
    """Fails sp_compare_invoice_to_contract only on the first invoice call."""

    def __init__(self) -> None:
        super().__init__()
        self._compare_count = 0

    def call(self, proc_name: str, *args: Any) -> Any:
        self.proc_calls.append((proc_name, args))
        if proc_name == "sp_compare_invoice_to_contract":
            self._compare_count += 1
            if self._compare_count == 1:
                raise RuntimeError("first invoice fails")
        return None


def _make_session(
    invoice_ids: list[str],
    call_errors: dict[str, Exception] | None = None,
) -> StreamFakeSession:
    session = StreamFakeSession()
    session.on_sql("INVOICES_REF_STREAM", [])
    session.on_sql(
        "FROM ANOMALY_PENDING_WORK",
        [{"INVOICE_ID": id_} for id_ in invoice_ids],
    )
    for proc, exc in (call_errors or {}).items():
        session.fail_call(proc, exc)
    return session


def test_empty_stream_returns_zero_processed() -> None:
    result = json.loads(sut.handler(_make_session([])))

    assert result["processed"] == 0
    assert result["errors"] == 0
    assert result["error_ids"] == []


def test_empty_stream_makes_no_sproc_calls() -> None:
    session = _make_session([])

    sut.handler(session)

    assert session.proc_calls == []


def test_single_invoice_calls_compare_then_detect() -> None:
    session = _make_session(["INV-001"])

    sut.handler(session)

    names = [c[0] for c in session.proc_calls]
    assert "sp_compare_invoice_to_contract" in names
    assert "sp_detect_anomalies" in names
    assert names.index("sp_compare_invoice_to_contract") < names.index("sp_detect_anomalies")


def test_single_invoice_passes_invoice_id_to_both_sprocs() -> None:
    session = _make_session(["INV-001"])

    sut.handler(session)

    assert ("sp_compare_invoice_to_contract", ("INV-001",)) in session.proc_calls
    assert ("sp_detect_anomalies", ("INV-001",)) in session.proc_calls


def test_single_invoice_returns_one_processed() -> None:
    result = json.loads(sut.handler(_make_session(["INV-001"])))

    assert result["processed"] == 1
    assert result["errors"] == 0
    assert result["error_ids"] == []


def test_multiple_invoices_calls_both_sprocs_for_each() -> None:
    session = _make_session(["INV-001", "INV-002"])

    sut.handler(session)

    names = [c[0] for c in session.proc_calls]
    assert names.count("sp_compare_invoice_to_contract") == 2
    assert names.count("sp_detect_anomalies") == 2


def test_multiple_invoices_returns_correct_processed_count() -> None:
    result = json.loads(sut.handler(_make_session(["INV-001", "INV-002", "INV-003"])))

    assert result["processed"] == 3
    assert result["errors"] == 0


def test_all_invoices_fail_records_all_in_error_ids() -> None:
    session = _make_session(
        ["INV-001", "INV-002"],
        call_errors={"sp_compare_invoice_to_contract": RuntimeError("db error")},
    )

    result = json.loads(sut.handler(session))

    assert result["errors"] == 2
    assert "INV-001" in result["error_ids"]
    assert "INV-002" in result["error_ids"]
    assert result["processed"] == 0


def test_per_invoice_error_does_not_abort_remaining() -> None:
    session = _FirstInvoiceFailSession()
    session.on_sql("INVOICES_REF_STREAM", [])
    session.on_sql(
        "FROM ANOMALY_PENDING_WORK",
        [{"INVOICE_ID": "INV-001"}, {"INVOICE_ID": "INV-002"}],
    )

    result = json.loads(sut.handler(session))

    assert result["errors"] == 1
    assert result["processed"] == 1
    assert "INV-001" in result["error_ids"]
    assert "INV-002" not in result["error_ids"]


def test_stream_consumed_before_processing_invoices() -> None:
    session = _make_session(["INV-001"])

    sut.handler(session)

    stream_idx = next(
        i for i, c in enumerate(session.sql_calls) if "INVOICES_REF_STREAM" in c["sql"]
    )
    pending_idx = next(
        i for i, c in enumerate(session.sql_calls) if "FROM ANOMALY_PENDING_WORK" in c["sql"]
    )
    assert stream_idx < pending_idx, "stream must be consumed (CTAS) before reading pending work"
    ctas_sql = session.sql_calls[stream_idx]["sql"]
    assert "CREATE" in ctas_sql.upper(), "stream must be consumed via CTAS to advance offset"


def test_stream_ctas_uses_transient_not_temporary() -> None:
    # Regression: TEMPORARY tables are unsupported in Snowpark procedures running
    # in scheduled task sessions (Snowflake error 090236). The CTAS that drains
    # INVOICES_REF_STREAM must use TRANSIENT so the task can complete.
    session = _make_session(["INV-001"])

    sut.handler(session)

    stream_sql = next(
        c["sql"] for c in session.sql_calls if "INVOICES_REF_STREAM" in c["sql"]
    ).upper()
    assert "TRANSIENT" in stream_sql, "stream CTAS must use TRANSIENT"
    assert "TEMPORARY" not in stream_sql, "stream CTAS must not use TEMPORARY (task-session unsupported)"


def test_stream_ctas_drains_llm_invoice_extract_stream() -> None:
    session = _make_session(["B2000-1001007"])

    sut.handler(session)

    stream_sql = next(
        c["sql"] for c in session.sql_calls
        if "CREATE OR REPLACE TRANSIENT TABLE ANOMALY_PENDING_WORK" in c["sql"]
    ).upper()
    assert "INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT_STREAM" in stream_sql


def test_stream_ctas_drains_llm_invoice_line_stream() -> None:
    session = _make_session(["B2000-1001007"])

    sut.handler(session)

    stream_sql = next(
        c["sql"] for c in session.sql_calls
        if "CREATE OR REPLACE TRANSIENT TABLE ANOMALY_PENDING_WORK" in c["sql"]
    ).upper()
    assert "INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE_STREAM" in stream_sql
    assert "JOIN INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT" in stream_sql
    assert "L.METADATA$ACTION = 'INSERT'" in stream_sql


def test_extract_stream_requires_joined_line_rows() -> None:
    session = _make_session(["B2000-1001007"])

    sut.handler(session)

    stream_sql = next(
        c["sql"] for c in session.sql_calls
        if "CREATE OR REPLACE TRANSIENT TABLE ANOMALY_PENDING_WORK" in c["sql"]
    ).upper()
    assert "EXISTS" in stream_sql
    assert "INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE" in stream_sql


def test_stream_ctas_uses_union_all_with_outer_distinct() -> None:
    session = _make_session(["B2000-1001007"])

    sut.handler(session)

    stream_sql = next(
        c["sql"] for c in session.sql_calls
        if "CREATE OR REPLACE TRANSIENT TABLE ANOMALY_PENDING_WORK" in c["sql"]
    ).upper()
    assert "SELECT DISTINCT INVOICE_ID FROM (" in stream_sql
    assert stream_sql.count("UNION ALL") == 2
    assert "UNION" not in stream_sql.replace("UNION ALL", "")


def test_stream_ctas_aliases_derived_union_source() -> None:
    session = _make_session(["B2000-1001007"])

    sut.handler(session)

    stream_sql = next(
        c["sql"] for c in session.sql_calls
        if "CREATE OR REPLACE TRANSIENT TABLE ANOMALY_PENDING_WORK" in c["sql"]
    ).upper()
    assert ") PENDING_INVOICE_SOURCE" in stream_sql


def test_transient_scratch_table_dropped_after_capture() -> None:
    # TRANSIENT tables persist beyond session lifetime unlike TEMPORARY. The
    # handler must explicitly drop ANOMALY_PENDING_WORK after capturing
    # invoice_ids to avoid leaving invoice data in a persistent object and to
    # prevent cross-run contention.
    session = _make_session(["INV-001"])

    sut.handler(session)

    select_idx = next(
        i for i, c in enumerate(session.sql_calls) if "FROM ANOMALY_PENDING_WORK" in c["sql"]
    )
    drop_idx = next(
        (i for i, c in enumerate(session.sql_calls)
         if "DROP TABLE" in c["sql"].upper() and "ANOMALY_PENDING_WORK" in c["sql"].upper()),
        None,
    )
    assert drop_idx is not None, "handler must DROP ANOMALY_PENDING_WORK after capturing invoice_ids"
    assert drop_idx > select_idx, "DROP must happen after SELECT invoice_id FROM ANOMALY_PENDING_WORK"


def test_result_contains_run_id_and_duration() -> None:
    result = json.loads(sut.handler(_make_session(["INV-001"])))

    assert "run_id" in result
    assert "duration_ms" in result
    assert isinstance(result["duration_ms"], int)
    assert result["duration_ms"] >= 0
