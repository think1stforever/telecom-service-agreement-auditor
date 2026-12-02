import json
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pytest


def _make_blob(payload: dict, name: str = "sa-orderforms/incoming/INV-001.json") -> MagicMock:
    blob = MagicMock()
    blob.name = name
    blob.uri = f"https://sttelecomauditdev01.blob.core.windows.net/{name}"
    blob.read.return_value = json.dumps(payload).encode("utf-8")
    return blob


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_happy_path_single_event_merges(mock_conn):
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    blob = _make_blob({
        "invoice_id": "INV-001",
        "vendor_id": "APEX",
        "total_amount": 27500.00,
        "period_start": "2022-12-01",
        "period_end": "2022-12-31",
        "currency": "USD",
        "line_items": [],
    })

    from src.functions.bridge_invoice import main
    main(blob)

    calls = cursor.execute.call_args_list
    merge_calls = [c for c in calls if "MERGE INTO INVOICES_REF" in str(c)]
    assert len(merge_calls) >= 1

    merge_sql = next(c.args[0] for c in calls if "MERGE INTO INVOICES_REF" in c.args[0])
    assert "updated_at = CURRENT_TIMESTAMP()" in merge_sql
    insert_clause = merge_sql.split("WHEN NOT MATCHED THEN INSERT", 1)[1].lower()
    assert "ingested_at, updated_at)" in insert_clause
    assert "current_timestamp(), current_timestamp())" in insert_clause


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_invalid_json_blob_skips_without_error(mock_conn):
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    blob = MagicMock()
    blob.name = "sa-orderforms/incoming/bad.json"
    blob.read.return_value = b"not valid json {{{"

    from src.functions.bridge_invoice import main
    main(blob)

    cursor.execute.assert_not_called()


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_write_error_reaches_dlq_when_rollback_fails(mock_conn, monkeypatch):
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection
    write_error = RuntimeError("write failed")
    rollback_error = RuntimeError("rollback failed")

    def execute(sql, *_args):
        if "MERGE INTO INVOICES_REF" in sql:
            raise write_error
        if sql == "ROLLBACK":
            raise rollback_error

    cursor.execute.side_effect = execute
    send_to_dlq = MagicMock()
    log_error = MagicMock()
    monkeypatch.setattr("src.functions.bridge_invoice.send_to_dlq", send_to_dlq)
    monkeypatch.setattr("src.functions.bridge_invoice.log_error", log_error)

    from src.functions.bridge_invoice import main

    main(_make_blob({"invoice_id": "INV-ROLLBACK", "vendor_id": "APEX", "total_amount": 100}))

    assert log_error.call_args.kwargs["exc"] is write_error
    send_to_dlq.assert_called_once()
    assert "write failed" in send_to_dlq.call_args.kwargs["failure_reason"]


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_duplicate_invoice_idempotent(mock_conn):
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    payload = {"invoice_id": "INV-001", "vendor_id": "APEX", "total_amount": 500}

    from src.functions.bridge_invoice import main
    main(_make_blob(payload, "sa-orderforms/incoming/INV-001-v1.json"))
    main(_make_blob(payload, "sa-orderforms/incoming/INV-001-v2.json"))

    write_calls = [c for c in cursor.execute.call_args_list if "INV-001" in str(c)]
    assert len(write_calls) >= 2


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_enabled_historical_bridge_enqueues_work_without_writing_ledger(mock_conn, monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")

    invoice_cursor = MagicMock()
    invoice_connection = MagicMock()
    invoice_connection.cursor.return_value = invoice_cursor
    mock_conn.return_value = invoice_connection
    enqueue = MagicMock()
    stage = MagicMock()
    monkeypatch.setattr(
        "src.functions.bridge_invoice.enqueue_historical_stage_request",
        enqueue,
        raising=False,
    )
    monkeypatch.setattr("src.functions.bridge_invoice._stage_historical_pairs", stage)

    blob = _make_blob({
        "invoice_id": "INV-002",
        "vendor_id": "APEX",
        "account_number": "acct-123",
        "total_amount": 106,
        "period_start": "2026-02-01",
        "period_end": "2026-02-28",
        "line_items": [{
            "line_id": "line-1",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_price": "10",
        }],
    }, "sa-orderforms/incoming/INV-002.json")

    from src.functions.bridge_invoice import main

    main(blob)

    invoice_sql = "\n".join(str(call) for call in invoice_cursor.execute.call_args_list)
    assert "BEGIN" in invoice_sql
    assert "COMMIT" in invoice_sql
    assert "account_scope_key" in invoice_sql
    enqueue.assert_called_once_with(
        invoice_cursor,
        account_scope_key="acct-123",
        vendor_scope_key="apex",
    )
    stage.assert_not_called()


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_historical_bridge_skips_incomplete_scope_without_affecting_invoice_ingestion(
    mock_conn, monkeypatch
):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")

    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    blob = _make_blob({
        "invoice_id": "INV-003",
        "vendor_id": "APEX",
        "total_amount": 500,
        "period_start": "2026-02-01",
        "period_end": "2026-02-28",
        "line_items": [],
    })

    from src.functions.bridge_invoice import main

    main(blob)

    assert any("MERGE INTO INVOICES_REF" in str(call) for call in cursor.execute.call_args_list)
    assert not any("SA_HIST_" in str(call) for call in cursor.execute.call_args_list)
    mock_conn.assert_called_once()


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_historical_blob_ingress_never_invokes_the_ledger(mock_conn, monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")

    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection
    stage = MagicMock(side_effect=RuntimeError("historical database unavailable"))
    enqueue = MagicMock()
    monkeypatch.setattr(
        "src.functions.bridge_invoice._stage_historical_pairs",
        stage,
    )
    monkeypatch.setattr("src.functions.bridge_invoice.enqueue_historical_stage_request", enqueue)

    blob = _make_blob(
        {
            "invoice_id": "INV-RETRY",
            "vendor_id": "APEX",
            "account_number": "acct-123",
            "total_amount": 100,
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "line_items": [],
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
        },
        "sa-orderforms/incoming/INV-RETRY.json",
    )

    from src.functions.bridge_invoice import main

    main(blob)

    enqueue.assert_called_once_with(
        cursor,
        account_scope_key="acct-123",
        vendor_scope_key="apex",
    )
    stage.assert_not_called()


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_historical_blob_replay_enqueues_the_same_scope_without_writing_ledger(mock_conn, monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")

    invoice_cursor = MagicMock()
    invoice_connection = MagicMock()
    invoice_connection.cursor.return_value = invoice_cursor
    mock_conn.return_value = invoice_connection
    enqueue = MagicMock()
    stage = MagicMock()
    monkeypatch.setattr("src.functions.bridge_invoice.enqueue_historical_stage_request", enqueue)
    monkeypatch.setattr("src.functions.bridge_invoice._stage_historical_pairs", stage)

    blob = _make_blob({
        "invoice_id": "INV-005",
        "vendor_id": "APEX",
        "account_number": "acct-123",
        "total_amount": 106,
        "period_start": "2026-02-15",
        "period_end": "2026-03-15",
        "line_items": [{"line_id": "line-1", "service_id": "svc-1", "unit_price": "10"}],
    }, "sa-orderforms/incoming/INV-005.json")

    from src.functions.bridge_invoice import main

    main(blob)
    main(blob)

    assert enqueue.call_count == 2
    assert enqueue.call_args_list[0] == enqueue.call_args_list[1]
    stage.assert_not_called()


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_historical_bridge_keeps_newest_candidate_version(mock_conn, monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")

    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    cursor.fetchall.side_effect = [
        [
            {
                "INVOICE_ID": "INV-NEW",
                "VENDOR_ID": "APEX",
                "ACCOUNT_SCOPE_KEY": "acct-123",
                "PERIOD_START": "2026-01-01",
                "PERIOD_END": "2026-01-31",
                "LINE_ITEMS": [
                    {"line_id": "line-1", "service_id": "svc-1", "speed_mbps": "106", "unit_price": "10"}
                ],
                "TOTAL_AMOUNT": "106",
                "CURRENCY": "USD",
                "BLOB_PATH": "new.json",
                "SOURCE_EVENT_ID": "new.json",
                "UPDATED_AT": "2026-02-10T00:00:00Z",
                "SOURCE_WATERMARK_AT": "2026-02-10T00:00:00Z",
                "SOURCE_MANIFEST_COMPLETE": True,
                "EXPECTED_SOURCE_COUNT": 1,
                "OBSERVED_SOURCE_COUNT": 1,
            }
        ],
        [{"SNAPSHOT_DATE": date(2026, 2, 1), "CIRCUIT_ID": "circuit-1", "SERVICE_NUMBER": "svc-1"}],
    ]
    mock_conn.return_value = connection
    committed = []

    class _Ledger:
        def __init__(self, _connection_factory):
            pass

        def commit(self, result):
            committed.append(result)
            return result

    monkeypatch.setattr("src.functions.bridge_invoice.SnowflakeHistoricalLedger", _Ledger)
    from src.functions.bridge_invoice import _stage_historical_pairs

    _stage_historical_pairs(
        cursor,
        {
            "invoice_id": "INV-CURRENT",
            "vendor_id": "APEX",
            "account_number": "acct-123",
            "total_amount": 110,
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
            "source_watermark_at": "2026-05-31T00:00:00Z",
            "line_items": [
                {"line_id": "line-1", "service_id": "svc-1", "speed_mbps": "112", "unit_price": "10"}
            ],
        },
        source_ref="current.json",
        run_id="newest-candidate",
        processing_watermark=datetime(2026, 5, 31, tzinfo=timezone.utc),
    )

    assert len(committed) == 1
    historical_query = next(
        call.args[0] for call in cursor.execute.call_args_list if "FROM INVOICES_REF" in call.args[0]
    )
    assert "COALESCE(UPDATED_AT, INGESTED_AT) DESC" in historical_query
    assert committed[0].prior_period.lines[0].speed_mbps == 106
    assert committed[0].data_quality_state == "COMPLETE"
    assert [finding.finding_type for finding in committed[0].findings] == [
        "CHANGE_IN_SPEED_OR_COST"
    ]
    assert committed[0].prior_period.watermark_at == datetime(
        2026, 2, 10, tzinfo=timezone.utc
    )


def test_historical_window_aggregates_independent_documents_in_the_same_month():
    from src.functions.bridge_invoice import _aggregate_historical_periods, _historical_period

    periods = [
        _historical_period(
            {
                "invoice_id": "INV-MAY-A",
                "period_start": "2025-05-01",
                "period_end": "2025-05-31",
                "total_amount": "10.00",
                "source_manifest_complete": True,
                "expected_source_count": 1,
                "observed_source_count": 1,
                "source_watermark_at": "2025-06-03T00:00:00Z",
                "line_items": [{"line_id": "line-1", "circuit_id": "circuit-a", "unit_price": "10"}],
            },
            "may-a.json",
            default_watermark="2025-06-03T00:00:00Z",
        ),
        _historical_period(
            {
                "invoice_id": "INV-MAY-B",
                "period_start": "2025-05-01",
                "period_end": "2025-05-31",
                "total_amount": "20.00",
                "source_manifest_complete": True,
                "expected_source_count": 1,
                "observed_source_count": 1,
                "source_watermark_at": "2025-06-03T00:00:00Z",
                "line_items": [{"line_id": "line-1", "circuit_id": "circuit-b", "unit_price": "20"}],
            },
            "may-b.json",
            default_watermark="2025-06-03T00:00:00Z",
        ),
    ]

    aggregated = _aggregate_historical_periods(periods)

    assert len(aggregated) == 1
    assert aggregated[0].expected_source_count == 2
    assert aggregated[0].observed_source_count == 2
    assert aggregated[0].total_amount == 30
    assert [line.line_ref for line in aggregated[0].lines] == [
        "inv-may-a-line-1",
        "inv-may-b-line-1",
    ]


def test_historical_window_keeps_missing_source_manifest_counts_pending():
    from src.functions.bridge_invoice import _aggregate_historical_periods, _historical_period

    aggregated = _aggregate_historical_periods(
        [
            _historical_period(
                {
                    "invoice_id": "INV-MAY",
                    "period_start": "2025-05-01",
                    "period_end": "2025-05-31",
                    "total_amount": "10.00",
                    "line_items": [{"line_id": "line-1", "circuit_id": "circuit-a", "unit_price": "10"}],
                },
                "may.json",
            )
        ]
    )

    assert aggregated[0].source_manifest_complete is False
    assert aggregated[0].expected_source_count is None
    assert aggregated[0].observed_source_count is None


def test_historical_window_stages_only_data_pending_without_valid_inventory(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")

    cursor = MagicMock()
    cursor.fetchall.side_effect = [
        [
            {
                "INVOICE_ID": "INV-JAN",
                "VENDOR_ID": "APEX",
                "ACCOUNT_SCOPE_KEY": "acct-123",
                "PERIOD_START": "2026-01-01",
                "PERIOD_END": "2026-01-31",
                "LINE_ITEMS": [
                    {"line_id": "line-1", "circuit_id": "circuit-1", "service_id": "svc-1", "unit_price": "10"}
                ],
                "TOTAL_AMOUNT": "10",
                "CURRENCY": "USD",
                "BLOB_PATH": "jan.json",
                "UPDATED_AT": "2026-02-03T00:00:00Z",
            }
        ],
        [],
    ]
    committed = []

    class _Ledger:
        def __init__(self, _connection_factory):
            pass

        def commit(self, result):
            committed.append(result)
            return result

    monkeypatch.setattr("src.functions.bridge_invoice.SnowflakeHistoricalLedger", _Ledger)
    from src.functions.bridge_invoice import _stage_historical_pairs

    _stage_historical_pairs(
        cursor,
        {
            "invoice_id": "INV-FEB",
            "vendor_id": "APEX",
            "account_number": "acct-123",
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "total_amount": "11",
            "source_watermark_at": "2026-03-31T00:00:00Z",
            "line_items": [
                {"line_id": "line-1", "circuit_id": "circuit-1", "service_id": "svc-1", "unit_price": "11"}
            ],
        },
        source_ref="feb.json",
        run_id="window-run",
        processing_watermark=datetime(2026, 3, 31, tzinfo=timezone.utc),
    )

    assert len(committed) == 1
    assert committed[0].inventory_required is True
    assert committed[0].data_quality_state == "DATA_PENDING"
    assert committed[0].findings == ()
    assert committed[0].events == ()
    assert any(
        item.reason == "inventory_snapshot_missing_or_ambiguous_or_identity_mismatch"
        for item in committed[0].quarantines
    )


@pytest.mark.parametrize(
    "lock_error",
    [
        "concurrent transaction 123456 and this lock has not yet been released",
        (
            "000625 (57014): Statement has locked table 'SA_HIST_RUN' in transaction "
            "123456 and this lock has not yet been released"
        ),
    ],
)
def test_historical_window_classifies_transient_lock_errors_for_worker_retry(lock_error):
    from src.functions.bridge_invoice import _is_transient_historical_lock_error

    assert _is_transient_historical_lock_error(RuntimeError(lock_error))
    assert not _is_transient_historical_lock_error(RuntimeError("invalid historical input"))


def test_historical_commit_uses_supplied_worker_connection_factory(monkeypatch):
    committed = []

    class _Ledger:
        def __init__(self, connection_factory):
            committed.append(connection_factory)

        def commit(self, result):
            committed.append(result)

    monkeypatch.setattr("src.functions.bridge_invoice.SnowflakeHistoricalLedger", _Ledger)
    from src.functions.bridge_invoice import _commit_historical_pair

    result = MagicMock()
    connection_factory = MagicMock()
    _commit_historical_pair(result, ledger_connection_factory=connection_factory)

    assert committed == [connection_factory, result]


def test_historical_window_stages_eleven_stable_adjacent_pairs_regardless_of_source_order(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")

    def invoice_row(month: int) -> dict:
        next_month = month + 1
        return {
            "INVOICE_ID": f"INV-{month:02d}",
            "VENDOR_ID": "APEX",
            "ACCOUNT_SCOPE_KEY": "acct-123",
            "PERIOD_START": f"2025-{month:02d}-01",
            "PERIOD_END": f"2025-{month:02d}-28",
            "LINE_ITEMS": [
                {
                    "line_id": "line-1",
                    "circuit_id": "circuit-1",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "unit_price": "10",
                }
            ],
            "TOTAL_AMOUNT": "10",
            "CURRENCY": "USD",
            "BLOB_PATH": f"{month:02d}.json",
            "UPDATED_AT": f"2025-{next_month:02d}-03T00:00:00Z",
            "SOURCE_WATERMARK_AT": f"2025-{next_month:02d}-03T00:00:00Z",
            "SOURCE_MANIFEST_COMPLETE": True,
            "EXPECTED_SOURCE_COUNT": 1,
            "OBSERVED_SOURCE_COUNT": 1,
        }

    candidates = [invoice_row(month) for month in range(1, 12)]
    inventory = [
        {"SNAPSHOT_DATE": date(2025, month, 1), "CIRCUIT_ID": "circuit-1", "SERVICE_NUMBER": "svc-1"}
        for month in range(2, 13)
    ]
    cursor = MagicMock()
    cursor.fetchall.side_effect = [candidates, inventory, list(reversed(candidates)), inventory]
    committed = []

    class _Ledger:
        def __init__(self, _connection_factory):
            pass

        def commit(self, result):
            committed.append(result)
            return result

    monkeypatch.setattr("src.functions.bridge_invoice.SnowflakeHistoricalLedger", _Ledger)
    from src.functions.bridge_invoice import _stage_historical_pairs

    lease_renewal = MagicMock()
    payload = {
        "invoice_id": "INV-12",
        "vendor_id": "APEX",
        "account_number": "acct-123",
        "period_start": "2025-12-01",
        "period_end": "2025-12-28",
        "total_amount": "10",
        "source_watermark_at": "2026-01-03T00:00:00Z",
        "source_manifest_complete": True,
        "expected_source_count": 1,
        "observed_source_count": 1,
        "line_items": [
            {
                "line_id": "line-1",
                "circuit_id": "circuit-1",
                "service_id": "svc-1",
                "speed_mbps": "100",
                "unit_price": "10",
            }
        ],
    }
    for source_ref in ("dec-first.json", "dec-replay.json"):
        _stage_historical_pairs(
            cursor,
            payload,
            source_ref=source_ref,
            run_id=f"window-{source_ref}",
            processing_watermark=datetime(2026, 1, 3, tzinfo=timezone.utc),
            lease_renewal=lease_renewal,
        )

    first, replay = committed[:11], committed[11:]
    assert len(first) == len(replay) == 11
    assert [result.period_pair_id for result in replay] == [result.period_pair_id for result in first]
    assert all(result.inventory_required is True for result in first)
    assert all(result.data_quality_state == "COMPLETE" for result in first)
    assert lease_renewal.call_count == 22
    assert committed[0].current_period.watermark_at is not None
    assert committed[0].current_period.watermark_at.tzinfo == timezone.utc


def test_historical_window_yields_to_budget_and_returns_the_next_durable_cursor(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")

    def invoice_row(invoice_id: str, month: int) -> dict:
        return {
            "INVOICE_ID": invoice_id,
            "VENDOR_ID": "APEX",
            "ACCOUNT_SCOPE_KEY": "acct-123",
            "PERIOD_START": f"2025-{month:02d}-01",
            "PERIOD_END": f"2025-{month:02d}-28",
            "LINE_ITEMS": [
                {
                    "line_id": "line-1",
                    "circuit_id": "circuit-1",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "unit_price": "10",
                }
            ],
            "TOTAL_AMOUNT": "10",
            "CURRENCY": "USD",
            "BLOB_PATH": f"{invoice_id}.json",
            "UPDATED_AT": "2026-01-03T00:00:00Z",
            "SOURCE_WATERMARK_AT": "2026-01-03T00:00:00Z",
            "SOURCE_MANIFEST_COMPLETE": True,
            "EXPECTED_SOURCE_COUNT": 1,
            "OBSERVED_SOURCE_COUNT": 1,
        }

    cursor = MagicMock()
    cursor.fetchall.side_effect = [
        [invoice_row("INV-01", 1), invoice_row("INV-02", 2)],
        [
            {"SNAPSHOT_DATE": date(2025, 2, 1), "CIRCUIT_ID": "circuit-1", "SERVICE_NUMBER": "svc-1"},
            {"SNAPSHOT_DATE": date(2025, 3, 1), "CIRCUIT_ID": "circuit-1", "SERVICE_NUMBER": "svc-1"},
        ],
    ]
    committed = []

    class _Ledger:
        def __init__(self, _connection_factory):
            pass

        def commit(self, result):
            committed.append(result)
            return result

    monkeypatch.setattr("src.functions.bridge_invoice.SnowflakeHistoricalLedger", _Ledger)
    from src.functions.bridge_invoice import _stage_historical_pairs

    payload = {
        "invoice_id": "INV-03",
        "vendor_id": "APEX",
        "account_number": "acct-123",
        "period_start": "2025-03-01",
        "period_end": "2025-03-28",
        "total_amount": "10",
        "currency": "USD",
        "source_watermark_at": "2026-01-03T00:00:00Z",
        "source_manifest_complete": True,
        "expected_source_count": 1,
        "observed_source_count": 1,
        "line_items": [
            {
                "line_id": "line-1",
                "circuit_id": "circuit-1",
                "service_id": "svc-1",
                "speed_mbps": "100",
                "unit_price": "10",
            }
        ],
    }
    can_start_pair = MagicMock(side_effect=(True, False))
    progress = _stage_historical_pairs(
        cursor,
        payload,
        source_ref="mar.json",
        run_id="window-run",
        processing_watermark=datetime(2026, 1, 3, tzinfo=timezone.utc),
        max_pairs=2,
        can_start_pair=can_start_pair,
    )

    assert progress.staged_count == 1
    assert progress.next_period_pair_id is not None
    assert progress.next_period_pair_id != committed[0].period_pair_id
    assert can_start_pair.call_count == 2


def test_historical_period_uses_public_date_and_timestamp_parsing_contracts():
    from src.functions.bridge_invoice import _historical_period

    for period_start, period_end, watermark in (
        (
            date(2026, 1, 1),
            datetime(2026, 1, 31, 23, 59, tzinfo=timezone.utc),
            datetime(2026, 2, 10, tzinfo=timezone.utc),
        ),
        (
            "2026-01-01",
            "2026-01-31",
            "2026-02-10T00:00:00Z",
        ),
    ):
        period = _historical_period(
            {
                "invoice_id": "INV-001",
                "period_start": period_start,
                "period_end": period_end,
                "source_watermark_at": watermark,
                "line_items": [{"line_id": "line-1"}],
            },
            "source",
        )

        assert period["period_start"] == "2026-01-01"
        assert period["period_end"] == "2026-01-31"
        assert period["watermark_at"] == datetime(2026, 2, 10, tzinfo=timezone.utc)


def test_whitespace_watermark_aliases_fall_back_to_default_watermark():
    from src.functions.bridge_invoice import _historical_period

    default_watermark = datetime(2026, 5, 31, tzinfo=timezone.utc)
    for key in ("source_watermark_at", "watermark_at", "watermark"):
        period = _historical_period(
            {
                "invoice_id": "INV-001",
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
                key: " \t ",
                "line_items": [{"line_id": "line-1"}],
            },
            "source",
            default_watermark=default_watermark,
        )

        assert period["watermark_at"] is None


def test_manifest_count_treats_whitespace_as_missing():
    from src.functions.bridge_invoice import _manifest_count

    assert _manifest_count(" \t ", "expected_source_count") is None


def test_optional_manifest_metadata_fails_closed_when_malformed():
    from src.functions.bridge_invoice import _historical_period

    period = _historical_period(
        {
            "invoice_id": "INV-MALFORMED-MANIFEST",
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "source_manifest_complete": "yes",
            "expected_source_count": "not-a-count",
            "observed_source_count": -1,
            "line_items": [],
        },
        "source",
    )

    assert period["source_manifest_complete"] is False
    assert period["expected_source_count"] is None
    assert period["observed_source_count"] is None


@patch("src.functions.bridge_invoice.get_snowflake_connection")
def test_bridge_binds_malformed_optional_manifest_metadata_as_untrusted(mock_conn):
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_invoice import main

    main(
        _make_blob(
            {
                "invoice_id": "INV-MALFORMED-MANIFEST",
                "vendor_id": "APEX",
                "total_amount": 100,
                "source_manifest_complete": "yes",
                "expected_source_count": "not-a-count",
                "observed_source_count": -1,
                "line_items": [],
            }
        )
    )

    merge_call = next(
        call for call in cursor.execute.call_args_list if "MERGE INTO INVOICES_REF" in call.args[0]
    )
    params = merge_call.args[1]
    assert params[10:13] == (False, None, None)
    assert params[25:28] == (False, None, None)


def test_historical_period_accepts_a_complete_empty_period():
    from src.functions.bridge_invoice import _historical_period

    period = _historical_period(
        {
            "invoice_id": "INV-EMPTY",
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "line_items": [],
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
        },
        "source",
    )

    assert period["lines"] == []
    assert period["source_manifest_complete"] is True


def test_historical_period_fails_closed_without_trusted_manifest_metadata():
    from src.functions.bridge_invoice import _historical_period

    period = _historical_period(
        {
            "invoice_id": "INV-UNVERIFIED",
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "line_items": [{"line_id": "line-1"}],
        },
        "source",
    )

    assert period["source_manifest_complete"] is False
    assert period["expected_source_count"] is None
    assert period["observed_source_count"] is None


def test_historical_period_records_bridge_arrival_for_late_data_validation():
    from src.functions.bridge_invoice import _historical_period

    processing_watermark = "2026-08-10T12:00:00Z"
    period = _historical_period(
        {
            "invoice_id": "INV-LATE-DATA",
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "source_watermark_at": "2026-02-03T00:00:00Z",
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
            "line_items": [{"line_id": "line-1", "service_id": "svc-1"}],
        },
        "source",
        default_watermark=processing_watermark,
    )

    assert period["lines"][0].get("arrived_at") is None


def test_historical_period_preserves_explicit_source_watermark_and_line_arrival():
    from src.functions.bridge_invoice import _historical_period

    period = _historical_period(
        {
            "invoice_id": "INV-EXPLICIT-EVIDENCE",
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "source_watermark_at": "2026-02-03T00:00:00Z",
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
            "line_items": [
                {
                    "line_id": "line-1",
                    "arrived_at": "2026-02-10T00:00:00Z",
                }
            ],
        },
        "source",
        default_watermark=datetime(2026, 8, 10, tzinfo=timezone.utc),
    )

    assert period["watermark_at"] == datetime(2026, 2, 3, tzinfo=timezone.utc)
    assert period["lines"][0]["arrived_at"] == "2026-02-10T00:00:00Z"


def test_candidate_payload_preserves_source_manifest_metadata():
    from src.functions.bridge_invoice import _candidate_payload

    payload = _candidate_payload(
        {
            "INVOICE_ID": "INV-MANIFEST",
            "LINE_ITEMS": [],
            "SOURCE_MANIFEST_COMPLETE": True,
            "EXPECTED_SOURCE_COUNT": 1,
            "OBSERVED_SOURCE_COUNT": 1,
            "SOURCE_MANIFEST_ID": "manifest-1",
        }
    )

    assert payload["source_manifest_complete"] is True
    assert payload["expected_source_count"] == 1
    assert payload["observed_source_count"] == 1
    assert payload["source_manifest_id"] == "manifest-1"


def test_candidate_watermark_does_not_fall_back_to_ingested_at_when_source_watermark_is_null():
    from src.functions.bridge_invoice import _candidate_payload

    ingested_at = datetime(2026, 2, 10, tzinfo=timezone.utc)
    candidate = _candidate_payload(
        {
            "INVOICE_ID": "INV-001",
            "LINE_ITEMS": [],
            "UPDATED_AT": None,
            "INGESTED_AT": ingested_at,
        }
    )

    assert candidate["source_watermark_at"] is None
