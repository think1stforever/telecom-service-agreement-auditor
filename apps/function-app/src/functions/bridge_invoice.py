import json
import hashlib
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable, Iterable, Mapping

import azure.functions as func

from src.functions.historical_line_items import (
    HistoricalInputError,
    HistoricalPeriod,
    HistoricalQuarantine,
    HistoricalWindowPair,
    SnowflakeHistoricalLedger,
    _parse_datetime,
    build_trailing_window_pairs,
    compare_historical_lines,
    historical_enabled,
    normalize_identity,
)
from src.functions.inventory import inventory_snapshot_matches_invoice_lines
from src.functions.historical_stage_queue import enqueue_historical_stage_request
from src.shared import (
    get_snowflake_connection,
    log_info,
    log_error,
    send_to_dlq,
    start_producer_span,
)


bp = func.Blueprint()

_SOURCE = "bridge_invoice"


_HISTORICAL_INVOICE_QUERY = """
    SELECT INVOICE_ID, VENDOR_ID, ACCOUNT_SCOPE_KEY, PERIOD_START, PERIOD_END,
           LINE_ITEMS, TOTAL_AMOUNT, CURRENCY, BLOB_PATH, SOURCE_EVENT_ID, UPDATED_AT, INGESTED_AT,
           SOURCE_MANIFEST_COMPLETE, EXPECTED_SOURCE_COUNT, OBSERVED_SOURCE_COUNT, SOURCE_MANIFEST_ID,
           SOURCE_WATERMARK_AT
    FROM INVOICES_REF
    WHERE ACCOUNT_SCOPE_KEY = %s
      AND INVOICE_ID <> %s
      AND PERIOD_START IS NOT NULL
      AND PERIOD_END IS NOT NULL
    ORDER BY PERIOD_START, COALESCE(UPDATED_AT, INGESTED_AT) DESC, INVOICE_ID
"""

_HISTORICAL_STAGE_ANCHOR_QUERY = """
    SELECT INVOICE_ID, VENDOR_ID, ACCOUNT_SCOPE_KEY, PERIOD_START, PERIOD_END,
           LINE_ITEMS, TOTAL_AMOUNT, CURRENCY, BLOB_PATH, SOURCE_EVENT_ID, UPDATED_AT, INGESTED_AT,
           SOURCE_MANIFEST_COMPLETE, EXPECTED_SOURCE_COUNT, OBSERVED_SOURCE_COUNT, SOURCE_MANIFEST_ID,
           SOURCE_WATERMARK_AT
    FROM INVOICES_REF
    WHERE ACCOUNT_SCOPE_KEY = %s
      AND LOWER(TRIM(VENDOR_ID)) = %s
      AND PERIOD_START IS NOT NULL
      AND PERIOD_END IS NOT NULL
    ORDER BY PERIOD_START DESC, COALESCE(UPDATED_AT, INGESTED_AT) DESC, INVOICE_ID DESC
    LIMIT 1
"""

_INVENTORY_EVIDENCE_QUERY = """
    SELECT SNAPSHOT_DATE, CIRCUIT_ID, SERVICE_NUMBER
    FROM VENDOR_INVENTORY.SERVICE_INVENTORY
    WHERE ACCOUNT_SCOPE_KEY = %s
      AND LOWER(TRIM(VENDOR)) = %s
      AND SNAPSHOT_DATE >= %s
      AND SNAPSHOT_DATE < %s
    ORDER BY SNAPSHOT_DATE, CIRCUIT_ID, SERVICE_NUMBER
"""


def _stable_hash(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _scope_value(payload: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if value is None:
            value = payload.get(key.upper())
        value = normalize_identity(value)
        if value:
            return value
    return ""


def _row_value(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
    return row.get(key.upper(), row.get(key, default))


def _manifest_value(payload: Mapping[str, Any], *keys: str) -> Any:
    manifest = payload.get("source_manifest") or payload.get("manifest")
    mappings = (manifest, payload) if isinstance(manifest, Mapping) else (payload,)
    for mapping in mappings:
        for key in keys:
            value = mapping.get(key)
            if value is None:
                value = mapping.get(key.upper())
            if value is not None:
                return value
    return None


def _manifest_count(value: Any, field_name: str) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if parsed < 0:
        return None
    return parsed


def _manifest_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = normalize_identity(value)
    if normalized == "true":
        return True
    return False


def _historical_period_sequence(period_start: date) -> int:
    return period_start.year * 12 + period_start.month


def _historical_period(
    payload: Mapping[str, Any],
    source_ref: str,
    *,
    default_watermark: Any = None,
) -> dict[str, Any]:
    raw_lines = payload.get("line_items")
    if isinstance(raw_lines, str):
        try:
            raw_lines = json.loads(raw_lines)
        except json.JSONDecodeError as exc:
            raise HistoricalInputError("line_items must be valid JSON") from exc
    if not isinstance(raw_lines, list):
        raise HistoricalInputError("line_items must be a list")

    raw_watermark = _manifest_value(payload, "source_watermark_at", "watermark_at", "watermark")
    source_evidence_invalid = False
    try:
        watermark = _parse_datetime(raw_watermark) if raw_watermark is not None else None
    except HistoricalInputError:
        watermark = None
        source_evidence_invalid = True
    try:
        parsed_period = HistoricalPeriod.from_value(
            {
                "period_start": payload.get("period_start"),
                "period_end": payload.get("period_end"),
                "watermark_at": watermark,
                "lines": (),
            }
        )
    except HistoricalInputError as exc:
        if "period date" in str(exc):
            raise HistoricalInputError("period_start and period_end must be YYYY-MM-DD") from exc
        raise
    period_start = parsed_period.period_start
    period_end = parsed_period.period_end
    if period_start is None or period_end is None:
        raise HistoricalInputError("period_start and period_end must be YYYY-MM-DD")
    if period_end < period_start:
        raise HistoricalInputError("period_end must not precede period_start")

    invoice_id = normalize_identity(payload.get("invoice_id"))
    manifest_complete = _manifest_bool(
        _manifest_value(
            payload,
            "source_manifest_complete",
            "manifest_complete",
            "complete",
        )
    )
    expected_source_count = _manifest_count(
        _manifest_value(payload, "expected_source_count", "manifest_expected_source_count", "expected_count"),
        "expected_source_count",
    )
    observed_source_count = _manifest_count(
        _manifest_value(payload, "observed_source_count", "manifest_observed_source_count", "observed_count"),
        "observed_source_count",
    )
    source_manifest_id = normalize_identity(
        _manifest_value(payload, "source_manifest_id", "manifest_id", "id") or invoice_id
    ) or None
    lines: list[dict[str, Any]] = []
    for index, raw_line in enumerate(raw_lines):
        if not isinstance(raw_line, Mapping):
            raise HistoricalInputError("line_items entries must be objects")
        line = dict(raw_line)
        line.setdefault(
            "line_ref",
            line.get("line_id")
            or line.get("service_line_id")
            or line.get("service_id")
            or f"{invoice_id}:line:{index}",
        )
        if "unit_cost" not in line:
            line["unit_cost"] = line.get("unit_price", line.get("amount"))
        if "speed_mbps" not in line:
            line["speed_mbps"] = line.get("bandwidth_mbps")
        line.setdefault("source_ref", source_ref)
        line.setdefault("source_system", "invoice_bridge")
        line.setdefault("source_rank", 1)
        if line.get("arrived_at") is None:
            explicit_arrival = _manifest_value(payload, "source_arrived_at", "arrived_at")
            if explicit_arrival is not None and str(explicit_arrival).strip():
                line["arrived_at"] = explicit_arrival
        line.setdefault(
            "source_fingerprint",
            _stable_hash({"invoice_id": invoice_id, "line_index": index, "line": raw_line}),
        )
        lines.append(line)

    period = {
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "period_sequence": _historical_period_sequence(period_start),
        "source_manifest_complete": manifest_complete,
        "expected_source_count": expected_source_count,
        "observed_source_count": observed_source_count,
        "source_manifest_id": source_manifest_id,
        "watermark_at": parsed_period.watermark_at,
        "source_evidence_invalid": source_evidence_invalid,
        "total_amount": payload.get("total_amount"),
        "currency": payload.get("currency", "USD"),
        "lines": lines,
    }
    return period


def _candidate_mapping(cursor: Any, row: Any) -> Mapping[str, Any]:
    if isinstance(row, Mapping):
        return {str(key).upper(): value for key, value in row.items()}
    descriptions = getattr(cursor, "description", None) or ()
    columns = [str(description[0]).upper() for description in descriptions]
    if not columns:
        raise HistoricalInputError("historical invoice query returned no column metadata")
    return dict(zip(columns, row))


def _candidate_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    line_items = _row_value(row, "LINE_ITEMS")
    if isinstance(line_items, str):
        try:
            line_items = json.loads(line_items)
        except json.JSONDecodeError as exc:
            raise HistoricalInputError("staged line_items must be valid JSON") from exc
    return {
        "invoice_id": _row_value(row, "INVOICE_ID"),
        "vendor_id": _row_value(row, "VENDOR_ID"),
        "account_scope_key": _row_value(row, "ACCOUNT_SCOPE_KEY"),
        "period_start": _row_value(row, "PERIOD_START"),
        "period_end": _row_value(row, "PERIOD_END"),
        "line_items": line_items,
        "total_amount": _row_value(row, "TOTAL_AMOUNT"),
        "currency": _row_value(row, "CURRENCY") or "USD",
        "source_watermark_at": _row_value(row, "SOURCE_WATERMARK_AT"),
        "source_arrived_at": _row_value(row, "SOURCE_ARRIVED_AT"),
        "source_manifest_complete": _row_value(row, "SOURCE_MANIFEST_COMPLETE"),
        "expected_source_count": _row_value(row, "EXPECTED_SOURCE_COUNT"),
        "observed_source_count": _row_value(row, "OBSERVED_SOURCE_COUNT"),
        "source_manifest_id": _row_value(row, "SOURCE_MANIFEST_ID"),
    }


def _add_months(month: date, offset: int) -> date:
    year, month_index = divmod(month.year * 12 + month.month - 1 + offset, 12)
    return date(year, month_index + 1, 1)


def _period_document_key(period: HistoricalPeriod) -> tuple[str, str]:
    material = {
        "manifest_id": period.source_manifest_id,
        "lines": [
            {
                "line_ref": line.line_ref,
                "source_ref": line.source_ref,
                "source_fingerprint": line.source_fingerprint,
            }
            for line in period.lines
        ],
    }
    return period.source_manifest_id or "", _stable_hash(material)


def _aggregate_historical_periods(
    periods: Iterable[HistoricalPeriod | Mapping[str, Any]],
) -> tuple[HistoricalPeriod, ...]:
    documents_by_month: dict[date, list[HistoricalPeriod]] = {}
    for raw_period in periods:
        period = HistoricalPeriod.from_value(raw_period)
        if period.period_start is None or period.period_end is None:
            raise HistoricalInputError("historical invoice period requires dates")
        month = date(period.period_start.year, period.period_start.month, 1)
        documents_by_month.setdefault(month, []).append(period)

    aggregated: list[HistoricalPeriod] = []
    for month in sorted(documents_by_month):
        documents = sorted(documents_by_month[month], key=_period_document_key)
        currencies = {period.currency for period in documents}
        if len(currencies) != 1:
            raise HistoricalInputError("invoice documents in a month must use one currency")
        source_count = len(documents)
        expected_counts = [period.expected_source_count for period in documents]
        observed_counts = [period.observed_source_count for period in documents]
        all_totals_present = all(period.total_amount is not None for period in documents)
        total_amount = (
            sum((period.total_amount or Decimal("0")) for period in documents)
            if all_totals_present
            else None
        )
        manifest_material = [
            {
                "manifest_id": period.source_manifest_id,
                "document_key": _period_document_key(period)[1],
            }
            for period in documents
        ]
        lines = []
        for period in documents:
            document_ref = period.source_manifest_id or _period_document_key(period)[1]
            for line in period.lines:
                line = replace(
                    line,
                    source_manifest_id=line.source_manifest_id or document_ref,
                )
                if source_count > 1:
                    line = replace(line, line_ref=f"{document_ref}:{line.line_ref}")
                lines.append(line)
        watermarks = [period.watermark_at for period in documents if period.watermark_at is not None]
        source_window_starts = [
            period.source_window_start for period in documents if period.source_window_start is not None
        ]
        source_window_ends = [
            period.source_window_end for period in documents if period.source_window_end is not None
        ]
        aggregated.append(
            HistoricalPeriod(
                period_start=month,
                period_end=max(period.period_end for period in documents),
                period_sequence=_historical_period_sequence(month),
                lines=tuple(lines),
                source_manifest_complete=all(period.source_manifest_complete for period in documents),
                expected_source_count=(
                    sum(count for count in expected_counts if count is not None)
                    if all(count is not None for count in expected_counts)
                    else None
                ),
                observed_source_count=(
                    sum(count for count in observed_counts if count is not None)
                    if all(count is not None for count in observed_counts)
                    else None
                ),
                watermark_at=max(watermarks) if watermarks else None,
                source_window_start=min(source_window_starts) if source_window_starts else None,
                source_window_end=max(source_window_ends) if source_window_ends else None,
                source_manifest_id="monthly-" + _stable_hash(manifest_material)[:32],
                source_evidence_invalid=any(period.source_evidence_invalid for period in documents),
                total_amount=total_amount,
                currency=currencies.pop(),
            )
        )
    return tuple(aggregated)


def _inventory_snapshot_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _inventory_evidence_months(
    periods: Iterable[HistoricalPeriod],
    inventory_rows: Iterable[Mapping[str, Any]],
) -> tuple[dict[str, Any], ...]:
    rows_by_month: dict[date, list[Mapping[str, Any]]] = {}
    for row in inventory_rows:
        snapshot_date = _inventory_snapshot_date(_row_value(row, "SNAPSHOT_DATE"))
        if snapshot_date is None:
            continue
        month = date(snapshot_date.year, snapshot_date.month, 1)
        rows_by_month.setdefault(month, []).append(row)

    evidence = []
    for period in periods:
        if period.period_start is None:
            continue
        month = date(period.period_start.year, period.period_start.month, 1)
        evidence.append(
            {
                "snapshot_date": month,
                "valid": inventory_snapshot_matches_invoice_lines(period.lines, rows_by_month.get(month, ())),
            }
        )
    return tuple(evidence)


def _historical_pair_id(
    account_scope: str,
    vendor_scope: str,
    prior: HistoricalPeriod | Mapping[str, Any],
    current: HistoricalPeriod | Mapping[str, Any],
) -> str:
    def period_start(value: HistoricalPeriod | Mapping[str, Any]) -> str:
        if isinstance(value, HistoricalPeriod):
            return value.period_start.isoformat() if value.period_start else ""
        raw_start = value["period_start"]
        return raw_start.isoformat() if isinstance(raw_start, date) else str(raw_start)

    material = (
        account_scope,
        vendor_scope,
        period_start(prior),
        period_start(current),
    )
    return "hp_" + _stable_hash(material)[:32]


def _is_transient_historical_lock_error(exc: Exception) -> bool:
    message = str(exc).casefold()
    return "lock has not yet been released" in message and (
        "concurrent transaction" in message
        or ("locked table" in message and "in transaction" in message)
    )


def _commit_historical_pair(
    result: Any,
    *,
    ledger_connection_factory: Callable[[], Any] | None = None,
) -> None:
    SnowflakeHistoricalLedger(ledger_connection_factory or get_snowflake_connection).commit(result)


@dataclass(frozen=True)
class HistoricalStageProgress:
    staged_count: int
    next_period_pair_id: str | None


def _collect_candidate_pairs(
    window_pairs: Iterable[HistoricalWindowPair],
    *,
    run_id: str,
    payload: Mapping[str, Any],
) -> list[tuple[str, HistoricalWindowPair]]:
    account_scope = _scope_value(
        payload,
        "account_scope_key",
        "account_number",
        "account_id",
        "customer_account",
    )
    vendor_scope = _scope_value(payload, "vendor_scope_key", "vendor_id")
    candidate_pairs: list[tuple[str, HistoricalWindowPair]] = []
    for window_pair in window_pairs:
        if window_pair.prior is None or window_pair.current is None:
            log_info(
                "bridge_invoice_historical_insufficient_history",
                run_id=run_id,
                invoice_id=payload.get("invoice_id"),
                current_month=window_pair.current_month.isoformat(),
            )
            continue
        pair_id = _historical_pair_id(
            account_scope,
            vendor_scope,
            window_pair.prior,
            window_pair.current,
        )
        candidate_pairs.append((pair_id, window_pair))
    return candidate_pairs


def _resolve_cursor_slice(
    candidate_pairs: list[tuple[str, HistoricalWindowPair]],
    next_period_pair_id: str | None,
    max_pairs: int | None,
) -> tuple[list[tuple[str, HistoricalWindowPair]], str | None]:
    start_index = 0
    if next_period_pair_id is not None:
        for index, (pair_id, _) in enumerate(candidate_pairs):
            if pair_id == next_period_pair_id:
                start_index = index
                break
        else:
            raise HistoricalInputError("historical stage continuation pair is no longer available")

    effective_limit = len(candidate_pairs) if max_pairs is None else max(1, int(max_pairs))
    selected_pairs = candidate_pairs[start_index:start_index + effective_limit]
    following_index = start_index + len(selected_pairs)
    following_pair_id = (
        candidate_pairs[following_index][0]
        if following_index < len(candidate_pairs)
        else None
    )
    return selected_pairs, following_pair_id


def _stage_historical_pairs(
    cursor: Any,
    payload: Mapping[str, Any],
    *,
    source_ref: str,
    run_id: str,
    processing_watermark: datetime,
    lease_renewal: Callable[[], None] | None = None,
    ledger_connection_factory: Callable[[], Any] | None = None,
    next_period_pair_id: str | None = None,
    max_pairs: int | None = None,
    can_start_pair: Callable[[], bool] | None = None,
) -> HistoricalStageProgress:
    if not historical_enabled():
        return HistoricalStageProgress(0, None)

    account_scope = _scope_value(
        payload,
        "account_scope_key",
        "account_number",
        "account_id",
        "customer_account",
    )
    vendor_scope = _scope_value(payload, "vendor_scope_key", "vendor_id")
    if not account_scope or not vendor_scope:
        log_error(
            "bridge_invoice_historical_skipped_scope",
            run_id=run_id,
            invoice_id=payload.get("invoice_id"),
        )
        return HistoricalStageProgress(0, None)

    try:
        current_period = _historical_period(
            payload,
            source_ref,
            default_watermark=processing_watermark,
        )
    except HistoricalInputError as exc:
        log_error(
            "bridge_invoice_historical_skipped_input",
            run_id=run_id,
            invoice_id=payload.get("invoice_id"),
            reason=str(exc),
        )
        return HistoricalStageProgress(0, None)

    cursor.execute(
        _HISTORICAL_INVOICE_QUERY,
        (account_scope, payload["invoice_id"]),
    )
    documents: list[dict[str, Any]] = [current_period]
    for raw_row in cursor.fetchall() or ():
        try:
            row = _candidate_mapping(cursor, raw_row)
            if _scope_value(row, "vendor_scope_key", "vendor_id") != vendor_scope:
                continue
            candidate = _candidate_payload(row)
            candidate_source = (
                _row_value(row, "BLOB_PATH")
                or _row_value(row, "SOURCE_EVENT_ID")
                or str(candidate["invoice_id"])
            )
            candidate_period = _historical_period(candidate, str(candidate_source))
            documents.append(candidate_period)
        except (HistoricalInputError, TypeError, ValueError, KeyError) as exc:
            log_error(
                "bridge_invoice_historical_candidate_skipped",
                run_id=run_id,
                invoice_id=payload.get("invoice_id"),
                reason=str(exc),
            )

    try:
        periods = _aggregate_historical_periods(documents)
        anchor_month = date.fromisoformat(str(current_period["period_start"])[:10]).replace(day=1)
        window_start = _add_months(anchor_month, -11)
        cursor.execute(
            _INVENTORY_EVIDENCE_QUERY,
            (account_scope, vendor_scope, window_start, _add_months(anchor_month, 1)),
        )
        inventory_rows = tuple(
            _candidate_mapping(cursor, raw_row)
            for raw_row in cursor.fetchall() or ()
        )
        inventory_months = _inventory_evidence_months(periods, inventory_rows)
        window_pairs = build_trailing_window_pairs(
            periods,
            inventory_months,
            anchor_month=anchor_month,
        )
    except (HistoricalInputError, TypeError, ValueError, KeyError) as exc:
        log_error(
            "bridge_invoice_historical_window_skipped",
            run_id=run_id,
            invoice_id=payload.get("invoice_id"),
            reason=str(exc),
        )
        return HistoricalStageProgress(0, None)

    candidate_pairs = _collect_candidate_pairs(
        window_pairs,
        run_id=run_id,
        payload=payload,
    )
    if not candidate_pairs:
        return HistoricalStageProgress(0, None)
    selected_pairs, following_pair_id = _resolve_cursor_slice(
        candidate_pairs,
        next_period_pair_id,
        max_pairs,
    )
    staged_count = 0
    for pair_id, window_pair in selected_pairs:
        if can_start_pair is not None and not can_start_pair():
            return HistoricalStageProgress(staged_count, pair_id)
        try:
            result = compare_historical_lines(
                window_pair.prior,
                window_pair.current,
                account_scope_key=account_scope,
                vendor_scope_key=vendor_scope,
                run_id="hr_" + pair_id[3:],
            )
            result = replace(result, period_pair_id=pair_id, inventory_required=True)
            if window_pair.state == "DATA_PENDING":
                result = replace(
                    result,
                    data_quality_state="DATA_PENDING",
                    findings=(),
                    events=(),
                    quarantines=(
                        *result.quarantines,
                        HistoricalQuarantine(
                            code="DATA_PENDING",
                            reason="inventory_snapshot_missing_or_ambiguous_or_identity_mismatch",
                            identity_key=f"inventory:{window_pair.current_month.isoformat()}",
                            period_start=window_pair.current_month.isoformat(),
                        ),
                    ),
                )
            if lease_renewal is not None:
                lease_renewal()
            _commit_historical_pair(
                result,
                ledger_connection_factory=ledger_connection_factory,
            )
            staged_count += 1
            log_info(
                "bridge_invoice_historical_staged",
                run_id=run_id,
                invoice_id=payload.get("invoice_id"),
                period_pair_id=pair_id,
                state=result.data_quality_state,
            )
        except (HistoricalInputError, TypeError, ValueError, KeyError) as exc:
            log_error(
                "bridge_invoice_historical_stage_skipped",
                run_id=run_id,
                invoice_id=payload.get("invoice_id"),
                period_pair_id=pair_id,
                reason=str(exc),
            )
    return HistoricalStageProgress(staged_count, following_pair_id)


def stage_historical_scope(
    cursor: Any,
    *,
    account_scope_key: str,
    vendor_scope_key: str,
    run_id: str,
    processing_watermark: datetime,
    lease_renewal: Callable[[], None] | None = None,
    ledger_connection_factory: Callable[[], Any] | None = None,
    next_period_pair_id: str | None = None,
    max_pairs: int = 1,
    can_start_pair: Callable[[], bool] | None = None,
) -> HistoricalStageProgress:
    """Build the current rolling window for a queued invoice scope."""
    cursor.execute(
        _HISTORICAL_STAGE_ANCHOR_QUERY,
        (account_scope_key, vendor_scope_key),
    )
    raw_row = cursor.fetchone()
    if raw_row is None:
        raise HistoricalInputError("historical stage request has no invoice anchor")
    row = _candidate_mapping(cursor, raw_row)
    payload = _candidate_payload(row)
    source_ref = (
        _row_value(row, "BLOB_PATH")
        or _row_value(row, "SOURCE_EVENT_ID")
        or str(payload["invoice_id"])
    )
    return _stage_historical_pairs(
        cursor,
        payload,
        source_ref=str(source_ref),
        run_id=run_id,
        processing_watermark=processing_watermark,
        lease_renewal=lease_renewal,
        ledger_connection_factory=ledger_connection_factory,
        next_period_pair_id=next_period_pair_id,
        max_pairs=max_pairs,
        can_start_pair=can_start_pair,
    )


@bp.function_name(name="sa_sub_bridge_invoice")
@bp.blob_trigger(
    arg_name="myblob",
    path="sa-orderforms/incoming/{name}",
    connection="AzureWebJobsStorage",
)
def main(myblob: func.InputStream) -> None:
    run_id = str(uuid.uuid4())
    blob_name = myblob.name
    blob_uri = myblob.uri

    with start_producer_span(
        "bridge_invoice.process_blob",
        attributes={"sa.blob.name": blob_name, "sa.run_id": run_id},
    ):
        if not blob_name.endswith(".json"):
            log_info("bridge_invoice_skipped_non_json", run_id=run_id, blob_name=blob_name)
            return

        try:
            raw = myblob.read()
            if not raw:
                log_error("bridge_invoice_empty_blob", run_id=run_id, blob_name=blob_name)
                send_to_dlq(
                    original_payload={"blob_name": blob_name},
                    source_pipeline=_SOURCE,
                    original_hub=blob_name,
                    failure_reason="empty_blob",
                    sequence_number=None,
                )
                return
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error("bridge_invoice_parse_error", run_id=run_id, blob_name=blob_name, exc=exc)
            send_to_dlq(
                original_payload={"blob_name": blob_name},
                source_pipeline=_SOURCE,
                original_hub=blob_name,
                failure_reason=f"parse_error: {exc}",
                sequence_number=None,
            )
            return

        if not isinstance(payload, dict):
            log_error("bridge_invoice_invalid_type", run_id=run_id, blob_name=blob_name,
                      actual_type=type(payload).__name__)
            send_to_dlq(
                original_payload={"blob_name": blob_name},
                source_pipeline=_SOURCE,
                original_hub=blob_name,
                failure_reason=f"invalid_payload_type: {type(payload).__name__}",
                sequence_number=None,
            )
            return

        missing = [f for f in ("invoice_id", "vendor_id", "total_amount") if f not in payload]
        if missing:
            log_error("bridge_invoice_invalid", run_id=run_id, missing_fields=missing, blob_name=blob_name)
            send_to_dlq(
                original_payload=payload,
                source_pipeline=_SOURCE,
                original_hub=blob_name,
                failure_reason=f"missing_fields: {missing}",
                sequence_number=None,
            )
            return

        account_scope_key = _scope_value(
            payload,
            "account_scope_key",
            "account_number",
            "account_id",
            "customer_account",
        ) or None
        manifest_complete = _manifest_bool(
            _manifest_value(
                payload,
                "source_manifest_complete",
                "manifest_complete",
                "complete",
            )
        )
        expected_source_count = _manifest_count(
            _manifest_value(
                payload,
                "expected_source_count",
                "manifest_expected_source_count",
                "expected_count",
            ),
            "expected_source_count",
        )
        observed_source_count = _manifest_count(
            _manifest_value(
                payload,
                "observed_source_count",
                "manifest_observed_source_count",
                "observed_count",
            ),
            "observed_source_count",
        )
        source_manifest_id = normalize_identity(
            _manifest_value(payload, "source_manifest_id", "manifest_id", "id")
            or payload["invoice_id"]
        ) or None
        raw_source_watermark = _manifest_value(
            payload,
            "source_watermark_at",
            "watermark_at",
            "watermark",
        )
        try:
            source_watermark_at = (
                _parse_datetime(raw_source_watermark)
                if raw_source_watermark is not None and str(raw_source_watermark).strip()
                else None
            )
        except HistoricalInputError:
            source_watermark_at = None
        conn = get_snowflake_connection()
        try:
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN")
                cursor.execute(
                    """
                    MERGE INTO INVOICES_REF t
                    USING (SELECT %s AS invoice_id) s ON t.invoice_id = s.invoice_id
                    WHEN MATCHED THEN UPDATE SET
                        vendor_id = %s, account_scope_key = COALESCE(%s, t.account_scope_key),
                        period_start = %s, period_end = %s,
                        line_items = PARSE_JSON(%s), total_amount = %s,
                        currency = %s, source_event_id = %s, blob_path = %s,
                        source_manifest_complete = %s, expected_source_count = %s,
                        observed_source_count = %s, source_manifest_id = %s,
                        source_watermark_at = %s,
                        ingested_at = CURRENT_TIMESTAMP(), updated_at = CURRENT_TIMESTAMP()
                    WHEN NOT MATCHED THEN INSERT
                        (invoice_id, vendor_id, account_scope_key, period_start, period_end,
                         line_items, total_amount, currency, source_event_id, blob_path,
                         source_manifest_complete, expected_source_count, observed_source_count,
                         source_manifest_id, source_watermark_at, ingested_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, PARSE_JSON(%s), %s, %s, %s, %s,
                           %s, %s, %s, %s, %s,
                           CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP())
                    """,
                    (
                        payload["invoice_id"],
                        payload["vendor_id"],
                        account_scope_key,
                        payload.get("period_start"),
                        payload.get("period_end"),
                        json.dumps(payload.get("line_items", [])),
                        payload["total_amount"],
                        payload.get("currency", "USD"),
                        blob_name,
                        blob_uri,
                        manifest_complete,
                        expected_source_count,
                        observed_source_count,
                        source_manifest_id,
                        source_watermark_at,
                        payload["invoice_id"],
                        payload["vendor_id"],
                        account_scope_key,
                        payload.get("period_start"),
                        payload.get("period_end"),
                        json.dumps(payload.get("line_items", [])),
                        payload["total_amount"],
                        payload.get("currency", "USD"),
                        blob_name,
                        blob_uri,
                        manifest_complete,
                        expected_source_count,
                        observed_source_count,
                        source_manifest_id,
                        source_watermark_at,
                    ),
                )
                if historical_enabled() and account_scope_key:
                    enqueue_historical_stage_request(
                        cursor,
                        account_scope_key=account_scope_key,
                        vendor_scope_key=normalize_identity(payload["vendor_id"]),
                    )
                cursor.execute("COMMIT")
                log_info(
                    "invoice_bridged",
                    run_id=run_id,
                    invoice_id=payload["invoice_id"],
                    blob_name=blob_name,
                )
            except Exception as exc:
                try:
                    cursor.execute("ROLLBACK")
                except Exception as rollback_exc:
                    log_error(
                        "bridge_invoice_rollback_error",
                        run_id=run_id,
                        blob_name=blob_name,
                        exc=rollback_exc,
                    )
                log_error("bridge_invoice_write_error", run_id=run_id, blob_name=blob_name, exc=exc)
                send_to_dlq(
                    original_payload=payload,
                    source_pipeline=_SOURCE,
                    original_hub=blob_name,
                    failure_reason=f"snowflake_write_error: {exc}",
                    sequence_number=None,
                )
            finally:
                cursor.close()
        finally:
            conn.close()
