"""Publish persisted historical finding events to the existing anomaly hub."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import azure.functions as func

from src.functions.historical_line_items import historical_enabled, historical_outbox_enabled
from src.shared import (
    get_snowflake_connection,
    log_error,
    log_info,
    require_env,
    send_event_with_tags,
)

bp = func.Blueprint()

HISTORICAL_OUTBOX_QUERY = """
SELECT EVENT_ID, IDEMPOTENCY_KEY, PAYLOAD, ATTEMPT_COUNT, STATE, CLAIM_LEASE_UNTIL
FROM SA_HIST_OUTBOX
WHERE (
    STATE IN ('PENDING', 'RETRY')
    AND (NEXT_ATTEMPT_AT IS NULL OR NEXT_ATTEMPT_AT <= CURRENT_TIMESTAMP())
)
OR (
    STATE = 'SENDING'
    AND (
        CLAIM_LEASE_UNTIL IS NULL
        OR CLAIM_LEASE_UNTIL <= CURRENT_TIMESTAMP()
    )
)
ORDER BY CREATED_AT, EVENT_ID
LIMIT %s
"""

_CLAIM_SQL = """
UPDATE SA_HIST_OUTBOX
SET STATE = 'SENDING',
    ATTEMPT_COUNT = ATTEMPT_COUNT + 1,
    CLAIM_TOKEN = %s,
    CLAIM_LEASE_UNTIL = DATEADD('second', %s, CURRENT_TIMESTAMP()),
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE EVENT_ID = %s
  AND (
      (
          STATE IN ('PENDING', 'RETRY')
          AND (NEXT_ATTEMPT_AT IS NULL OR NEXT_ATTEMPT_AT <= CURRENT_TIMESTAMP())
      )
      OR (
          STATE = 'SENDING'
          AND (
              CLAIM_LEASE_UNTIL IS NULL
              OR CLAIM_LEASE_UNTIL <= CURRENT_TIMESTAMP()
          )
      )
  )
"""

_PUBLISHED_SQL = """
UPDATE SA_HIST_OUTBOX
SET STATE = 'PUBLISHED',
    SENT_AT = CURRENT_TIMESTAMP(),
    LAST_ERROR = NULL,
    NEXT_ATTEMPT_AT = NULL,
    CLAIM_TOKEN = NULL,
    CLAIM_LEASE_UNTIL = NULL,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE EVENT_ID = %s
  AND STATE = 'SENDING'
  AND CLAIM_TOKEN = %s
"""

_FAILED_SQL = """
UPDATE SA_HIST_OUTBOX
SET STATE = %s,
    LAST_ERROR = %s,
    NEXT_ATTEMPT_AT = CASE
        WHEN %s = 'RETRY' THEN DATEADD('minute', 5, CURRENT_TIMESTAMP())
        ELSE NULL
    END,
    CLAIM_TOKEN = NULL,
    CLAIM_LEASE_UNTIL = NULL,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE EVENT_ID = %s
  AND STATE = 'SENDING'
  AND CLAIM_TOKEN = %s
"""

_DEFAULT_BATCH_SIZE = 100
_MAX_ATTEMPTS = 3
_CLAIM_LEASE_SECONDS = 900


@dataclass(frozen=True)
class PublisherStats:
    selected_count: int
    published_count: int
    retry_count: int
    dlq_count: int


def _row_mapping(cursor: Any, row: Any, descriptions: Any = None) -> Mapping[str, Any]:
    if isinstance(row, Mapping):
        return {str(key).upper(): value for key, value in row.items()}
    descriptions = descriptions if descriptions is not None else getattr(cursor, "description", None) or ()
    columns = [str(description[0]).upper() for description in descriptions]
    if not columns:
        raise RuntimeError("historical outbox query returned no column metadata")
    return dict(zip(columns, row))


def _payload(value: Any) -> Mapping[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, Mapping):
        raise ValueError("historical outbox payload must be a JSON object")
    return value


def publish_pending_outbox(
    connection: Any,
    sender: Callable[[Mapping[str, Any]], Any],
    *,
    limit: int = _DEFAULT_BATCH_SIZE,
    max_attempts: int = _MAX_ATTEMPTS,
) -> PublisherStats:
    """Claim and publish pending rows while retaining retryable failures."""

    effective_limit = max(1, int(limit))
    effective_max_attempts = min(max(1, int(max_attempts)), _MAX_ATTEMPTS)
    cursor = connection.cursor()
    published_count = 0
    retry_count = 0
    dlq_count = 0
    try:
        cursor.execute(HISTORICAL_OUTBOX_QUERY, (effective_limit,))
        rows = cursor.fetchall() or ()
        select_descriptions = tuple(getattr(cursor, "description", None) or ())
        for raw_row in rows:
            row = _row_mapping(cursor, raw_row, select_descriptions)
            event_id = str(row.get("EVENT_ID") or "").strip()
            if not event_id:
                raise RuntimeError("historical outbox row is missing EVENT_ID")
            attempt = int(row.get("ATTEMPT_COUNT") or 0) + 1
            claim_token = uuid.uuid4().hex
            cursor.execute(_CLAIM_SQL, (claim_token, _CLAIM_LEASE_SECONDS, event_id))
            if getattr(cursor, "rowcount", 0) != 1:
                log_info("historical_outbox_claim_skipped", event_id=event_id)
                continue
            try:
                payload = _payload(row.get("PAYLOAD"))
                sender(payload)
            except Exception as exc:
                state = "DLQ" if attempt >= effective_max_attempts else "RETRY"
                cursor.execute(
                    _FAILED_SQL,
                    (state, str(exc)[:2000], state, event_id, claim_token),
                )
                log_error(
                    "historical_outbox_publish_failed",
                    event_id=event_id,
                    state=state,
                    exc=exc,
                )
                if state == "DLQ":
                    dlq_count += 1
                else:
                    retry_count += 1
                continue
            cursor.execute(_PUBLISHED_SQL, (event_id, claim_token))
            if getattr(cursor, "rowcount", 0) != 1:
                log_info("historical_outbox_publish_claim_lost", event_id=event_id)
                continue
            published_count += 1
        if hasattr(connection, "commit"):
            connection.commit()
        return PublisherStats(
            selected_count=len(rows),
            published_count=published_count,
            retry_count=retry_count,
            dlq_count=dlq_count,
        )
    finally:
        cursor.close()


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


@bp.function_name(name="sa_sub_historical_outbox_publisher")
@bp.timer_trigger(
    arg_name="mytimer",
    schedule="%SA_HIST_SCAN_SCHEDULE%",
    run_on_startup=False,
    use_monitor=True,
)
def main(mytimer: func.TimerRequest) -> None:
    run_id = str(uuid.uuid4())
    if not historical_enabled() or not historical_outbox_enabled():
        log_info("historical_outbox_publisher_disabled", run_id=run_id)
        return

    connection = get_snowflake_connection()
    try:
        connection_string = require_env("ANOMALY_EVENT_HUB_CONNECTION")
        hub_name = require_env("ANOMALY_EVENT_HUB_NAME")
        stats = publish_pending_outbox(
            connection,
            lambda payload: send_event_with_tags(connection_string, hub_name, dict(payload)),
            limit=_int_env("SA_HIST_SCAN_BATCH_SIZE", _DEFAULT_BATCH_SIZE),
        )
    finally:
        connection.close()
    log_info(
        "historical_outbox_publisher_completed",
        run_id=run_id,
        selected_count=stats.selected_count,
        published_count=stats.published_count,
        retry_count=stats.retry_count,
        dlq_count=stats.dlq_count,
    )


__all__ = [
    "HISTORICAL_OUTBOX_QUERY",
    "PublisherStats",
    "main",
    "publish_pending_outbox",
]
