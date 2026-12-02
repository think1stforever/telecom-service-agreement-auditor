"""Feature-gated timer orchestration for deterministic historical comparisons."""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable, Mapping

import azure.functions as func

from src.functions.historical_line_items import (
    _parse_datetime,
    _parse_integer,
    SnowflakeHistoricalLedger,
    historical_enabled,
    normalize_identity,
    run_historical_comparison,
)
from src.functions.bridge_invoice import (
    _is_transient_historical_lock_error,
    stage_historical_scope,
)
from src.functions.historical_stage_queue import (
    HistoricalStageRequest,
    HistoricalStageRequestLeaseHeartbeat,
    HistoricalStageRequestOwnershipLost,
    HistoricalWriteCoordinator,
    claim_historical_stage_request,
    complete_historical_stage_request,
    continue_historical_stage_request,
    defer_historical_stage_request,
    load_due_historical_stage_requests,
    reconcile_historical_stage_requests,
)
from src.functions.inventory import inventory_snapshot_matches_invoice_lines
from src.shared import (
    get_snowflake_connection,
    log_error,
    log_info,
)

bp = func.Blueprint()

_DEFAULT_BATCH_SIZE = 100
_DEFAULT_LEASE_SECONDS = 900
_DEFAULT_STAGE_BATCH_SIZE = 10
_DEFAULT_STAGE_PAIRS_PER_RUN = 1
_STAGE_REQUEST_LEASE_SECONDS = 300
_STAGE_REQUEST_RENEWAL_INTERVAL_SECONDS = _STAGE_REQUEST_LEASE_SECONDS // 2
_DEFAULT_STATEMENT_TIMEOUT_SECONDS = 300
_MAX_STATEMENT_TIMEOUT_SECONDS = 300
_DEFAULT_LOCK_TIMEOUT_SECONDS = 60
_DEFAULT_INVOCATION_BUDGET_SECONDS = 1200
_MAX_INVOCATION_BUDGET_SECONDS = 1500
_CLEANUP_RESERVE_SECONDS = 120
HISTORICAL_PERIOD_PAIRS_QUERY = """
WITH candidate_pairs AS (
    SELECT p.PERIOD_PAIR_ID, r.ACCOUNT_SCOPE_KEY, r.VENDOR_SCOPE_KEY,
           p.PRIOR_PERIOD_START, p.PRIOR_PERIOD_END,
           p.PRIOR_PERIOD_SEQUENCE, p.PRIOR_WATERMARK_AT,
           p.SOURCE_WINDOW_START AS PAIR_SOURCE_WINDOW_START,
           p.SOURCE_WINDOW_END AS PAIR_SOURCE_WINDOW_END,
           p.CURRENT_PERIOD_START, p.CURRENT_PERIOD_END,
           p.CURRENT_PERIOD_SEQUENCE, p.CURRENT_WATERMARK_AT,
           p.PRIOR_TOTAL_AMOUNT, p.CURRENT_TOTAL_AMOUNT,
           p.PRIOR_CURRENCY, p.CURRENT_CURRENCY, p.INVENTORY_REQUIRED
    FROM SA_HIST_PERIOD_PAIR AS p
    JOIN SA_HIST_RUN AS r ON r.RUN_ID = p.RUN_ID
    WHERE p.ADJACENCY_VALID = TRUE
      AND p.STATE IN ('PENDING', 'RETRY', 'DATA_PENDING')
    ORDER BY p.UPDATED_AT, p.PERIOD_PAIR_ID
    LIMIT %s
)
SELECT c.PERIOD_PAIR_ID, c.ACCOUNT_SCOPE_KEY, c.VENDOR_SCOPE_KEY,
       c.PRIOR_PERIOD_START, c.PRIOR_PERIOD_END,
       c.PRIOR_PERIOD_SEQUENCE, c.PRIOR_WATERMARK_AT,
       c.PAIR_SOURCE_WINDOW_START AS PRIOR_SOURCE_WINDOW_START,
       c.PAIR_SOURCE_WINDOW_END AS PRIOR_SOURCE_WINDOW_END,
       c.CURRENT_PERIOD_START, c.CURRENT_PERIOD_END,
       c.CURRENT_PERIOD_SEQUENCE, c.CURRENT_WATERMARK_AT,
       c.INVENTORY_REQUIRED,
       c.PAIR_SOURCE_WINDOW_START AS CURRENT_SOURCE_WINDOW_START,
       c.PAIR_SOURCE_WINDOW_END AS CURRENT_SOURCE_WINDOW_END,
       CASE
           WHEN h.PERIOD_START = c.PRIOR_PERIOD_START THEN 'PRIOR'
           WHEN h.PERIOD_START = c.CURRENT_PERIOD_START THEN 'CURRENT'
       END AS PERIOD_ROLE,
       h.SOURCE_HEADER_ID,
       h.SOURCE_REF AS SOURCE_HEADER_REF,
       l.LINE_REF, l.LINE_CLASS, l.CHARGE_TYPE, l.SERVICE_ID, l.CIRCUIT_ID,
       l.PRODUCT_TYPE, l.LOCATION_A, l.LOCATION_Z, l.SERVICE_SEQUENCE,
       l.SPEED_MBPS, l.UNIT_COST, l.CURRENCY,
       l.SOURCE_SYSTEM AS LINE_SOURCE_SYSTEM,
       l.SOURCE_REF AS LINE_SOURCE_REF,
       l.SOURCE_FINGERPRINT AS LINE_SOURCE_FINGERPRINT,
       l.SOURCE_RANK AS LINE_SOURCE_RANK,
       l.EFFECTIVE_AT AS LINE_EFFECTIVE_AT,
       l.ARRIVED_AT AS LINE_ARRIVED_AT,
       h.SOURCE_SYSTEM AS SOURCE_HEADER_SYSTEM,
       h.SOURCE_REF AS SOURCE_HEADER_REF_VALUE,
       h.SOURCE_FINGERPRINT AS SOURCE_HEADER_FINGERPRINT,
       h.SOURCE_RANK AS SOURCE_HEADER_RANK,
       h.EFFECTIVE_AT AS SOURCE_HEADER_EFFECTIVE_AT,
       h.MANIFEST_COMPLETE, h.EXPECTED_SOURCE_COUNT,
       h.OBSERVED_SOURCE_COUNT, h.WATERMARK_AT AS SOURCE_WATERMARK_AT,
       h.SOURCE_MANIFEST_ID,
       CASE
           WHEN h.PERIOD_START = c.PRIOR_PERIOD_START THEN c.PRIOR_TOTAL_AMOUNT
       END AS PRIOR_PERIOD_TOTAL_AMOUNT,
       CASE
           WHEN h.PERIOD_START = c.CURRENT_PERIOD_START THEN c.CURRENT_TOTAL_AMOUNT
       END AS CURRENT_PERIOD_TOTAL_AMOUNT,
       CASE
           WHEN h.PERIOD_START = c.PRIOR_PERIOD_START THEN c.PRIOR_CURRENCY
       END AS PRIOR_PERIOD_CURRENCY,
       CASE
           WHEN h.PERIOD_START = c.CURRENT_PERIOD_START THEN c.CURRENT_CURRENCY
       END AS CURRENT_PERIOD_CURRENCY
FROM candidate_pairs AS c
LEFT JOIN SA_HIST_SOURCE_HEADER AS h
    ON h.PERIOD_PAIR_ID = c.PERIOD_PAIR_ID
   AND h.PERIOD_START IN (c.PRIOR_PERIOD_START, c.CURRENT_PERIOD_START)
   AND h.ACTIVE = TRUE
LEFT JOIN SA_HIST_SOURCE_LINE AS l
    ON l.SOURCE_HEADER_ID = h.SOURCE_HEADER_ID
   AND l.PERIOD_PAIR_ID = h.PERIOD_PAIR_ID
   AND l.PERIOD_START = h.PERIOD_START
    AND l.PERIOD_END = h.PERIOD_END
    AND l.ACTIVE = TRUE
ORDER BY c.PERIOD_PAIR_ID, h.PERIOD_START, l.LINE_REF
"""
HISTORICAL_CLAIMED_PERIOD_PAIRS_QUERY = HISTORICAL_PERIOD_PAIRS_QUERY.replace(
    """WHERE p.ADJACENCY_VALID = TRUE
      AND p.STATE IN ('PENDING', 'RETRY', 'DATA_PENDING')""",
    """WHERE p.ADJACENCY_VALID = TRUE
      AND p.STATE = 'PROCESSING'
      AND p.CLAIM_TOKEN = %s""",
)
CLAIM_PERIOD_PAIRS_QUERY = """
UPDATE SA_HIST_PERIOD_PAIR
SET STATE = 'PROCESSING',
    CLAIM_TOKEN = %s,
    CLAIMED_AT = CURRENT_TIMESTAMP(),
    CLAIM_LEASE_UNTIL = DATEADD('second', %s, CURRENT_TIMESTAMP()),
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE PERIOD_PAIR_ID IN (
    SELECT PERIOD_PAIR_ID
    FROM SA_HIST_PERIOD_PAIR
    WHERE ADJACENCY_VALID = TRUE
      AND (
          STATE IN ('PENDING', 'RETRY', 'DATA_PENDING')
          OR (
              STATE = 'PROCESSING'
              AND (CLAIM_LEASE_UNTIL IS NULL OR CLAIM_LEASE_UNTIL < CURRENT_TIMESTAMP())
          )
      )
    ORDER BY UPDATED_AT, PERIOD_PAIR_ID
    LIMIT %s
)
"""
RELEASE_PERIOD_PAIR_CLAIM_QUERY = """
UPDATE SA_HIST_PERIOD_PAIR
SET STATE = 'RETRY',
    CLAIM_TOKEN = NULL,
    CLAIMED_AT = NULL,
    CLAIM_LEASE_UNTIL = NULL,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE PERIOD_PAIR_ID = %s
  AND STATE = 'PROCESSING'
  AND CLAIM_TOKEN = %s
"""

RELEASE_PENDING_PERIOD_PAIR_CLAIMS_QUERY = """
UPDATE SA_HIST_PERIOD_PAIR
SET STATE = 'RETRY',
    CLAIM_TOKEN = NULL,
    CLAIMED_AT = NULL,
    CLAIM_LEASE_UNTIL = NULL,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE STATE = 'PROCESSING'
  AND CLAIM_TOKEN = %s
"""

DEFER_PERIOD_PAIR_FOR_INVENTORY_QUERY = """
UPDATE SA_HIST_PERIOD_PAIR
SET STATE = 'DATA_PENDING',
    CLAIM_TOKEN = NULL,
    CLAIMED_AT = NULL,
    CLAIM_LEASE_UNTIL = NULL,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE PERIOD_PAIR_ID = %s
  AND STATE = 'PROCESSING'
  AND CLAIM_TOKEN = %s
"""

INVENTORY_EVIDENCE_QUERY = """
SELECT SNAPSHOT_DATE, CIRCUIT_ID, SERVICE_NUMBER
FROM VENDOR_INVENTORY.SERVICE_INVENTORY
WHERE ACCOUNT_SCOPE_KEY = %s
  AND LOWER(TRIM(VENDOR)) = %s
  AND SNAPSHOT_DATE >= %s
  AND SNAPSHOT_DATE < %s
ORDER BY SNAPSHOT_DATE, CIRCUIT_ID, SERVICE_NUMBER
"""


@dataclass(frozen=True)
class HistoricalPeriodPair:
    period_pair_id: str
    account_scope_key: str
    vendor_scope_key: str
    prior: Mapping[str, Any]
    current: Mapping[str, Any]
    inventory_required: bool = False


@dataclass(frozen=True)
class RuntimeStats:
    selected_count: int
    processed_count: int
    failed_count: int
    outbox_event_count: int


@dataclass(frozen=True)
class StageRequestStats:
    reconciled_count: int
    selected_count: int
    processed_count: int
    deferred_count: int


@dataclass(frozen=True)
class HistoricalWorkBudget:
    """Reserve enough time to close Snowflake work before the host timeout."""

    deadline: float
    statement_timeout_seconds: int
    cleanup_reserve_seconds: int

    def can_start_work(self) -> bool:
        return (
            time.monotonic() + (2 * self.statement_timeout_seconds) + self.cleanup_reserve_seconds
            <= self.deadline
        )


def _row_mapping(cursor: Any, row: Any) -> Mapping[str, Any]:
    if isinstance(row, Mapping):
        return {str(key).upper(): value for key, value in row.items()}
    descriptions = getattr(cursor, "description", None) or ()
    columns = [str(description[0]).upper() for description in descriptions]
    if not columns:
        raise RuntimeError("historical period query returned no column metadata")
    return dict(zip(columns, row))


def _value(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
    return row.get(key.upper(), default)


def _boolean_value(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return normalize_identity(value) == "true"


def _month_start(value: Any) -> date:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return date(value.year, value.month, 1)
    if isinstance(value, str):
        parsed = date.fromisoformat(value[:10])
        return date(parsed.year, parsed.month, 1)
    raise ValueError("current period start is required for inventory validation")


def _add_months(month: date, offset: int) -> date:
    year, month_index = divmod(month.year * 12 + month.month - 1 + offset, 12)
    return date(year, month_index + 1, 1)


def _period_from_row(row: Mapping[str, Any], role: str) -> dict[str, Any]:
    prefix = "PRIOR" if role == "PRIOR" else "CURRENT"
    total_amount = _value(row, f"{prefix}_PERIOD_TOTAL_AMOUNT")
    if total_amount is None:
        total_amount = _value(row, "PERIOD_TOTAL_AMOUNT")
    currency = _value(row, f"{prefix}_PERIOD_CURRENCY")
    if currency is None:
        currency = _value(row, "PERIOD_CURRENCY")
    return {
        "period_start": _value(row, f"{prefix}_PERIOD_START"),
        "period_end": _value(row, f"{prefix}_PERIOD_END"),
        "period_sequence": _value(row, f"{prefix}_PERIOD_SEQUENCE"),
        "source_manifest_complete": False,
        "expected_source_count": None,
        "observed_source_count": None,
        "watermark_at": _value(row, f"{prefix}_WATERMARK_AT"),
        "source_window_start": _value(row, f"{prefix}_SOURCE_WINDOW_START"),
        "source_window_end": _value(row, f"{prefix}_SOURCE_WINDOW_END"),
        "total_amount": total_amount,
        "currency": currency or "USD",
        "lines": [],
        "_source_metadata_seen": False,
        "_source_headers": {},
        "source_manifest_ids": (),
        "source_headers": (),
        "source_evidence_invalid": False,
    }


def _line_from_row(row: Mapping[str, Any]) -> dict[str, Any] | None:
    line_ref = _value(row, "LINE_REF")
    if line_ref in (None, ""):
        return None
    return {
        "line_ref": line_ref,
        "line_class": _value(row, "LINE_CLASS"),
        "charge_type": _value(row, "CHARGE_TYPE"),
        "service_id": _value(row, "SERVICE_ID"),
        "circuit_id": _value(row, "CIRCUIT_ID"),
        "product_type": _value(row, "PRODUCT_TYPE"),
        "location_a": _value(row, "LOCATION_A"),
        "location_z": _value(row, "LOCATION_Z"),
        "service_sequence": _value(row, "SERVICE_SEQUENCE"),
        "speed_mbps": _value(row, "SPEED_MBPS"),
        "unit_cost": _value(row, "UNIT_COST"),
        "currency": _value(row, "CURRENCY"),
        "source_system": _value(row, "LINE_SOURCE_SYSTEM"),
        "source_ref": _value(row, "LINE_SOURCE_REF"),
        "source_fingerprint": _value(row, "LINE_SOURCE_FINGERPRINT"),
        "source_header_id": _value(row, "SOURCE_HEADER_ID"),
        "source_manifest_id": _value(row, "SOURCE_MANIFEST_ID"),
        "source_rank": _value(row, "LINE_SOURCE_RANK"),
        "effective_at": _value(row, "LINE_EFFECTIVE_AT"),
        "arrived_at": _value(row, "LINE_ARRIVED_AT"),
    }


def _merge_source_metadata(period: dict[str, Any], row: Mapping[str, Any], role: str) -> None:
    manifest_complete = _value(row, "MANIFEST_COMPLETE")
    expected = _value(row, "EXPECTED_SOURCE_COUNT")
    observed = _value(row, "OBSERVED_SOURCE_COUNT")
    watermark = _value(row, "SOURCE_WATERMARK_AT")
    manifest_id = normalize_identity(_value(row, "SOURCE_MANIFEST_ID")) or None
    source_header_id = normalize_identity(_value(row, "SOURCE_HEADER_ID")) or None
    source_header_ref = normalize_identity(
        _value(row, "SOURCE_HEADER_REF_VALUE") or _value(row, "SOURCE_HEADER_REF")
    ) or None
    source_header_fingerprint = normalize_identity(_value(row, "SOURCE_HEADER_FINGERPRINT")) or None
    source_header_system = normalize_identity(_value(row, "SOURCE_HEADER_SYSTEM")) or None
    source_header_rank = _value(row, "SOURCE_HEADER_RANK")
    source_header_effective = _value(row, "SOURCE_HEADER_EFFECTIVE_AT")
    header_key = _value(row, "SOURCE_HEADER_ID")
    if not header_key:
        header_key = (
            _value(row, "SOURCE_MANIFEST_ID"),
            _value(row, "SOURCE_HEADER_REF"),
            watermark,
            expected,
            observed,
            manifest_complete,
        )
        if not any(value not in (None, "") for value in header_key):
            header_key = (None, _value(row, "LINE_REF"))
    evidence_invalid = False
    if not manifest_id:
        evidence_invalid = True
    if not isinstance(manifest_complete, bool):
        normalized_complete = normalize_identity(manifest_complete)
        if normalized_complete in {"true", "false"}:
            manifest_complete = normalized_complete == "true"
        else:
            evidence_invalid = True
            manifest_complete = False
    try:
        expected = _parse_integer(expected, "expected_source_count", nonnegative=True)
        observed = _parse_integer(observed, "observed_source_count", nonnegative=True)
    except (TypeError, ValueError):
        evidence_invalid = True
        expected = None
        observed = None
    if expected is None or observed is None:
        evidence_invalid = True
    try:
        parsed_watermark = _parse_datetime(watermark)
    except (TypeError, ValueError):
        parsed_watermark = None
        evidence_invalid = True
    if parsed_watermark is None:
        evidence_invalid = True
    headers = period["_source_headers"]
    if header_key not in headers:
        headers[header_key] = {
            "manifest_complete": manifest_complete,
            "expected": expected,
            "observed": observed,
            "watermark": parsed_watermark,
            "manifest_id": manifest_id,
            "header_id": source_header_id,
            "source_ref": source_header_ref,
            "source_fingerprint": source_header_fingerprint,
            "source_system": source_header_system,
            "source_rank": source_header_rank,
            "effective_at": source_header_effective,
            "evidence_invalid": evidence_invalid,
        }
    else:
        headers[header_key]["evidence_invalid"] = (
            headers[header_key]["evidence_invalid"] or evidence_invalid
        )
    period["_source_metadata_seen"] = bool(headers)
    metadata = tuple(headers.values())
    expected_values = {item["expected"] for item in metadata}
    observed_values = {item["observed"] for item in metadata}
    counts_match = (
        len(expected_values) == 1
        and len(observed_values) == 1
        and None not in expected_values
        and None not in observed_values
        and expected_values == observed_values
    )
    period["source_evidence_invalid"] = any(item["evidence_invalid"] for item in metadata)
    period["source_manifest_complete"] = (
        not period["source_evidence_invalid"]
        and all(item["manifest_complete"] is True for item in metadata)
        and counts_match
    )
    period["expected_source_count"] = (
        next(iter(expected_values)) if len(expected_values) == 1 else None
    )
    period["observed_source_count"] = (
        next(iter(observed_values)) if len(observed_values) == 1 else None
    )
    watermarks = [item["watermark"] for item in metadata if item["watermark"] is not None]
    if watermarks:
        period["watermark_at"] = min(
            watermarks,
            key=lambda value: value.isoformat() if hasattr(value, "isoformat") else str(value),
        )
    manifest_ids = tuple(sorted({item["manifest_id"] for item in metadata if item["manifest_id"]}))
    period["source_manifest_ids"] = manifest_ids
    period["source_manifest_id"] = manifest_ids[0] if len(manifest_ids) == 1 else None
    period["source_headers"] = tuple(
        dict(item)
        for item in sorted(
            metadata,
            key=lambda item: (
                str(item.get("header_id") or ""),
                str(item.get("manifest_id") or ""),
                str(item.get("source_ref") or ""),
            ),
        )
    )
    prefix = "PRIOR" if role == "PRIOR" else "CURRENT"
    total_amount = _value(row, f"{prefix}_PERIOD_TOTAL_AMOUNT")
    if total_amount is not None:
        period["total_amount"] = total_amount
    currency = _value(row, f"{prefix}_PERIOD_CURRENCY")
    if currency is not None:
        period["currency"] = currency


def load_pending_period_pairs(
    connection: Any,
    *,
    limit: int,
    claim_token: str | None = None,
) -> tuple[HistoricalPeriodPair, ...]:
    """Load source-preserved adjacent period pairs staged for processing."""

    effective_limit = max(1, int(limit))
    query = HISTORICAL_CLAIMED_PERIOD_PAIRS_QUERY if claim_token else HISTORICAL_PERIOD_PAIRS_QUERY
    params = (claim_token, effective_limit) if claim_token else (effective_limit,)
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(query, params)
        grouped: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for raw_row in cursor.fetchall() or ():
            row = _row_mapping(cursor, raw_row)
            period_pair_id = str(_value(row, "PERIOD_PAIR_ID") or "").strip()
            role = normalize_identity(_value(row, "PERIOD_ROLE")).upper()
            if not period_pair_id or role not in {"PRIOR", "CURRENT"}:
                continue
            if period_pair_id not in grouped:
                grouped[period_pair_id] = {
                    "account_scope_key": _value(row, "ACCOUNT_SCOPE_KEY") or "",
                    "vendor_scope_key": _value(row, "VENDOR_SCOPE_KEY") or "",
                    "inventory_required": _boolean_value(_value(row, "INVENTORY_REQUIRED")),
                    "prior": _period_from_row(row, "PRIOR"),
                    "current": _period_from_row(row, "CURRENT"),
                }
                order.append(period_pair_id)
            period = grouped[period_pair_id][role.casefold()]
            line = _line_from_row(row)
            if line is not None:
                period["lines"].append(line)
            _merge_source_metadata(period, row, role)
        return tuple(
            HistoricalPeriodPair(
                period_pair_id=period_pair_id,
                account_scope_key=grouped[period_pair_id]["account_scope_key"],
                vendor_scope_key=grouped[period_pair_id]["vendor_scope_key"],
                prior=grouped[period_pair_id]["prior"],
                current=grouped[period_pair_id]["current"],
                inventory_required=grouped[period_pair_id]["inventory_required"],
            )
            for period_pair_id in order
        )
    finally:
        try:
            if cursor is not None:
                cursor.close()
        finally:
            connection.close()


def claim_pending_period_pairs(
    connection_factory: Callable[[], Any],
    *,
    limit: int,
    claim_token: str,
    lease_seconds: int,
) -> tuple[HistoricalPeriodPair, ...]:
    """Atomically claim eligible pairs and load only rows owned by this lease."""

    effective_limit = max(1, int(limit))
    effective_lease = max(1, int(lease_seconds))
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            CLAIM_PERIOD_PAIRS_QUERY,
            (claim_token, effective_lease, effective_limit),
        )
        if hasattr(connection, "commit"):
            connection.commit()
        else:
            cursor.execute("COMMIT")
        cursor.close()
        cursor = None
        return load_pending_period_pairs(
            connection,
            limit=effective_limit,
            claim_token=claim_token,
        )
    except Exception:
        if hasattr(connection, "rollback"):
            connection.rollback()
        elif cursor is not None:
            cursor.execute("ROLLBACK")
        raise
    finally:
        if cursor is not None:
            cursor.close()
            connection.close()


def release_period_pair_claim(
    connection_factory: Callable[[], Any],
    *,
    period_pair_id: str,
    claim_token: str,
) -> None:
    """Return a failed owned pair to RETRY without releasing another lease."""

    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(RELEASE_PERIOD_PAIR_CLAIM_QUERY, (period_pair_id, claim_token))
        if hasattr(connection, "commit"):
            connection.commit()
        else:
            cursor.execute("COMMIT")
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def release_pending_period_pair_claims(
    connection_factory: Callable[[], Any],
    *,
    claim_token: str,
) -> None:
    """Return all unstarted pairs claimed by this invocation to RETRY."""

    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(RELEASE_PENDING_PERIOD_PAIR_CLAIMS_QUERY, (claim_token,))
        if hasattr(connection, "commit"):
            connection.commit()
        else:
            cursor.execute("COMMIT")
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def inventory_evidence_is_valid(
    connection_factory: Callable[[], Any],
    pair: HistoricalPeriodPair,
) -> bool:
    current_month = _month_start(pair.current.get("period_start"))
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            INVENTORY_EVIDENCE_QUERY,
            (
                pair.account_scope_key,
                normalize_identity(pair.vendor_scope_key),
                current_month,
                _add_months(current_month, 1),
            ),
        )
        rows = tuple(_row_mapping(cursor, row) for row in cursor.fetchall() or ())
        return inventory_snapshot_matches_invoice_lines(pair.current.get("lines", ()), rows)
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def defer_period_pair_for_inventory(
    connection_factory: Callable[[], Any],
    *,
    period_pair_id: str,
    claim_token: str,
) -> None:
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            DEFER_PERIOD_PAIR_FOR_INVENTORY_QUERY,
            (period_pair_id, claim_token),
        )
        if hasattr(connection, "commit"):
            connection.commit()
        else:
            cursor.execute("COMMIT")
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def _stage_retry_delay_seconds(request: HistoricalStageRequest) -> int:
    return min(300, 2 ** min(request.attempt_count + 1, 8))


def _stage_error_code(exc: Exception) -> str:
    if _is_transient_historical_lock_error(exc):
        return "SNOWFLAKE_LOCK"
    return type(exc).__name__.upper()[:128]


def _log_stage_request_ownership_lost(
    request: HistoricalStageRequest,
    *,
    run_id: str,
) -> None:
    log_info(
        "historical_stage_request_ownership_lost",
        run_id=run_id,
        account_scope_key=request.account_scope_key,
        vendor_scope_key=request.vendor_scope_key,
        request_version=request.request_version,
    )


def process_historical_stage_requests(
    connection_factory: Callable[[], Any],
    *,
    batch_size: int,
    run_id: str,
    lease_renewal: Callable[[], None],
    work_budget: HistoricalWorkBudget | None = None,
    pairs_per_request: int = _DEFAULT_STAGE_PAIRS_PER_RUN,
) -> StageRequestStats:
    """Seed, claim, and serially stage scopes without involving Blob retries."""
    reconciled_count = reconcile_historical_stage_requests(connection_factory)
    requests = load_due_historical_stage_requests(connection_factory, limit=batch_size)
    processed_count = 0
    deferred_count = 0

    effective_pairs_per_request = max(1, int(pairs_per_request))
    for request in requests:
        if work_budget is not None and not work_budget.can_start_work():
            break
        owner_token = f"{normalize_identity(run_id)}-{uuid.uuid4().hex}"
        if not claim_historical_stage_request(
            connection_factory,
            request=request,
            owner_token=owner_token,
            lease_seconds=_STAGE_REQUEST_LEASE_SECONDS,
        ):
            continue

        request_heartbeat = HistoricalStageRequestLeaseHeartbeat(
            connection_factory,
            request=request,
            owner_token=owner_token,
            lease_seconds=_STAGE_REQUEST_LEASE_SECONDS,
            heartbeat_seconds=_STAGE_REQUEST_RENEWAL_INTERVAL_SECONDS,
        )
        connection = None
        cursor = None

        try:
            with request_heartbeat:
                connection = connection_factory()
                cursor = connection.cursor()

                def renew_stage_leases() -> None:
                    lease_renewal()
                    request_heartbeat.ensure_active()

                renew_stage_leases()
                stage_progress = stage_historical_scope(
                    cursor,
                    account_scope_key=request.account_scope_key,
                    vendor_scope_key=request.vendor_scope_key,
                    run_id=run_id,
                    processing_watermark=datetime.now(timezone.utc),
                    lease_renewal=renew_stage_leases,
                    ledger_connection_factory=connection_factory,
                    next_period_pair_id=request.next_period_pair_id,
                    max_pairs=effective_pairs_per_request,
                    can_start_pair=work_budget.can_start_work if work_budget is not None else None,
                )
            request_heartbeat.ensure_active()
        except HistoricalStageRequestOwnershipLost:
            _log_stage_request_ownership_lost(request, run_id=run_id)
            continue
        except Exception as exc:
            try:
                defer_historical_stage_request(
                    connection_factory,
                    request=request,
                    owner_token=owner_token,
                    retry_delay_seconds=_stage_retry_delay_seconds(request),
                    error_code=_stage_error_code(exc),
                    error_message=str(exc),
                )
            except HistoricalStageRequestOwnershipLost:
                _log_stage_request_ownership_lost(request, run_id=run_id)
                continue
            deferred_count += 1
            log_error(
                "historical_stage_request_deferred",
                run_id=run_id,
                error_code=_stage_error_code(exc),
                retry_delay_seconds=_stage_retry_delay_seconds(request),
            )
        else:
            try:
                next_period_pair_id = getattr(stage_progress, "next_period_pair_id", None)
                if next_period_pair_id:
                    continue_historical_stage_request(
                        connection_factory,
                        request=request,
                        owner_token=owner_token,
                        next_period_pair_id=str(next_period_pair_id),
                    )
                else:
                    complete_historical_stage_request(
                        connection_factory,
                        request=request,
                        owner_token=owner_token,
                    )
            except HistoricalStageRequestOwnershipLost:
                _log_stage_request_ownership_lost(request, run_id=run_id)
                continue
            if next_period_pair_id:
                log_info(
                    "historical_stage_request_continued",
                    run_id=run_id,
                    next_period_pair_id=next_period_pair_id,
                )
                continue
            processed_count += 1
            log_info("historical_stage_request_completed", run_id=run_id)
        finally:
            if cursor is not None:
                cursor.close()
            if connection is not None:
                connection.close()

    return StageRequestStats(
        reconciled_count=reconciled_count,
        selected_count=len(requests),
        processed_count=processed_count,
        deferred_count=deferred_count,
    )


def process_pending_periods(
    connection_factory: Callable[[], Any],
    *,
    batch_size: int,
    run_id: str,
    ledger_factory: Callable[[Callable[[], Any]], Any] | None = None,
    lease_renewal: Callable[[], None] | None = None,
    work_budget: Any | None = None,
) -> RuntimeStats:
    """Compare staged adjacent pairs and persist findings plus outbox intents."""

    if not historical_enabled():
        return RuntimeStats(0, 0, 0, 0)
    if work_budget is not None and not work_budget.can_start_work():
        return RuntimeStats(0, 0, 0, 0)
    if ledger_factory is None:
        ledger_factory = SnowflakeHistoricalLedger
    claim_token = f"{normalize_identity(run_id)}-{uuid.uuid4().hex}"
    pairs = claim_pending_period_pairs(
        connection_factory,
        limit=batch_size,
        claim_token=claim_token,
        lease_seconds=_int_env("SA_HIST_SCAN_LEASE_SECONDS", _DEFAULT_LEASE_SECONDS),
    )
    ledger = ledger_factory(connection_factory)

    processed_count = 0
    failed_count = 0
    outbox_event_count = 0
    for index, pair in enumerate(pairs):
        if work_budget is not None and not work_budget.can_start_work():
            try:
                release_pending_period_pair_claims(
                    connection_factory,
                    claim_token=claim_token,
                )
            except Exception as release_exc:
                log_error(
                    "historical_line_item_pair_claim_release_failed",
                    run_id=run_id,
                    exc=release_exc,
                )
            break
        comparison_run_id = f"{normalize_identity(run_id)}-{index}"
        try:
            if lease_renewal is not None:
                lease_renewal()
            if pair.inventory_required and not inventory_evidence_is_valid(connection_factory, pair):
                defer_period_pair_for_inventory(
                    connection_factory,
                    period_pair_id=pair.period_pair_id,
                    claim_token=claim_token,
                )
                log_info(
                    "historical_line_item_pair_inventory_pending",
                    run_id=run_id,
                    period_pair_id=pair.period_pair_id,
                )
                continue
            result = run_historical_comparison(
                pair.prior,
                pair.current,
                enabled=True,
                account_scope_key=pair.account_scope_key,
                vendor_scope_key=pair.vendor_scope_key,
                period_pair_id=pair.period_pair_id,
                run_id=comparison_run_id,
            )
            if lease_renewal is not None:
                lease_renewal()
            persisted = ledger.commit(result, claim_token=claim_token)
        except Exception as exc:
            failed_count += 1
            log_error(
                "historical_line_item_pair_failed",
                run_id=run_id,
                period_pair_id=pair.period_pair_id,
                exc=exc,
            )
            try:
                release_period_pair_claim(
                    connection_factory,
                    period_pair_id=pair.period_pair_id,
                    claim_token=claim_token,
                )
            except Exception as release_exc:
                log_error(
                    "historical_line_item_pair_claim_release_failed",
                    run_id=run_id,
                    period_pair_id=pair.period_pair_id,
                    exc=release_exc,
                )
            continue
        processed_count += 1
        outbox_event_count += len(persisted.events)
    return RuntimeStats(
        selected_count=len(pairs),
        processed_count=processed_count,
        failed_count=failed_count,
        outbox_event_count=outbox_event_count,
    )


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _historical_statement_timeout_seconds(run_id: str) -> int:
    configured_timeout = _int_env(
        "SA_HIST_STATEMENT_TIMEOUT_SECONDS",
        _DEFAULT_STATEMENT_TIMEOUT_SECONDS,
    )
    if configured_timeout <= _MAX_STATEMENT_TIMEOUT_SECONDS:
        return configured_timeout

    log_error(
        "historical_statement_timeout_capped",
        run_id=run_id,
        configured_timeout_seconds=configured_timeout,
        maximum_timeout_seconds=_MAX_STATEMENT_TIMEOUT_SECONDS,
    )
    return _MAX_STATEMENT_TIMEOUT_SECONDS


def _historical_lock_timeout_seconds(
    statement_timeout_seconds: int,
    *,
    run_id: str,
) -> int:
    configured_timeout = _int_env(
        "SA_HIST_LOCK_TIMEOUT_SECONDS",
        _DEFAULT_LOCK_TIMEOUT_SECONDS,
    )
    if configured_timeout <= statement_timeout_seconds:
        return configured_timeout

    log_error(
        "historical_lock_timeout_capped",
        run_id=run_id,
        configured_timeout_seconds=configured_timeout,
        maximum_timeout_seconds=statement_timeout_seconds,
    )
    return statement_timeout_seconds


def _historical_invocation_budget_seconds(
    statement_timeout_seconds: int,
    *,
    run_id: str,
) -> int:
    configured_budget = _int_env(
        "SA_HIST_INVOCATION_BUDGET_SECONDS",
        _DEFAULT_INVOCATION_BUDGET_SECONDS,
    )
    effective_budget = min(configured_budget, _MAX_INVOCATION_BUDGET_SECONDS)
    if effective_budget != configured_budget:
        log_error(
            "historical_invocation_budget_capped",
            run_id=run_id,
            configured_budget_seconds=configured_budget,
            maximum_budget_seconds=_MAX_INVOCATION_BUDGET_SECONDS,
        )
    minimum_budget = (2 * statement_timeout_seconds) + _CLEANUP_RESERVE_SECONDS
    if effective_budget < minimum_budget:
        raise ValueError(
            "SA_HIST_INVOCATION_BUDGET_SECONDS must allow two statements and cleanup reserve"
        )
    return effective_budget


@bp.function_name(name="sa_sub_historical_line_item_scan")
@bp.timer_trigger(
    arg_name="mytimer",
    schedule="%SA_HIST_SCAN_SCHEDULE%",
    run_on_startup=False,
    use_monitor=True,
)
def main(mytimer: func.TimerRequest) -> None:
    run_id = str(uuid.uuid4())
    if not historical_enabled():
        log_info("historical_line_item_scan_disabled", run_id=run_id)
        return
    batch_size = _int_env("SA_HIST_SCAN_BATCH_SIZE", _DEFAULT_BATCH_SIZE)
    stage_batch_size = _int_env("SA_HIST_STAGE_BATCH_SIZE", _DEFAULT_STAGE_BATCH_SIZE)
    stage_pairs_per_run = _int_env(
        "SA_HIST_STAGE_PAIRS_PER_RUN",
        _DEFAULT_STAGE_PAIRS_PER_RUN,
    )
    statement_timeout_seconds = _historical_statement_timeout_seconds(run_id)
    lock_timeout_seconds = _historical_lock_timeout_seconds(
        statement_timeout_seconds,
        run_id=run_id,
    )
    invocation_budget_seconds = _historical_invocation_budget_seconds(
        statement_timeout_seconds,
        run_id=run_id,
    )
    work_budget = HistoricalWorkBudget(
        deadline=time.monotonic() + invocation_budget_seconds,
        statement_timeout_seconds=statement_timeout_seconds,
        cleanup_reserve_seconds=_CLEANUP_RESERVE_SECONDS,
    )

    def historical_connection_factory() -> Any:
        return get_snowflake_connection(
            session_parameters={
                "STATEMENT_TIMEOUT_IN_SECONDS": statement_timeout_seconds,
                "LOCK_TIMEOUT": lock_timeout_seconds,
                "ABORT_DETACHED_QUERY": True,
            },
        )

    coordinator = HistoricalWriteCoordinator.from_environment()
    lease = coordinator.try_acquire(run_id)
    if lease is None:
        log_info("historical_write_lease_contended", run_id=run_id)
        return
    lease.start_heartbeat()
    try:
        stage_stats = process_historical_stage_requests(
            historical_connection_factory,
            batch_size=stage_batch_size,
            run_id=run_id,
            lease_renewal=lease.renew,
            work_budget=work_budget,
            pairs_per_request=stage_pairs_per_run,
        )
        stats = process_pending_periods(
            historical_connection_factory,
            batch_size=batch_size,
            run_id=run_id,
            lease_renewal=lease.renew,
            work_budget=work_budget,
        )
    except Exception as exc:
        log_error("historical_line_item_scan_failed", run_id=run_id, exc=exc)
        raise
    finally:
        lease.release()
    log_info(
        "historical_line_item_scan_completed",
        run_id=run_id,
        stage_reconciled_count=stage_stats.reconciled_count,
        stage_selected_count=stage_stats.selected_count,
        stage_processed_count=stage_stats.processed_count,
        stage_deferred_count=stage_stats.deferred_count,
        selected_count=stats.selected_count,
        processed_count=stats.processed_count,
        failed_count=stats.failed_count,
        outbox_event_count=stats.outbox_event_count,
    )


__all__ = [
    "HISTORICAL_PERIOD_PAIRS_QUERY",
    "CLAIM_PERIOD_PAIRS_QUERY",
    "RELEASE_PERIOD_PAIR_CLAIM_QUERY",
    "RELEASE_PENDING_PERIOD_PAIR_CLAIMS_QUERY",
    "HistoricalPeriodPair",
    "HistoricalWorkBudget",
    "RuntimeStats",
    "claim_pending_period_pairs",
    "load_pending_period_pairs",
    "main",
    "process_pending_periods",
    "release_pending_period_pair_claims",
    "release_period_pair_claim",
]
