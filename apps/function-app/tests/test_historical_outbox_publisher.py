from unittest.mock import MagicMock

from src.functions import historical_outbox_publisher


def test_outbox_timer_skips_when_gate_is_not_explicitly_enabled(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_OUTBOX_ENABLED", "false")
    monkeypatch.setenv("ANOMALY_EVENT_HUB_CONNECTION", "Endpoint=sb://example/")
    monkeypatch.setenv("ANOMALY_EVENT_HUB_NAME", "sa-anomalies")
    get_connection = MagicMock()
    monkeypatch.setattr(historical_outbox_publisher, "get_snowflake_connection", get_connection)

    historical_outbox_publisher.main(MagicMock())

    get_connection.assert_not_called()


def test_outbox_timer_runs_when_gate_is_explicitly_enabled(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_OUTBOX_ENABLED", "true")
    monkeypatch.setenv("ANOMALY_EVENT_HUB_CONNECTION", "Endpoint=sb://example/")
    monkeypatch.setenv("ANOMALY_EVENT_HUB_NAME", "sa-anomalies")
    connection = MagicMock()
    publish = MagicMock(return_value=historical_outbox_publisher.PublisherStats(0, 0, 0, 0))
    monkeypatch.setattr(historical_outbox_publisher, "get_snowflake_connection", MagicMock(return_value=connection))
    monkeypatch.setattr(historical_outbox_publisher, "publish_pending_outbox", publish)

    historical_outbox_publisher.main(MagicMock())

    publish.assert_called_once()
    connection.close.assert_called_once()


class _Cursor:
    description = (
        ("EVENT_ID",),
        ("IDEMPOTENCY_KEY",),
        ("PAYLOAD",),
        ("ATTEMPT_COUNT",),
    )

    def __init__(
        self,
        rows,
        claim_rowcounts=None,
        published_rowcounts=None,
        clear_description_on_update=False,
    ):
        self.rows = rows
        self.calls = []
        self.closed = False
        self.description = type(self).description
        self.rowcount = 1
        self.claim_rowcounts = iter(claim_rowcounts or ())
        self.published_rowcounts = iter(published_rowcounts or ())
        self.clear_description_on_update = clear_description_on_update

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        if "SET STATE = 'SENDING'" in sql:
            self.rowcount = next(self.claim_rowcounts, 1)
        if "SET STATE = 'PUBLISHED'" in sql:
            self.rowcount = next(self.published_rowcounts, 1)
        if self.clear_description_on_update and sql.lstrip().startswith("UPDATE"):
            self.description = ()

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class _Connection:
    def __init__(self, cursor):
        self.cursor_instance = cursor
        self.closed = False
        self.commits = 0

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


def test_publisher_claims_and_publishes_pending_public_payloads():
    cursor = _Cursor(
        [
            {
                "EVENT_ID": "event-1",
                "IDEMPOTENCY_KEY": "key-1",
                "PAYLOAD": {"tags": ["sa_historical_anomaly_v1"], "finding_id": "finding-1"},
                "ATTEMPT_COUNT": 0,
            }
        ]
    )
    connection = _Connection(cursor)
    sent = []

    stats = historical_outbox_publisher.publish_pending_outbox(
        connection,
        sent.append,
        limit=10,
    )

    assert stats.selected_count == 1
    assert stats.published_count == 1
    assert stats.retry_count == 0
    assert sent == [{"tags": ["sa_historical_anomaly_v1"], "finding_id": "finding-1"}]
    assert any("STATE = 'SENDING'" in sql for sql, _ in cursor.calls)
    assert any("STATE = 'PUBLISHED'" in sql for sql, _ in cursor.calls)
    assert connection.commits == 1
    assert cursor.closed is True


def test_publisher_retries_failed_send_without_losing_the_outbox_row():
    cursor = _Cursor(
        [
            {
                "EVENT_ID": "event-2",
                "IDEMPOTENCY_KEY": "key-2",
                "PAYLOAD": {"finding_id": "finding-2"},
                "ATTEMPT_COUNT": 1,
            }
        ]
    )
    connection = _Connection(cursor)

    def fail(_payload):
        raise RuntimeError("event hub unavailable")

    stats = historical_outbox_publisher.publish_pending_outbox(
        connection,
        fail,
        limit=10,
        max_attempts=3,
    )

    assert stats.selected_count == 1
    assert stats.published_count == 0
    assert stats.retry_count == 1
    assert stats.dlq_count == 0
    assert any(params[0] == "RETRY" for sql, params in cursor.calls if "SET STATE = %s" in sql)


def test_publisher_moves_exhausted_attempts_to_dlq_state():
    cursor = _Cursor(
        [
            {
                "EVENT_ID": "event-3",
                "IDEMPOTENCY_KEY": "key-3",
                "PAYLOAD": {"finding_id": "finding-3"},
                "ATTEMPT_COUNT": 2,
            }
        ]
    )
    connection = _Connection(cursor)

    stats = historical_outbox_publisher.publish_pending_outbox(
        connection,
        MagicMock(side_effect=RuntimeError("permanent failure")),
        limit=10,
        max_attempts=3,
    )

    assert stats.dlq_count == 1
    assert any(params[0] == "DLQ" for sql, params in cursor.calls if "SET STATE = %s" in sql)


def test_publisher_skips_event_when_claim_was_lost_to_another_instance():
    cursor = _Cursor(
        [
            {
                "EVENT_ID": "event-race",
                "IDEMPOTENCY_KEY": "key-race",
                "PAYLOAD": {"finding_id": "finding-race"},
                "ATTEMPT_COUNT": 0,
            }
        ],
        claim_rowcounts=[0],
    )
    connection = _Connection(cursor)
    sent = []

    stats = historical_outbox_publisher.publish_pending_outbox(connection, sent.append)

    assert stats.selected_count == 1
    assert stats.published_count == 0
    assert stats.retry_count == 0
    assert stats.dlq_count == 0
    assert sent == []
    assert not any("STATE = 'PUBLISHED'" in sql for sql, _ in cursor.calls)


def test_publisher_reclaims_expired_sending_rows_with_a_lease_token():
    cursor = _Cursor(
        [
            {
                "EVENT_ID": "event-stale",
                "IDEMPOTENCY_KEY": "key-stale",
                "PAYLOAD": {"finding_id": "finding-stale"},
                "ATTEMPT_COUNT": 1,
                "STATE": "SENDING",
            }
        ]
    )
    connection = _Connection(cursor)
    sent = []

    stats = historical_outbox_publisher.publish_pending_outbox(connection, sent.append)

    assert stats.published_count == 1
    claim_sql, claim_params = next(
        (sql, params) for sql, params in cursor.calls if "SET STATE = 'SENDING'" in sql
    )
    assert "CLAIM_LEASE_UNTIL" in claim_sql
    assert "STATE = 'SENDING'" in claim_sql
    assert "CLAIM_TOKEN" in claim_sql
    assert len(claim_params) == 3
    assert claim_params[0]
    assert claim_params[2] == "event-stale"
    assert "CLAIM_LEASE_UNTIL IS NULL" in claim_sql
    published_sql, _ = next(
        (sql, params) for sql, params in cursor.calls if "SET STATE = 'PUBLISHED'" in sql
    )
    assert "CLAIM_TOKEN" in published_sql


def test_outbox_selection_reclaims_sending_rows_without_a_lease():
    assert "STATE = 'SENDING'" in historical_outbox_publisher.HISTORICAL_OUTBOX_QUERY
    assert "CLAIM_LEASE_UNTIL IS NULL" in historical_outbox_publisher.HISTORICAL_OUTBOX_QUERY


def test_publisher_does_not_count_a_lost_publish_claim():
    cursor = _Cursor(
        [
            {
                "EVENT_ID": "event-publish-race",
                "IDEMPOTENCY_KEY": "key-publish-race",
                "PAYLOAD": {"finding_id": "finding-publish-race"},
                "ATTEMPT_COUNT": 0,
            }
        ],
        published_rowcounts=[0],
    )
    connection = _Connection(cursor)

    stats = historical_outbox_publisher.publish_pending_outbox(connection, lambda _payload: None)

    assert stats.published_count == 0


def test_publisher_preserves_select_columns_across_update_statements():
    cursor = _Cursor(
        [
            ("event-tuple-1", "key-tuple-1", {"finding_id": "finding-1"}, 0),
            ("event-tuple-2", "key-tuple-2", {"finding_id": "finding-2"}, 0),
        ],
        clear_description_on_update=True,
    )
    connection = _Connection(cursor)
    sent = []

    stats = historical_outbox_publisher.publish_pending_outbox(connection, sent.append)

    assert stats.selected_count == 2
    assert stats.published_count == 2
    assert sent == [{"finding_id": "finding-1"}, {"finding_id": "finding-2"}]
