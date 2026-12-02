"""Durable request state and distributed coordination for historical staging."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from azure.core.exceptions import HttpResponseError, ResourceExistsError
from azure.storage.blob import BlobLeaseClient

from src.shared import get_blob_service_client, require_env

_COORDINATION_BLOB_NAME = "historical-write.lock"
_DEFAULT_LEASE_SECONDS = 60
_DEFAULT_HEARTBEAT_SECONDS = 20

HISTORICAL_STAGE_REQUEST_MERGE = """
MERGE INTO SA_HIST_STAGE_REQUEST AS target
USING (
    SELECT %s AS account_scope_key, %s AS vendor_scope_key
) AS source
ON target.ACCOUNT_SCOPE_KEY = source.account_scope_key
   AND target.VENDOR_SCOPE_KEY = source.vendor_scope_key
WHEN MATCHED THEN UPDATE SET
    STATE = 'PENDING',
    REQUEST_VERSION = target.REQUEST_VERSION + 1,
    NEXT_PERIOD_PAIR_ID = NULL,
    NEXT_ATTEMPT_AT = CURRENT_TIMESTAMP(),
    LEASE_OWNER = NULL,
    LEASE_EXPIRES_AT = NULL,
    LAST_ERROR_CODE = NULL,
    LAST_ERROR_MESSAGE = NULL,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
    ACCOUNT_SCOPE_KEY,
    VENDOR_SCOPE_KEY,
    STATE,
    REQUEST_VERSION,
    ATTEMPT_COUNT,
    NEXT_ATTEMPT_AT,
    CREATED_AT,
    UPDATED_AT
) VALUES (
    source.account_scope_key,
    source.vendor_scope_key,
    'PENDING',
    1,
    0,
    CURRENT_TIMESTAMP(),
    CURRENT_TIMESTAMP(),
    CURRENT_TIMESTAMP()
)
"""

RECONCILE_HISTORICAL_STAGE_REQUESTS = """
MERGE INTO SA_HIST_STAGE_REQUEST AS target
USING (
    SELECT ACCOUNT_SCOPE_KEY, LOWER(TRIM(VENDOR_ID)) AS VENDOR_SCOPE_KEY
    FROM INVOICES_REF
    WHERE ACCOUNT_SCOPE_KEY IS NOT NULL
      AND TRIM(ACCOUNT_SCOPE_KEY) <> ''
      AND VENDOR_ID IS NOT NULL
      AND TRIM(VENDOR_ID) <> ''
    GROUP BY ACCOUNT_SCOPE_KEY, LOWER(TRIM(VENDOR_ID))
) AS source
ON target.ACCOUNT_SCOPE_KEY = source.ACCOUNT_SCOPE_KEY
   AND target.VENDOR_SCOPE_KEY = source.VENDOR_SCOPE_KEY
WHEN NOT MATCHED THEN INSERT (
    ACCOUNT_SCOPE_KEY,
    VENDOR_SCOPE_KEY,
    STATE,
    REQUEST_VERSION,
    ATTEMPT_COUNT,
    NEXT_ATTEMPT_AT,
    CREATED_AT,
    UPDATED_AT
) VALUES (
    source.ACCOUNT_SCOPE_KEY,
    source.VENDOR_SCOPE_KEY,
    'PENDING',
    1,
    0,
    CURRENT_TIMESTAMP(),
    CURRENT_TIMESTAMP(),
    CURRENT_TIMESTAMP()
)
"""

LOAD_DUE_HISTORICAL_STAGE_REQUESTS = """
SELECT ACCOUNT_SCOPE_KEY, VENDOR_SCOPE_KEY, STATE, REQUEST_VERSION, ATTEMPT_COUNT, NEXT_PERIOD_PAIR_ID
FROM SA_HIST_STAGE_REQUEST
WHERE (
        STATE IN ('PENDING', 'RETRY')
    AND (NEXT_ATTEMPT_AT IS NULL OR NEXT_ATTEMPT_AT <= CURRENT_TIMESTAMP())
)
OR (
        STATE = 'PROCESSING'
    AND (LEASE_EXPIRES_AT IS NULL OR LEASE_EXPIRES_AT < CURRENT_TIMESTAMP())
)
ORDER BY COALESCE(NEXT_ATTEMPT_AT, CREATED_AT), ACCOUNT_SCOPE_KEY, VENDOR_SCOPE_KEY
LIMIT %s
"""

CLAIM_HISTORICAL_STAGE_REQUEST = """
UPDATE SA_HIST_STAGE_REQUEST
SET STATE = 'PROCESSING',
    LEASE_OWNER = %s,
    LEASE_EXPIRES_AT = DATEADD('second', %s, CURRENT_TIMESTAMP()),
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE ACCOUNT_SCOPE_KEY = %s
  AND VENDOR_SCOPE_KEY = %s
  AND REQUEST_VERSION = %s
  AND (
        (
            STATE IN ('PENDING', 'RETRY')
        AND (NEXT_ATTEMPT_AT IS NULL OR NEXT_ATTEMPT_AT <= CURRENT_TIMESTAMP())
        )
        OR (
            STATE = 'PROCESSING'
        AND (LEASE_EXPIRES_AT IS NULL OR LEASE_EXPIRES_AT < CURRENT_TIMESTAMP())
        )
  )
"""

RENEW_HISTORICAL_STAGE_REQUEST = """
UPDATE SA_HIST_STAGE_REQUEST
SET LEASE_EXPIRES_AT = DATEADD('second', %s, CURRENT_TIMESTAMP()),
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE ACCOUNT_SCOPE_KEY = %s
  AND VENDOR_SCOPE_KEY = %s
  AND REQUEST_VERSION = %s
  AND STATE = 'PROCESSING'
  AND LEASE_OWNER = %s
"""

COMPLETE_HISTORICAL_STAGE_REQUEST = """
UPDATE SA_HIST_STAGE_REQUEST
SET STATE = 'COMPLETE',
    LAST_COMPLETED_VERSION = %s,
    NEXT_PERIOD_PAIR_ID = NULL,
    LEASE_OWNER = NULL,
    LEASE_EXPIRES_AT = NULL,
    LAST_ERROR_CODE = NULL,
    LAST_ERROR_MESSAGE = NULL,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE ACCOUNT_SCOPE_KEY = %s
  AND VENDOR_SCOPE_KEY = %s
  AND REQUEST_VERSION = %s
  AND STATE = 'PROCESSING'
  AND LEASE_OWNER = %s
"""

CONTINUE_HISTORICAL_STAGE_REQUEST = """
UPDATE SA_HIST_STAGE_REQUEST
SET STATE = 'PENDING',
    NEXT_PERIOD_PAIR_ID = %s,
    NEXT_ATTEMPT_AT = CURRENT_TIMESTAMP(),
    LEASE_OWNER = NULL,
    LEASE_EXPIRES_AT = NULL,
    LAST_ERROR_CODE = NULL,
    LAST_ERROR_MESSAGE = NULL,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE ACCOUNT_SCOPE_KEY = %s
  AND VENDOR_SCOPE_KEY = %s
  AND REQUEST_VERSION = %s
  AND STATE = 'PROCESSING'
  AND LEASE_OWNER = %s
"""

DEFER_HISTORICAL_STAGE_REQUEST = """
UPDATE SA_HIST_STAGE_REQUEST
SET STATE = 'RETRY',
    ATTEMPT_COUNT = ATTEMPT_COUNT + 1,
    NEXT_ATTEMPT_AT = DATEADD('second', %s, CURRENT_TIMESTAMP()),
    LEASE_OWNER = NULL,
    LEASE_EXPIRES_AT = NULL,
    LAST_ERROR_CODE = %s,
    LAST_ERROR_MESSAGE = %s,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE ACCOUNT_SCOPE_KEY = %s
  AND VENDOR_SCOPE_KEY = %s
  AND REQUEST_VERSION = %s
  AND STATE = 'PROCESSING'
  AND LEASE_OWNER = %s
"""


@dataclass(frozen=True)
class HistoricalStageRequest:
    account_scope_key: str
    vendor_scope_key: str
    request_version: int
    attempt_count: int
    next_period_pair_id: str | None = None


@dataclass
class HistoricalWriteLease:
    """Finite Blob lease that can be renewed between historical writes."""

    lease_client: Any
    heartbeat_seconds: int = _DEFAULT_HEARTBEAT_SECONDS

    def __post_init__(self) -> None:
        self._stop_event = threading.Event()
        self._renewal_error: Exception | None = None
        self._error_lock = threading.Lock()
        self._heartbeat_thread: threading.Thread | None = None

    def start_heartbeat(self) -> None:
        if self._heartbeat_thread is not None:
            return
        self._heartbeat_thread = threading.Thread(
            target=self._run_heartbeat,
            name="historical-write-lease",
            daemon=True,
        )
        self._heartbeat_thread.start()

    def _run_heartbeat(self) -> None:
        while not self._stop_event.wait(self.heartbeat_seconds):
            try:
                self.lease_client.renew()
            except Exception as exc:
                with self._error_lock:
                    self._renewal_error = exc
                self._stop_event.set()
                return

    def ensure_active(self) -> None:
        with self._error_lock:
            renewal_error = self._renewal_error
        if renewal_error is not None:
            raise RuntimeError("historical write lease renewal failed") from renewal_error

    def renew(self) -> None:
        self.ensure_active()
        self.lease_client.renew()

    def release(self) -> None:
        self._stop_event.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join()
        self.lease_client.release()
        self.ensure_active()


class HistoricalWriteCoordinator:
    """Acquire a cross-instance lease before any historical ledger write."""

    def __init__(
        self,
        blob_service_client: Any,
        container_name: str,
        *,
        lease_seconds: int = _DEFAULT_LEASE_SECONDS,
    ) -> None:
        self._blob_service_client = blob_service_client
        self._container_name = container_name
        self._lease_seconds = max(15, min(60, int(lease_seconds)))

    @classmethod
    def from_environment(cls) -> "HistoricalWriteCoordinator":
        account_name = require_env("BLOB_ACCOUNT_NAME")
        container_name = require_env("SA_HIST_COORDINATION_CONTAINER")
        return cls(get_blob_service_client(account_name), container_name)

    def try_acquire(self, owner_token: str) -> HistoricalWriteLease | None:
        blob_client = self._blob_service_client.get_blob_client(
            self._container_name,
            _COORDINATION_BLOB_NAME,
        )
        try:
            blob_client.upload_blob(b"", overwrite=False)
        except ResourceExistsError:
            pass
        except HttpResponseError as exc:
            if getattr(exc, "status_code", None) not in (409, 412):
                raise

        lease_client = BlobLeaseClient(blob_client, lease_id=owner_token)
        try:
            lease_client.acquire(lease_duration=self._lease_seconds)
        except HttpResponseError as exc:
            if getattr(exc, "status_code", None) in (409, 412):
                return None
            raise
        return HistoricalWriteLease(lease_client)


class HistoricalStageRequestOwnershipLost(RuntimeError):
    """Raised when a worker no longer owns a durable staging request."""


@dataclass
class HistoricalStageRequestLeaseHeartbeat:
    """Renew a claimed stage request while bounded Snowflake work is in flight."""

    connection_factory: Callable[[], Any]
    request: HistoricalStageRequest
    owner_token: str
    lease_seconds: int
    heartbeat_seconds: float

    def __post_init__(self) -> None:
        self._stop_event = threading.Event()
        self._renewal_error: Exception | None = None
        self._error_lock = threading.Lock()
        self._heartbeat_thread: threading.Thread | None = None

    def start(self) -> None:
        if self._heartbeat_thread is not None:
            return
        self._heartbeat_thread = threading.Thread(
            target=self._run,
            name="historical-stage-request-lease",
            daemon=True,
        )
        self._heartbeat_thread.start()

    def __enter__(self) -> "HistoricalStageRequestLeaseHeartbeat":
        self.start()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> bool:
        self.stop()
        return False

    def _run(self) -> None:
        while not self._stop_event.wait(self.heartbeat_seconds):
            try:
                renew_historical_stage_request(
                    self.connection_factory,
                    request=self.request,
                    owner_token=self.owner_token,
                    lease_seconds=self.lease_seconds,
                )
            except Exception as exc:
                with self._error_lock:
                    self._renewal_error = exc
                self._stop_event.set()
                return

    def ensure_active(self) -> None:
        with self._error_lock:
            renewal_error = self._renewal_error
        if renewal_error is not None:
            raise renewal_error

    def stop(self) -> None:
        self._stop_event.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=1)


def enqueue_historical_stage_request(
    cursor: Any,
    *,
    account_scope_key: str,
    vendor_scope_key: str,
) -> None:
    """Upsert a request inside the invoice ingress transaction."""
    cursor.execute(
        HISTORICAL_STAGE_REQUEST_MERGE,
        (account_scope_key, vendor_scope_key),
    )


def _row_mapping(cursor: Any, row: Any) -> Mapping[str, Any]:
    if isinstance(row, Mapping):
        return {str(key).upper(): value for key, value in row.items()}
    description = getattr(cursor, "description", None) or ()
    return {
        str(column[0]).upper(): value
        for column, value in zip(description, row, strict=False)
    }


def _commit(connection: Any, cursor: Any) -> None:
    if hasattr(connection, "commit"):
        connection.commit()
    else:
        cursor.execute("COMMIT")


def _close(connection: Any, cursor: Any | None) -> None:
    try:
        if cursor is not None:
            cursor.close()
    finally:
        connection.close()


def _require_stage_request_ownership(cursor: Any, transition: str) -> None:
    if getattr(cursor, "rowcount", 1) == 0:
        raise HistoricalStageRequestOwnershipLost(
            f"historical stage request {transition} lost ownership"
        )


def reconcile_historical_stage_requests(connection_factory: Callable[[], Any]) -> int:
    """Seed a request for any invoice scope that predates durable ingress."""
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(RECONCILE_HISTORICAL_STAGE_REQUESTS)
        _commit(connection, cursor)
        return max(0, int(getattr(cursor, "rowcount", 0) or 0))
    finally:
        _close(connection, cursor)


def load_due_historical_stage_requests(
    connection_factory: Callable[[], Any],
    *,
    limit: int,
) -> tuple[HistoricalStageRequest, ...]:
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(LOAD_DUE_HISTORICAL_STAGE_REQUESTS, (max(1, int(limit)),))
        return tuple(
            HistoricalStageRequest(
                account_scope_key=str(row["ACCOUNT_SCOPE_KEY"]),
                vendor_scope_key=str(row["VENDOR_SCOPE_KEY"]),
                request_version=int(row["REQUEST_VERSION"]),
                attempt_count=int(row["ATTEMPT_COUNT"]),
                next_period_pair_id=(
                    str(row["NEXT_PERIOD_PAIR_ID"])
                    if row.get("NEXT_PERIOD_PAIR_ID") is not None
                    else None
                ),
            )
            for row in (_row_mapping(cursor, item) for item in cursor.fetchall() or ())
        )
    finally:
        _close(connection, cursor)


def claim_historical_stage_request(
    connection_factory: Callable[[], Any],
    *,
    request: HistoricalStageRequest,
    owner_token: str,
    lease_seconds: int,
) -> bool:
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            CLAIM_HISTORICAL_STAGE_REQUEST,
            (
                owner_token,
                max(1, int(lease_seconds)),
                request.account_scope_key,
                request.vendor_scope_key,
                request.request_version,
            ),
        )
        _commit(connection, cursor)
        return getattr(cursor, "rowcount", 1) != 0
    finally:
        _close(connection, cursor)


def complete_historical_stage_request(
    connection_factory: Callable[[], Any],
    *,
    request: HistoricalStageRequest,
    owner_token: str,
) -> None:
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            COMPLETE_HISTORICAL_STAGE_REQUEST,
            (
                request.request_version,
                request.account_scope_key,
                request.vendor_scope_key,
                request.request_version,
                owner_token,
            ),
        )
        _commit(connection, cursor)
        _require_stage_request_ownership(cursor, "completion")
    finally:
        _close(connection, cursor)


def continue_historical_stage_request(
    connection_factory: Callable[[], Any],
    *,
    request: HistoricalStageRequest,
    owner_token: str,
    next_period_pair_id: str,
) -> None:
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            CONTINUE_HISTORICAL_STAGE_REQUEST,
            (
                next_period_pair_id,
                request.account_scope_key,
                request.vendor_scope_key,
                request.request_version,
                owner_token,
            ),
        )
        _commit(connection, cursor)
        _require_stage_request_ownership(cursor, "continuation")
    finally:
        _close(connection, cursor)


def renew_historical_stage_request(
    connection_factory: Callable[[], Any],
    *,
    request: HistoricalStageRequest,
    owner_token: str,
    lease_seconds: int,
) -> None:
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            RENEW_HISTORICAL_STAGE_REQUEST,
            (
                max(1, int(lease_seconds)),
                request.account_scope_key,
                request.vendor_scope_key,
                request.request_version,
                owner_token,
            ),
        )
        _commit(connection, cursor)
        _require_stage_request_ownership(cursor, "lease renewal")
    finally:
        _close(connection, cursor)


def defer_historical_stage_request(
    connection_factory: Callable[[], Any],
    *,
    request: HistoricalStageRequest,
    owner_token: str,
    retry_delay_seconds: int,
    error_code: str,
    error_message: str,
) -> None:
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            DEFER_HISTORICAL_STAGE_REQUEST,
            (
                max(1, int(retry_delay_seconds)),
                error_code,
                error_message[:2000],
                request.account_scope_key,
                request.vendor_scope_key,
                request.request_version,
                owner_token,
            ),
        )
        _commit(connection, cursor)
        _require_stage_request_ownership(cursor, "deferral")
    finally:
        _close(connection, cursor)
