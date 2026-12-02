from datetime import date, datetime, timezone
from unittest.mock import ANY, MagicMock, call, patch

import pytest

from src.functions.historical_line_item_scan import (
    HistoricalPeriodPair,
    HistoricalWorkBudget,
    RuntimeStats,
    StageRequestStats,
    claim_pending_period_pairs,
    load_pending_period_pairs,
    main,
    process_historical_stage_requests,
    process_pending_periods,
)
from src.functions.historical_line_items import compare_historical_lines
from src.functions.historical_stage_queue import (
    HistoricalStageRequest,
    HistoricalStageRequestOwnershipLost,
)


class _Cursor:
    description = None

    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.closed = False

    def execute(self, sql, params=()):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class _Connection:
    def __init__(self, cursor):
        self.cursor_instance = cursor
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True


def _row(period_role, line_ref):
    return {
        "PERIOD_PAIR_ID": "pair-1",
        "ACCOUNT_SCOPE_KEY": "account-a",
        "VENDOR_SCOPE_KEY": "vendor-a",
        "PRIOR_PERIOD_START": date(2026, 1, 1),
        "PRIOR_PERIOD_END": date(2026, 1, 31),
        "PRIOR_PERIOD_SEQUENCE": 1,
        "PRIOR_WATERMARK_AT": "2026-02-03T00:00:00Z",
        "PRIOR_SOURCE_WINDOW_START": None,
        "PRIOR_SOURCE_WINDOW_END": None,
        "CURRENT_PERIOD_START": date(2026, 2, 1),
        "CURRENT_PERIOD_END": date(2026, 2, 28),
        "CURRENT_PERIOD_SEQUENCE": 2,
        "CURRENT_WATERMARK_AT": "2026-05-31T00:00:00Z",
        "CURRENT_SOURCE_WINDOW_START": None,
        "CURRENT_SOURCE_WINDOW_END": None,
        "PERIOD_ROLE": period_role,
        "LINE_REF": line_ref,
        "LINE_CLASS": "SERVICE",
        "SERVICE_ID": "svc-1",
        "CIRCUIT_ID": None,
        "PRODUCT_TYPE": "ethernet",
        "LOCATION_A": "a",
        "LOCATION_Z": "z",
        "SERVICE_SEQUENCE": "1",
        "SPEED_MBPS": "100" if period_role == "PRIOR" else "106",
        "UNIT_COST": "10",
        "CURRENCY": "USD",
        "LINE_SOURCE_SYSTEM": "invoice",
        "LINE_SOURCE_REF": f"source-{period_role.lower()}",
        "LINE_SOURCE_FINGERPRINT": f"fingerprint-{period_role.lower()}",
        "LINE_SOURCE_RANK": 1,
        "LINE_EFFECTIVE_AT": None,
        "LINE_ARRIVED_AT": None,
        "MANIFEST_COMPLETE": True,
        "EXPECTED_SOURCE_COUNT": 1,
        "OBSERVED_SOURCE_COUNT": 1,
        "SOURCE_WATERMARK_AT": (
            "2026-02-03T00:00:00Z" if period_role == "PRIOR" else "2026-05-31T00:00:00Z"
        ),
        "SOURCE_MANIFEST_ID": f"manifest-{period_role.lower()}",
        "PERIOD_TOTAL_AMOUNT": "100" if period_role == "PRIOR" else "106",
        "PRIOR_PERIOD_TOTAL_AMOUNT": "100",
        "CURRENT_PERIOD_TOTAL_AMOUNT": "106",
        "PRIOR_PERIOD_CURRENCY": "USD",
        "CURRENT_PERIOD_CURRENCY": "USD",
    }


def test_load_pending_period_pairs_groups_source_lines_and_requires_adjacent_work():
    cursor = _Cursor([_row("PRIOR", "prior-1"), _row("CURRENT", "current-1")])
    connection = _Connection(cursor)

    pairs = load_pending_period_pairs(connection, limit=10)

    assert len(pairs) == 1
    pair = pairs[0]
    assert pair.period_pair_id == "pair-1"
    assert pair.account_scope_key == "account-a"
    assert pair.prior["lines"][0]["line_ref"] == "prior-1"
    assert pair.current["lines"][0]["line_ref"] == "current-1"
    assert pair.prior["period_sequence"] == 1
    assert pair.current["period_sequence"] == 2
    assert pair.prior["total_amount"] == "100"
    assert pair.current["total_amount"] == "106"
    assert pair.inventory_required is False
    assert cursor.calls[0][1] == (10,)
    assert "ADJACENCY_VALID = TRUE" in cursor.calls[0][0]
    assert "p.INVENTORY_REQUIRED" in cursor.calls[0][0]
    assert "STATE IN ('PENDING', 'RETRY', 'DATA_PENDING')" in cursor.calls[0][0]
    assert "LEFT JOIN SA_HIST_SOURCE_HEADER AS h" in cursor.calls[0][0]
    assert "h.ACTIVE = TRUE" in cursor.calls[0][0]
    assert "l.PERIOD_PAIR_ID = h.PERIOD_PAIR_ID" in cursor.calls[0][0]
    assert "l.PERIOD_START = h.PERIOD_START" in cursor.calls[0][0]
    assert "l.PERIOD_END = h.PERIOD_END" in cursor.calls[0][0]
    assert "l.ACTIVE = TRUE" in cursor.calls[0][0]
    assert cursor.closed is True
    assert connection.closed is True


def test_load_pending_period_pairs_preserves_charge_type_for_historical_comparison():
    prior = _row("PRIOR", "prior-nrc")
    prior["CHARGE_TYPE"] = "NRC"
    current = _row("CURRENT", "current-nrc")
    current["CHARGE_TYPE"] = "NRC"
    cursor = _Cursor([prior, current])
    connection = _Connection(cursor)

    pair = load_pending_period_pairs(connection, limit=10)[0]
    assert pair.prior["lines"][0]["charge_type"] == "NRC"
    assert "l.CHARGE_TYPE" in cursor.calls[0][0]
    result = compare_historical_lines(
        pair.prior,
        pair.current,
        account_scope_key=pair.account_scope_key,
        vendor_scope_key=pair.vendor_scope_key,
    )

    assert result.findings == ()


def test_load_pending_period_pairs_preserves_complete_empty_source_period():
    cursor = _Cursor([_row("PRIOR", None), _row("CURRENT", "current-1")])
    connection = _Connection(cursor)

    pairs = load_pending_period_pairs(connection, limit=10)

    assert pairs[0].prior["lines"] == []
    assert pairs[0].prior["source_manifest_complete"] is True
    assert pairs[0].prior["expected_source_count"] == 1
    assert pairs[0].prior["observed_source_count"] == 1


def test_load_pending_period_pairs_fails_closed_for_any_pre_watermark_header():
    prior_ready = _row("PRIOR", "prior-ready")
    prior_ready["SOURCE_HEADER_ID"] = "prior-header-ready"
    prior_late = _row("PRIOR", "prior-late")
    prior_late["SOURCE_HEADER_ID"] = "prior-header-late"
    prior_late["SOURCE_WATERMARK_AT"] = "2026-01-31T00:00:00Z"
    current = _row("CURRENT", "current-1")
    current["SOURCE_HEADER_ID"] = "current-header"
    cursor = _Cursor([prior_late, prior_ready, current])
    connection = _Connection(cursor)

    pair = load_pending_period_pairs(connection, limit=10)[0]
    result = compare_historical_lines(
        pair.prior,
        pair.current,
        account_scope_key=pair.account_scope_key,
        vendor_scope_key=pair.vendor_scope_key,
    )

    assert pair.prior["watermark_at"] == datetime(2026, 1, 31, tzinfo=timezone.utc)
    assert result.data_quality_state == "DATA_PENDING"
    assert not result.findings


def test_load_pending_period_pairs_marks_mismatched_header_counts_incomplete():
    prior = _row("PRIOR", "prior-1")
    prior["SOURCE_HEADER_ID"] = "prior-header"
    prior["EXPECTED_SOURCE_COUNT"] = 2
    prior["OBSERVED_SOURCE_COUNT"] = 1
    current = _row("CURRENT", "current-1")
    current["SOURCE_HEADER_ID"] = "current-header"
    cursor = _Cursor([prior, current])
    connection = _Connection(cursor)

    pair = load_pending_period_pairs(connection, limit=10)[0]

    assert pair.prior["source_manifest_complete"] is False


def test_load_pending_period_pairs_fails_closed_when_header_watermark_is_missing():
    prior = _row("PRIOR", "prior-1")
    prior["SOURCE_WATERMARK_AT"] = None
    current = _row("CURRENT", "current-1")
    cursor = _Cursor([prior, current])
    connection = _Connection(cursor)

    pair = load_pending_period_pairs(connection, limit=10)[0]
    result = compare_historical_lines(
        pair.prior,
        pair.current,
        account_scope_key=pair.account_scope_key,
        vendor_scope_key=pair.vendor_scope_key,
    )

    assert result.data_quality_state == "DATA_PENDING"
    assert result.quarantines[0].reason == "source_header_evidence_invalid"


def test_load_pending_period_pairs_preserves_each_header_manifest_id():
    prior_one = _row("PRIOR", "prior-1")
    prior_one["SOURCE_HEADER_ID"] = "prior-header-one"
    prior_one["SOURCE_MANIFEST_ID"] = "manifest-one"
    prior_two = _row("PRIOR", "prior-2")
    prior_two["SOURCE_HEADER_ID"] = "prior-header-two"
    prior_two["SOURCE_MANIFEST_ID"] = "manifest-two"
    current = _row("CURRENT", "current-1")
    cursor = _Cursor([prior_one, prior_two, current])
    connection = _Connection(cursor)

    pair = load_pending_period_pairs(connection, limit=10)[0]

    assert pair.prior["source_manifest_id"] is None
    assert pair.prior["source_manifest_ids"] == ("manifest-one", "manifest-two")
    assert [header["manifest_id"] for header in pair.prior["source_headers"]] == [
        "manifest-one",
        "manifest-two",
    ]


def test_claim_pending_period_pairs_atomically_assigns_processing_lease():
    cursor = _Cursor([_row("PRIOR", "prior-1"), _row("CURRENT", "current-1")])
    connection = _Connection(cursor)

    pairs = claim_pending_period_pairs(
        lambda: connection,
        limit=10,
        claim_token="runtime-run-claim",
        lease_seconds=900,
    )

    assert len(pairs) == 1
    claim_sql, claim_params = cursor.calls[0]
    assert "UPDATE SA_HIST_PERIOD_PAIR" in claim_sql
    assert "STATE = 'PROCESSING'" in claim_sql
    assert "CLAIM_LEASE_UNTIL" in claim_sql
    assert claim_params == ("runtime-run-claim", 900, 10)
    select_sql, select_params = next(
        (sql, params)
        for sql, params in cursor.calls
        if "FROM candidate_pairs" in sql and "CLAIM_TOKEN = %s" in sql
    )
    assert "CLAIM_TOKEN = %s" in select_sql
    assert select_params == ("runtime-run-claim", 10)


def test_claimed_pair_failure_is_released_for_retry(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    pair = HistoricalPeriodPair(
        period_pair_id="pair-1",
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior={},
        current={},
    )
    connection = _Connection(_Cursor([]))

    with patch(
        "src.functions.historical_line_item_scan.claim_pending_period_pairs",
        return_value=(pair,),
    ), patch(
        "src.functions.historical_line_item_scan.run_historical_comparison",
        side_effect=RuntimeError("temporary failure"),
    ):
        stats = process_pending_periods(
            lambda: connection,
            batch_size=10,
            run_id="runtime-run",
        )

    assert stats == RuntimeStats(selected_count=1, processed_count=0, failed_count=1, outbox_event_count=0)
    release_sql, release_params = next(
        (sql, params)
        for sql, params in connection.cursor_instance.calls
        if "STATE = 'RETRY'" in sql
    )
    assert "STATE = 'RETRY'" in release_sql
    assert "CLAIM_TOKEN = %s" in release_sql
    assert release_params[0] == "pair-1"
    assert release_params[1].startswith("runtime-run-")


def test_process_pending_periods_commits_rules_only_comparisons_to_snowflake_ledger(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")
    pair = HistoricalPeriodPair(
        period_pair_id="pair-1",
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior={
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "period_sequence": 1,
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
            "watermark_at": "2026-02-03T00:00:00Z",
            "lines": [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        },
        current={
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "period_sequence": 2,
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
            "watermark_at": "2026-05-31T00:00:00Z",
            "lines": [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
        },
    )
    query_connection = _Connection(_Cursor([]))
    committed = []
    ledger_instances = []

    class _Ledger:
        def __init__(self, connection_factory):
            self.connection_factory = connection_factory
            ledger_instances.append(self)

        def commit(self, result, *, claim_token=None):
            committed.append(result)
            return result

    with patch(
        "src.functions.historical_line_item_scan.claim_pending_period_pairs",
        return_value=(pair,),
    ), patch(
        "src.functions.historical_line_item_scan.SnowflakeHistoricalLedger",
        _Ledger,
    ):
        stats = process_pending_periods(lambda: query_connection, batch_size=10, run_id="runtime-run")

    assert stats == RuntimeStats(selected_count=1, processed_count=1, failed_count=0, outbox_event_count=1)
    assert committed[0].period_pair_id == "pair-1"
    assert committed[0].findings[0].finding_type == "CHANGE_IN_SPEED_OR_COST"
    assert committed[0].events[0].event_type == "sa.historical.finding.v1"
    assert len(ledger_instances) == 1


def test_process_pending_periods_does_not_claim_pairs_when_cleanup_budget_is_reserved(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    connection = _Connection(_Cursor([]))
    work_budget = MagicMock()
    work_budget.can_start_work.return_value = False

    with patch(
        "src.functions.historical_line_item_scan.claim_pending_period_pairs",
    ) as claim:
        stats = process_pending_periods(
            lambda: connection,
            batch_size=1,
            run_id="runtime-run",
            work_budget=work_budget,
        )

    assert stats == RuntimeStats(selected_count=0, processed_count=0, failed_count=0, outbox_event_count=0)
    claim.assert_not_called()
    work_budget.can_start_work.assert_called_once()


def test_historical_work_budget_reserves_two_statements_and_cleanup(monkeypatch):
    work_budget = HistoricalWorkBudget(
        deadline=1200,
        statement_timeout_seconds=300,
        cleanup_reserve_seconds=120,
    )

    monkeypatch.setattr("src.functions.historical_line_item_scan.time.monotonic", lambda: 480)
    assert work_budget.can_start_work() is True

    monkeypatch.setattr("src.functions.historical_line_item_scan.time.monotonic", lambda: 481)
    assert work_budget.can_start_work() is False


def test_process_pending_periods_releases_unstarted_claims_when_budget_expires(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    pairs = (
        HistoricalPeriodPair("pair-1", "account-a", "vendor-a", {}, {}),
        HistoricalPeriodPair("pair-2", "account-a", "vendor-a", {}, {}),
    )
    connection = _Connection(_Cursor([]))
    work_budget = MagicMock()
    work_budget.can_start_work.side_effect = (True, True, False)
    persisted = MagicMock(events=())

    class _Ledger:
        def __init__(self, _connection_factory):
            pass

        def commit(self, _result, *, claim_token=None):
            return persisted

    with patch(
        "src.functions.historical_line_item_scan.claim_pending_period_pairs",
        return_value=pairs,
    ), patch(
        "src.functions.historical_line_item_scan.run_historical_comparison",
        return_value=MagicMock(),
    ) as compare, patch(
        "src.functions.historical_line_item_scan.release_period_pair_claim",
    ) as release, patch(
        "src.functions.historical_line_item_scan.release_pending_period_pair_claims",
        create=True,
    ) as release_pending:
        stats = process_pending_periods(
            lambda: connection,
            batch_size=2,
            run_id="runtime-run",
            ledger_factory=_Ledger,
            work_budget=work_budget,
        )

    assert stats == RuntimeStats(selected_count=2, processed_count=1, failed_count=0, outbox_event_count=0)
    compare.assert_called_once()
    release_pending.assert_called_once_with(
        ANY,
        claim_token=ANY,
    )
    release.assert_not_called()


def test_process_pending_periods_keeps_inventory_gated_pair_data_pending(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    pair = HistoricalPeriodPair(
        period_pair_id="pair-1",
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior={},
        current={},
        inventory_required=True,
    )
    connection = _Connection(_Cursor([]))

    with patch(
        "src.functions.historical_line_item_scan.claim_pending_period_pairs",
        return_value=(pair,),
    ), patch(
        "src.functions.historical_line_item_scan.inventory_evidence_is_valid",
        return_value=False,
    ), patch(
        "src.functions.historical_line_item_scan.defer_period_pair_for_inventory",
    ) as defer, patch(
        "src.functions.historical_line_item_scan.run_historical_comparison",
    ) as compare:
        stats = process_pending_periods(
            lambda: connection,
            batch_size=10,
            run_id="runtime-run",
        )

    assert stats == RuntimeStats(selected_count=1, processed_count=0, failed_count=0, outbox_event_count=0)
    defer.assert_called_once()
    compare.assert_not_called()


def test_stage_request_worker_defers_live_snowflake_lock_without_blob_redelivery():
    request = HistoricalStageRequest(
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        request_version=3,
        attempt_count=2,
    )
    connection = _Connection(_Cursor([]))
    lease_renewal = MagicMock()

    with patch(
        "src.functions.historical_line_item_scan.reconcile_historical_stage_requests",
        return_value=1,
    ), patch(
        "src.functions.historical_line_item_scan.load_due_historical_stage_requests",
        return_value=(request,),
    ), patch(
        "src.functions.historical_line_item_scan.claim_historical_stage_request",
        return_value=True,
    ), patch(
        "src.functions.historical_line_item_scan.stage_historical_scope",
        side_effect=RuntimeError(
            "000625 (57014): Statement has locked table 'SA_HIST_RUN' in transaction "
            "123456 and this lock has not yet been released"
        ),
    ), patch(
        "src.functions.historical_line_item_scan.defer_historical_stage_request",
    ) as defer, patch(
        "src.functions.historical_line_item_scan.complete_historical_stage_request",
    ) as complete:
        stats = process_historical_stage_requests(
            lambda: connection,
            batch_size=10,
            run_id="stage-worker",
            lease_renewal=lease_renewal,
        )

    assert stats == StageRequestStats(
        reconciled_count=1,
        selected_count=1,
        processed_count=0,
        deferred_count=1,
    )
    assert defer.call_args.kwargs["error_code"] == "SNOWFLAKE_LOCK"
    assert defer.call_args.kwargs["retry_delay_seconds"] == 8
    complete.assert_not_called()
    lease_renewal.assert_called_once()


def test_stage_request_worker_completes_claimed_scope_under_renewable_lease():
    request = HistoricalStageRequest(
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        request_version=4,
        attempt_count=0,
    )
    connection = _Connection(_Cursor([]))
    lease_renewal = MagicMock()

    with patch(
        "src.functions.historical_line_item_scan.reconcile_historical_stage_requests",
        return_value=0,
    ), patch(
        "src.functions.historical_line_item_scan.load_due_historical_stage_requests",
        return_value=(request,),
    ), patch(
        "src.functions.historical_line_item_scan.claim_historical_stage_request",
        return_value=True,
    ), patch(
        "src.functions.historical_line_item_scan.stage_historical_scope",
        return_value=11,
    ) as stage, patch(
        "src.functions.historical_line_item_scan.complete_historical_stage_request",
    ) as complete, patch(
        "src.functions.historical_line_item_scan.defer_historical_stage_request",
    ) as defer:
        def connection_factory():
            return connection

        stats = process_historical_stage_requests(
            connection_factory,
            batch_size=10,
            run_id="stage-worker",
            lease_renewal=lease_renewal,
        )

    assert stats == StageRequestStats(
        reconciled_count=0,
        selected_count=1,
        processed_count=1,
        deferred_count=0,
    )
    assert callable(stage.call_args.kwargs["lease_renewal"])
    assert stage.call_args.kwargs["ledger_connection_factory"] is connection_factory
    complete.assert_called_once()
    defer.assert_not_called()
    lease_renewal.assert_called_once()


def test_stage_request_worker_continues_after_one_pair_without_completing_scope():
    request = HistoricalStageRequest(
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        request_version=4,
        attempt_count=0,
        next_period_pair_id="pair-1",
    )
    connection = _Connection(_Cursor([]))
    progress = MagicMock()
    progress.next_period_pair_id = "pair-2"

    with patch(
        "src.functions.historical_line_item_scan.reconcile_historical_stage_requests",
        return_value=0,
    ), patch(
        "src.functions.historical_line_item_scan.load_due_historical_stage_requests",
        return_value=(request,),
    ), patch(
        "src.functions.historical_line_item_scan.claim_historical_stage_request",
        return_value=True,
    ), patch(
        "src.functions.historical_line_item_scan.stage_historical_scope",
        return_value=progress,
    ) as stage, patch(
        "src.functions.historical_line_item_scan.continue_historical_stage_request",
        create=True,
    ) as continue_request, patch(
        "src.functions.historical_line_item_scan.complete_historical_stage_request",
    ) as complete:
        stats = process_historical_stage_requests(
            lambda: connection,
            batch_size=1,
            run_id="stage-worker",
            lease_renewal=MagicMock(),
        )

    assert stats == StageRequestStats(
        reconciled_count=0,
        selected_count=1,
        processed_count=0,
        deferred_count=0,
    )
    assert stage.call_args.kwargs["next_period_pair_id"] == "pair-1"
    continue_request.assert_called_once_with(
        ANY,
        request=request,
        owner_token=ANY,
        next_period_pair_id="pair-2",
    )
    complete.assert_not_called()


def test_stage_request_worker_maintains_claim_heartbeat_while_staging():
    request = HistoricalStageRequest(
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        request_version=4,
        attempt_count=0,
    )
    connection = _Connection(_Cursor([]))
    lease_renewal = MagicMock()
    heartbeat = MagicMock()

    with patch(
        "src.functions.historical_line_item_scan.reconcile_historical_stage_requests",
        return_value=0,
    ), patch(
        "src.functions.historical_line_item_scan.load_due_historical_stage_requests",
        return_value=(request,),
    ), patch(
        "src.functions.historical_line_item_scan.claim_historical_stage_request",
        return_value=True,
    ), patch(
        "src.functions.historical_line_item_scan.HistoricalStageRequestLeaseHeartbeat",
        return_value=heartbeat,
    ) as heartbeat_factory, patch(
        "src.functions.historical_line_item_scan.stage_historical_scope",
        return_value=11,
    ), patch(
        "src.functions.historical_line_item_scan.complete_historical_stage_request",
    ):
        process_historical_stage_requests(
            lambda: connection,
            batch_size=10,
            run_id="stage-worker",
            lease_renewal=lease_renewal,
        )

    heartbeat_factory.assert_called_once_with(
        ANY,
        request=request,
        owner_token=ANY,
        lease_seconds=300,
        heartbeat_seconds=150,
    )
    heartbeat.__enter__.assert_called_once()
    heartbeat.__exit__.assert_called_once()
    heartbeat.ensure_active.assert_called()


def test_stage_request_worker_keeps_global_lease_active_during_multi_pair_staging():
    request = HistoricalStageRequest(
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        request_version=4,
        attempt_count=0,
    )
    connection = _Connection(_Cursor([]))
    lease_renewal = MagicMock()
    heartbeat = MagicMock()

    def stage_scope(*_args, **kwargs):
        kwargs["lease_renewal"]()
        return 2

    with patch(
        "src.functions.historical_line_item_scan.reconcile_historical_stage_requests",
        return_value=0,
    ), patch(
        "src.functions.historical_line_item_scan.load_due_historical_stage_requests",
        return_value=(request,),
    ), patch(
        "src.functions.historical_line_item_scan.claim_historical_stage_request",
        return_value=True,
    ), patch(
        "src.functions.historical_line_item_scan.stage_historical_scope",
        side_effect=stage_scope,
    ), patch(
        "src.functions.historical_line_item_scan.HistoricalStageRequestLeaseHeartbeat",
        return_value=heartbeat,
    ), patch(
        "src.functions.historical_line_item_scan.complete_historical_stage_request",
    ):
        def connection_factory():
            return connection

        process_historical_stage_requests(
            connection_factory,
            batch_size=10,
            run_id="stage-worker",
            lease_renewal=lease_renewal,
        )

    assert lease_renewal.call_count == 2
    heartbeat.ensure_active.call_count >= 2


def test_stage_request_worker_skips_a_request_that_lost_ownership():
    request = HistoricalStageRequest(
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        request_version=4,
        attempt_count=0,
    )
    connection = _Connection(_Cursor([]))
    lease_renewal = MagicMock()
    heartbeat = MagicMock()
    heartbeat.ensure_active.side_effect = HistoricalStageRequestOwnershipLost(
        "historical stage request lease renewal lost ownership"
    )

    with patch(
        "src.functions.historical_line_item_scan.reconcile_historical_stage_requests",
        return_value=0,
    ), patch(
        "src.functions.historical_line_item_scan.load_due_historical_stage_requests",
        return_value=(request,),
    ), patch(
        "src.functions.historical_line_item_scan.claim_historical_stage_request",
        return_value=True,
    ), patch(
        "src.functions.historical_line_item_scan.HistoricalStageRequestLeaseHeartbeat",
        return_value=heartbeat,
    ), patch(
        "src.functions.historical_line_item_scan.stage_historical_scope",
    ) as stage, patch(
        "src.functions.historical_line_item_scan.defer_historical_stage_request",
    ) as defer, patch(
        "src.functions.historical_line_item_scan.complete_historical_stage_request",
    ) as complete:
        stats = process_historical_stage_requests(
            lambda: connection,
            batch_size=10,
            run_id="stage-worker",
            lease_renewal=lease_renewal,
        )

    assert stats == StageRequestStats(
        reconciled_count=0,
        selected_count=1,
        processed_count=0,
        deferred_count=0,
    )
    stage.assert_not_called()
    defer.assert_not_called()
    complete.assert_not_called()


@pytest.mark.parametrize(
    ("stage_error", "completion_error", "deferral_error"),
    (
        (
            None,
            HistoricalStageRequestOwnershipLost(
                "historical stage request completion lost ownership"
            ),
            None,
        ),
        (
            RuntimeError("bounded statement timeout"),
            None,
            HistoricalStageRequestOwnershipLost(
                "historical stage request deferral lost ownership"
            ),
        ),
    ),
)
def test_stage_request_worker_skips_completion_or_deferral_after_ownership_loss(
    stage_error,
    completion_error,
    deferral_error,
):
    request = HistoricalStageRequest(
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        request_version=4,
        attempt_count=0,
    )
    connection = _Connection(_Cursor([]))

    with patch(
        "src.functions.historical_line_item_scan.reconcile_historical_stage_requests",
        return_value=0,
    ), patch(
        "src.functions.historical_line_item_scan.load_due_historical_stage_requests",
        return_value=(request,),
    ), patch(
        "src.functions.historical_line_item_scan.claim_historical_stage_request",
        return_value=True,
    ), patch(
        "src.functions.historical_line_item_scan.HistoricalStageRequestLeaseHeartbeat",
        return_value=MagicMock(),
    ), patch(
        "src.functions.historical_line_item_scan.stage_historical_scope",
        side_effect=stage_error,
    ), patch(
        "src.functions.historical_line_item_scan.defer_historical_stage_request",
        side_effect=deferral_error,
    ), patch(
        "src.functions.historical_line_item_scan.complete_historical_stage_request",
        side_effect=completion_error,
    ):
        stats = process_historical_stage_requests(
            lambda: connection,
            batch_size=10,
            run_id="stage-worker",
            lease_renewal=MagicMock(),
        )

    assert stats == StageRequestStats(
        reconciled_count=0,
        selected_count=1,
        processed_count=0,
        deferred_count=0,
    )


def test_scan_main_fails_closed_when_historical_feature_is_disabled(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "false")

    with patch("src.functions.historical_line_item_scan.get_snowflake_connection") as get_connection:
        main(None)

    get_connection.assert_not_called()


def test_scan_main_invokes_feature_gated_runtime_batch(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")
    monkeypatch.setenv("SA_HIST_SCAN_BATCH_SIZE", "7")
    monkeypatch.setenv("SA_HIST_STAGE_PAIRS_PER_RUN", "4")
    stats = RuntimeStats(selected_count=2, processed_count=2, failed_count=0, outbox_event_count=1)
    stage_stats = StageRequestStats(
        reconciled_count=1,
        selected_count=1,
        processed_count=1,
        deferred_count=0,
    )
    lease = MagicMock()
    coordinator = MagicMock()
    coordinator.try_acquire.return_value = lease

    with patch(
        "src.functions.historical_line_item_scan.HistoricalWriteCoordinator.from_environment",
        return_value=coordinator,
    ), patch(
        "src.functions.historical_line_item_scan.process_historical_stage_requests",
        return_value=stage_stats,
    ) as stage, patch(
        "src.functions.historical_line_item_scan.process_pending_periods",
        return_value=stats,
    ) as process:
        main(None)

    coordinator.try_acquire.assert_called_once()
    assert stage.call_args.kwargs["batch_size"] == 10
    assert stage.call_args.kwargs["pairs_per_request"] == 4
    assert stage.call_args.kwargs["lease_renewal"] is lease.renew
    assert process.call_args.kwargs["batch_size"] == 7
    assert process.call_args.kwargs["run_id"]
    assert process.call_args.kwargs["lease_renewal"] is lease.renew
    lease.release.assert_called_once()


def test_scan_main_configures_disconnect_safe_sessions_and_shared_work_budget(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")
    monkeypatch.setenv("SA_HIST_STATEMENT_TIMEOUT_SECONDS", "900")
    monkeypatch.setenv("SA_HIST_LOCK_TIMEOUT_SECONDS", "60")
    stats = RuntimeStats(selected_count=0, processed_count=0, failed_count=0, outbox_event_count=0)
    stage_stats = StageRequestStats(
        reconciled_count=0,
        selected_count=0,
        processed_count=0,
        deferred_count=0,
    )
    lease = MagicMock()
    coordinator = MagicMock()
    coordinator.try_acquire.return_value = lease
    connection = MagicMock()
    work_budgets = []

    def stage(connection_factory, **kwargs):
        work_budgets.append(kwargs["work_budget"])
        connection_factory()
        return stage_stats

    def process(connection_factory, **kwargs):
        work_budgets.append(kwargs["work_budget"])
        connection_factory()
        return stats

    with patch(
        "src.functions.historical_line_item_scan.HistoricalWriteCoordinator.from_environment",
        return_value=coordinator,
    ), patch(
        "src.functions.historical_line_item_scan.process_historical_stage_requests",
        side_effect=stage,
    ), patch(
        "src.functions.historical_line_item_scan.process_pending_periods",
        side_effect=process,
    ), patch(
        "src.functions.historical_line_item_scan.get_snowflake_connection",
        return_value=connection,
    ) as get_connection:
        main(None)

    assert len(work_budgets) == 2
    assert work_budgets[0] is work_budgets[1]
    assert get_connection.call_args_list == [
        call(
            session_parameters={
                "STATEMENT_TIMEOUT_IN_SECONDS": 300,
                "LOCK_TIMEOUT": 60,
                "ABORT_DETACHED_QUERY": True,
            }
        ),
        call(
            session_parameters={
                "STATEMENT_TIMEOUT_IN_SECONDS": 300,
                "LOCK_TIMEOUT": 60,
                "ABORT_DETACHED_QUERY": True,
            }
        ),
    ]


@pytest.mark.parametrize(
    (
        "configured_statement_timeout",
        "configured_lock_timeout",
        "expected_statement_timeout",
        "expected_lock_timeout",
    ),
    (
        ("900", "60", 300, 60),
        ("300", "900", 300, 300),
        ("1800", "1200", 300, 300),
    ),
)
def test_scan_main_bounds_snowflake_statements_for_historical_workers(
    monkeypatch,
    configured_statement_timeout,
    configured_lock_timeout,
    expected_statement_timeout,
    expected_lock_timeout,
):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")
    monkeypatch.setenv("SA_HIST_STATEMENT_TIMEOUT_SECONDS", configured_statement_timeout)
    monkeypatch.setenv("SA_HIST_LOCK_TIMEOUT_SECONDS", configured_lock_timeout)
    stats = RuntimeStats(selected_count=0, processed_count=0, failed_count=0, outbox_event_count=0)
    stage_stats = StageRequestStats(
        reconciled_count=0,
        selected_count=0,
        processed_count=0,
        deferred_count=0,
    )
    lease = MagicMock()
    coordinator = MagicMock()
    coordinator.try_acquire.return_value = lease
    connection = MagicMock()

    def stage(connection_factory, **_kwargs):
        connection_factory()
        return stage_stats

    def process(connection_factory, **_kwargs):
        connection_factory()
        return stats

    with patch(
        "src.functions.historical_line_item_scan.HistoricalWriteCoordinator.from_environment",
        return_value=coordinator,
    ), patch(
        "src.functions.historical_line_item_scan.process_historical_stage_requests",
        side_effect=stage,
    ), patch(
        "src.functions.historical_line_item_scan.process_pending_periods",
        side_effect=process,
    ), patch(
        "src.functions.historical_line_item_scan.get_snowflake_connection",
        return_value=connection,
    ) as get_connection:
        main(None)

    assert get_connection.call_args_list == [
        call(
            session_parameters={
                "STATEMENT_TIMEOUT_IN_SECONDS": expected_statement_timeout,
                "LOCK_TIMEOUT": expected_lock_timeout,
                "ABORT_DETACHED_QUERY": True,
            }
        ),
        call(
            session_parameters={
                "STATEMENT_TIMEOUT_IN_SECONDS": expected_statement_timeout,
                "LOCK_TIMEOUT": expected_lock_timeout,
                "ABORT_DETACHED_QUERY": True,
            }
        ),
    ]


def test_scan_main_defers_all_historical_writes_when_global_lease_is_held(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")

    coordinator = MagicMock()
    coordinator.try_acquire.return_value = None
    stage_requests = MagicMock()
    pending_pairs = MagicMock()

    class _Coordinator:
        @classmethod
        def from_environment(cls):
            return coordinator

    monkeypatch.setattr(
        "src.functions.historical_line_item_scan.HistoricalWriteCoordinator",
        _Coordinator,
        raising=False,
    )
    monkeypatch.setattr(
        "src.functions.historical_line_item_scan.process_historical_stage_requests",
        stage_requests,
        raising=False,
    )
    monkeypatch.setattr(
        "src.functions.historical_line_item_scan.process_pending_periods",
        pending_pairs,
    )

    main(None)

    coordinator.try_acquire.assert_called_once()
    stage_requests.assert_not_called()
    pending_pairs.assert_not_called()
