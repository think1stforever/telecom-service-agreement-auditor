import time
from unittest.mock import MagicMock, patch

from azure.core.exceptions import HttpResponseError
import pytest

from src.functions import historical_stage_queue
from src.functions.historical_stage_queue import (
    HistoricalStageRequest,
    HistoricalStageRequestLeaseHeartbeat,
    HistoricalWriteLease,
    HistoricalWriteCoordinator,
    claim_historical_stage_request,
    complete_historical_stage_request,
    defer_historical_stage_request,
    enqueue_historical_stage_request,
    load_due_historical_stage_requests,
    renew_historical_stage_request,
)


class _Connection:
    def __init__(self, cursor):
        self.cursor_instance = cursor
        self.closed = False
        self.committed = False

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.committed = True

    def close(self):
        self.closed = True


def test_historical_write_coordinator_creates_and_renews_finite_blob_lease():
    blob_client = MagicMock()
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    lease_client = MagicMock()

    with patch(
        "src.functions.historical_stage_queue.BlobLeaseClient",
        return_value=lease_client,
    ):
        lease = HistoricalWriteCoordinator(service_client, "sa-hist-coordination").try_acquire(
            "worker-token"
        )

    assert lease is not None
    blob_client.upload_blob.assert_called_once_with(b"", overwrite=False)
    lease_client.acquire.assert_called_once_with(lease_duration=60)
    lease.renew()
    lease.release()
    lease_client.renew.assert_called_once()
    lease_client.release.assert_called_once()


def test_historical_write_coordinator_defers_when_another_instance_holds_lease():
    blob_client = MagicMock()
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    error = HttpResponseError("lease held")
    error.status_code = 409
    lease_client = MagicMock()
    lease_client.acquire.side_effect = error

    with patch(
        "src.functions.historical_stage_queue.BlobLeaseClient",
        return_value=lease_client,
    ):
        lease = HistoricalWriteCoordinator(service_client, "sa-hist-coordination").try_acquire(
            "worker-token"
        )

    assert lease is None


def test_historical_write_coordinator_defers_when_lock_blob_is_already_leased():
    blob_client = MagicMock()
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    leased_blob_error = HttpResponseError("lease id missing")
    leased_blob_error.status_code = 412
    blob_client.upload_blob.side_effect = leased_blob_error
    acquire_error = HttpResponseError("lease held")
    acquire_error.status_code = 409
    lease_client = MagicMock()
    lease_client.acquire.side_effect = acquire_error

    with patch(
        "src.functions.historical_stage_queue.BlobLeaseClient",
        return_value=lease_client,
    ):
        lease = HistoricalWriteCoordinator(service_client, "sa-hist-coordination").try_acquire(
            "worker-token"
        )

    assert lease is None
    lease_client.acquire.assert_called_once_with(lease_duration=60)


def test_historical_write_lease_heartbeats_until_it_is_released():
    lease_client = MagicMock()
    lease = HistoricalWriteLease(lease_client, heartbeat_seconds=0.01)

    lease.start_heartbeat()
    time.sleep(0.05)
    lease.release()

    assert lease_client.renew.call_count >= 1
    lease_client.release.assert_called_once()


def test_historical_write_lease_stops_work_after_heartbeat_failure():
    lease_client = MagicMock()
    lease_client.renew.side_effect = RuntimeError("lease unavailable")
    lease = HistoricalWriteLease(lease_client, heartbeat_seconds=0.01)

    lease.start_heartbeat()
    time.sleep(0.05)

    with pytest.raises(RuntimeError, match="renewal failed"):
        lease.ensure_active()


def test_historical_write_lease_releases_after_heartbeat_failure():
    lease_client = MagicMock()
    lease_client.renew.side_effect = RuntimeError("lease unavailable")
    lease = HistoricalWriteLease(lease_client, heartbeat_seconds=0.01)

    lease.start_heartbeat()
    time.sleep(0.05)

    with pytest.raises(RuntimeError, match="renewal failed"):
        lease.release()

    lease_client.release.assert_called_once()


def test_stage_request_lease_heartbeats_during_long_staging():
    request = HistoricalStageRequest("account-a", "vendor-a", 7, 1)

    with patch(
        "src.functions.historical_stage_queue.renew_historical_stage_request"
    ) as renew_request:
        heartbeat = HistoricalStageRequestLeaseHeartbeat(
            lambda: MagicMock(),
            request=request,
            owner_token="worker-token",
            lease_seconds=300,
            heartbeat_seconds=0.01,
        )
        heartbeat.start()
        time.sleep(0.05)
        heartbeat.stop()

    assert renew_request.call_count >= 1
    assert renew_request.call_args.kwargs == {
        "request": request,
        "owner_token": "worker-token",
        "lease_seconds": 300,
    }


def test_stage_request_lease_stop_bounds_wait_for_stalled_renewal():
    request = HistoricalStageRequest("account-a", "vendor-a", 7, 1)
    heartbeat = HistoricalStageRequestLeaseHeartbeat(
        lambda: MagicMock(),
        request=request,
        owner_token="worker-token",
        lease_seconds=300,
        heartbeat_seconds=150,
    )
    heartbeat_thread = MagicMock()
    heartbeat._heartbeat_thread = heartbeat_thread

    heartbeat.stop()

    heartbeat_thread.join.assert_called_once_with(timeout=1)


def test_load_due_stage_requests_normalizes_mapping_row_keys():
    cursor = MagicMock()
    cursor.fetchall.return_value = [
        {
            "account_scope_key": "account-a",
            "vendor_scope_key": "vendor-a",
            "request_version": 2,
            "attempt_count": 1,
            "next_period_pair_id": "pair-2",
        }
    ]
    connection = _Connection(cursor)

    requests = load_due_historical_stage_requests(lambda: connection, limit=10)

    assert requests == (HistoricalStageRequest("account-a", "vendor-a", 2, 1, "pair-2"),)
    assert connection.closed is True


def test_stage_request_sql_preserves_newer_enqueue_version_while_worker_completes():
    cursor = MagicMock()
    enqueue_historical_stage_request(
        cursor,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )
    enqueue_sql, enqueue_params = cursor.execute.call_args.args
    assert "REQUEST_VERSION = target.REQUEST_VERSION + 1" in enqueue_sql
    assert "NEXT_PERIOD_PAIR_ID = NULL" in enqueue_sql
    assert enqueue_params == ("account-a", "vendor-a")

    request = HistoricalStageRequest("account-a", "vendor-a", 7, 1)
    connection = _Connection(cursor)
    complete_historical_stage_request(
        lambda: connection,
        request=request,
        owner_token="worker-token",
    )
    completion_sql, completion_params = cursor.execute.call_args.args
    assert "REQUEST_VERSION = %s" in completion_sql
    assert "NEXT_PERIOD_PAIR_ID = NULL" in completion_sql
    assert "LEASE_OWNER = %s" in completion_sql
    assert completion_params == (7, "account-a", "vendor-a", 7, "worker-token")


def test_stage_request_continuation_releases_owned_request_without_counting_a_retry():
    cursor = MagicMock()
    cursor.rowcount = 1
    connection = _Connection(cursor)
    request = HistoricalStageRequest("account-a", "vendor-a", 7, 1)

    historical_stage_queue.continue_historical_stage_request(
        lambda: connection,
        request=request,
        owner_token="worker-token",
        next_period_pair_id="pair-2",
    )

    continuation_sql, continuation_params = cursor.execute.call_args.args
    assert "STATE = 'PENDING'" in continuation_sql
    assert "NEXT_PERIOD_PAIR_ID = %s" in continuation_sql
    assert "ATTEMPT_COUNT = ATTEMPT_COUNT + 1" not in continuation_sql
    assert "AND LEASE_OWNER = %s" in continuation_sql
    assert continuation_params == ("pair-2", "account-a", "vendor-a", 7, "worker-token")
    assert connection.committed is True
    assert connection.closed is True


def test_renew_stage_request_extends_only_its_current_owner_lease():
    cursor = MagicMock()
    cursor.rowcount = 1
    connection = _Connection(cursor)
    request = HistoricalStageRequest("account-a", "vendor-a", 7, 1)

    renew_historical_stage_request(
        lambda: connection,
        request=request,
        owner_token="worker-token",
        lease_seconds=300,
    )

    renewal_sql, renewal_params = cursor.execute.call_args.args
    assert "LEASE_EXPIRES_AT = DATEADD('second', %s, CURRENT_TIMESTAMP())" in renewal_sql
    assert "AND LEASE_OWNER = %s" in renewal_sql
    assert renewal_params == (300, "account-a", "vendor-a", 7, "worker-token")
    assert connection.committed is True


@pytest.mark.parametrize(
    ("transition", "kwargs"),
    (
        (
            complete_historical_stage_request,
            {},
        ),
        (
            defer_historical_stage_request,
            {
                "retry_delay_seconds": 2,
                "error_code": "PROGRAMMINGERROR",
                "error_message": "bounded statement timeout",
            },
        ),
    ),
)
def test_stage_request_transition_rejects_lost_ownership(transition, kwargs):
    cursor = MagicMock()
    cursor.rowcount = 0
    connection = _Connection(cursor)
    request = HistoricalStageRequest("account-a", "vendor-a", 7, 1)

    with pytest.raises(RuntimeError, match="lost ownership"):
        transition(
            lambda: connection,
            request=request,
            owner_token="worker-token",
            **kwargs,
        )

    assert connection.closed is True


def test_claim_stage_request_recovers_expired_processing_lease():
    cursor = MagicMock()
    cursor.rowcount = 1
    connection = _Connection(cursor)
    request = HistoricalStageRequest("account-a", "vendor-a", 2, 1)

    claimed = claim_historical_stage_request(
        lambda: connection,
        request=request,
        owner_token="worker-token",
        lease_seconds=300,
    )

    claim_sql, claim_params = cursor.execute.call_args.args
    assert claimed is True
    assert "STATE = 'PROCESSING'" in claim_sql
    assert "LEASE_EXPIRES_AT < CURRENT_TIMESTAMP()" in claim_sql
    assert claim_params == (
        "worker-token",
        300,
        "account-a",
        "vendor-a",
        2,
    )


def test_claim_stage_request_rejects_a_stale_request_version():
    cursor = MagicMock()
    cursor.rowcount = 0
    connection = _Connection(cursor)
    request = HistoricalStageRequest("account-a", "vendor-a", 2, 1)

    claimed = claim_historical_stage_request(
        lambda: connection,
        request=request,
        owner_token="worker-token",
        lease_seconds=300,
    )

    assert claimed is False
    assert "AND REQUEST_VERSION = %s" in cursor.execute.call_args.args[0]
