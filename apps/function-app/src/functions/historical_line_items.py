"""Deterministic, disabled-by-default historical invoice line comparison.

This module intentionally contains no Azure, Cortex, or model calls.  It is a
pure comparison surface plus an in-memory ledger used by the isolated
orchestration wrapper and its tests.  A Snowflake repository can persist the
same records through the parameterized SQL helpers below.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import unicodedata
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence

from src.shared import require_resolved_env


LEDGER_CONTRACT_VERSION = "SA-HIST-01-CAND-1.0.0"
COMPARATOR_CONTRACT_VERSION = LEDGER_CONTRACT_VERSION
OUTPUT_CONTRACT_VERSION = "SA-HIST-OUT-CAND-1.0.0"
RULE_VERSION = "SA-HIST-00-CAND-1.0.0"
NORMALIZER_VERSION = "SA-HIST-NORM-1.0.0"
SCHEMA_VERSION = "SA-HIST-SCHEMA-CAND-1.0.0"
MAX_SERVICE_LINES = 10_000
MAX_FINDINGS = 10_000
MAX_EVENTS = 10_000
MAX_EVENT_BYTES = 10 * 1024 * 1024
# Bound each set-based MERGE so its VALUES clause stays within statement and bind limits.
SOURCE_LINE_MERGE_CHUNK_SIZE = 500
WATERMARK_DELAY = timedelta(hours=72)
DECIMAL_ZERO = Decimal("0")
SPEED_FLOOR = Decimal("1.00")
COST_FLOOR = Decimal("0.0100")
SPEED_PERCENT = Decimal("0.05")
COST_PERCENT = Decimal("0.01")
SPEED_QUANTUM = Decimal("0.01")
COST_QUANTUM = Decimal("0.0001")
ALLOWED_LINE_CLASSES = frozenset({"SERVICE"})
NON_COMPARISON_LINE_CLASSES = frozenset({"ADJUSTMENT"})
NON_COMPARISON_CHARGE_TYPES = frozenset({"ADJUSTMENT", "CREDIT", "NRC", "REVERSAL"})
APPROVED_CURRENCIES = frozenset({"USD"})
FINAL_FINDING_TYPES = frozenset({"MISSING", "NEW_ITEM_ADDED", "CHANGE_IN_SPEED_OR_COST"})
REVIEW_OWNER_ROLE = "service-agreements-finance-review-owner"
TERMINAL_STATES = frozenset(
    {
        "COMPLETE",
        "DATA_PENDING",
        "INSUFFICIENT_HISTORY",
        "AMBIGUOUS_IDENTITY",
        "SOURCE_CONFLICT",
        "UNAVAILABLE_EVIDENCE",
        "LATE_DATA_OUTSIDE_WINDOW",
        "QUARANTINED",
        "DISABLED",
        "ROLLED_BACK",
    }
)
OUTPUT_FORBIDDEN_KEYS = frozenset(
    {
        "raw_invoice",
        "invoice_text",
        "extraction_text",
        "prompt",
        "model_reasoning",
        "payment",
        "payment_amount",
        "payment_info",
        "address",
        "secret",
        "secret_name",
        "sas",
        "sas_url",
        "api_key",
        "access_token",
        "raw_payload",
        "raw_source",
        "extraction",
        "reasoning",
        "prompt_text",
        "restricted_field",
    }
)
DISABLED_PSEUDONYM_KEY = b"sa-hist-disabled-output-v1"


class HistoricalInputError(ValueError):
    """Raised for malformed input that cannot be safely compared."""


ComparatorInputError = HistoricalInputError


class AtomicCommitError(RuntimeError):
    """Raised when a ledger transaction is rolled back before publication."""


def normalize_identity(value: Any) -> str:
    """Apply the approved deterministic identity normalization."""

    if value is None:
        return ""
    normalized = unicodedata.normalize("NFKC", str(value)).strip().casefold()
    normalized = re.sub(r"[\s:/|_-]+", "-", normalized)
    return normalized


def _parse_decimal(value: Any, field_name: str) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise HistoricalInputError(f"{field_name} must be numeric")
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise HistoricalInputError(f"{field_name} must be numeric") from exc
    if not parsed.is_finite():
        raise HistoricalInputError(f"{field_name} must be finite")
    return parsed


def _parse_integer(value: Any, field_name: str, *, nonnegative: bool = False) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise HistoricalInputError(f"{field_name} must be an integer")
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HistoricalInputError(f"{field_name} must be an integer") from exc
    if not parsed.is_finite() or parsed != parsed.to_integral_value():
        raise HistoricalInputError(f"{field_name} must be an integer")
    result = int(parsed)
    if nonnegative and result < 0:
        raise HistoricalInputError(f"{field_name} must not be negative")
    return result


def _parse_nonnegative_measurement(value: Any, field_name: str, quantum: Decimal) -> Decimal | None:
    parsed = _parse_decimal(value, field_name)
    if parsed is None:
        return None
    if parsed < DECIMAL_ZERO:
        raise HistoricalInputError(f"{field_name} must not be negative")
    return parsed.quantize(quantum, rounding=ROUND_HALF_UP)


def _parse_signed_measurement(value: Any, field_name: str, quantum: Decimal) -> Decimal | None:
    parsed = _parse_decimal(value, field_name)
    return None if parsed is None else parsed.quantize(quantum, rounding=ROUND_HALF_UP)


def _parse_unit_cost(value: Any, line_class: str) -> Decimal | None:
    if line_class in NON_COMPARISON_LINE_CLASSES:
        return _parse_signed_measurement(value, "unit_cost", COST_QUANTUM)
    return _parse_nonnegative_measurement(value, "unit_cost", COST_QUANTUM)


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, datetime.min.time())
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise HistoricalInputError("timestamp must be ISO-8601") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise HistoricalInputError("period date must be YYYY-MM-DD") from exc


def _stable_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _masked_scope_ref(value: str, key: bytes | None = None) -> str:
    return hmac.new(
        _pseudonym_key() if key is None else key,
        normalize_identity(value).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]


def _public_scope_ref(value: Any) -> str | None:
    normalized = normalize_identity(value)
    if not normalized:
        return None
    return _masked_scope_ref(normalized)


def _pseudonym_key() -> bytes:
    configured = (os.environ.get("SA_HIST_PSEUDONYM_KEY") or "").strip()
    unresolved = configured.casefold().startswith("@microsoft.keyvault(")
    if configured and not unresolved:
        return configured.encode("utf-8")
    if historical_enabled():
        return require_resolved_env("SA_HIST_PSEUDONYM_KEY").encode("utf-8")
    return DISABLED_PSEUDONYM_KEY


def _pseudonym_keys() -> tuple[bytes, ...]:
    """Return the active key followed by explicitly configured rotation keys."""

    current = _pseudonym_key()
    configured_previous = [
        value.strip()
        for name in ("SA_HIST_PSEUDONYM_KEY_PREVIOUS", "SA_HIST_PSEUDONYM_KEYS")
        for value in (os.environ.get(name) or "").replace(";", ",").split(",")
        if value.strip()
    ]
    keys = [current]
    for name in ("SA_HIST_PSEUDONYM_KEY_PREVIOUS", "SA_HIST_PSEUDONYM_KEYS"):
        configured = (os.environ.get(name) or "").strip()
        if configured.casefold().startswith("@microsoft.keyvault("):
            require_resolved_env(name)
    for value in configured_previous:
        if value.casefold().startswith("@microsoft.keyvault("):
            raise ValueError("configured previous historical pseudonym key is unresolved")
        key = value.encode("utf-8")
        if key not in keys:
            keys.append(key)
    return tuple(keys)


def mask_scope_refs(value: str) -> tuple[str, ...]:
    """Return the public aliases accepted during a bounded key rotation window."""

    return tuple(_masked_scope_ref(value, key) for key in _pseudonym_keys())


def mask_scope_ref(value: str) -> str:
    """Return the stable public pseudonym used for a restricted scope value."""

    return _masked_scope_ref(value)


def _decimal_output(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def speed_tolerance(previous_speed: Any) -> Decimal:
    previous = _parse_decimal(previous_speed, "previous_speed") or DECIMAL_ZERO
    percentage = (abs(previous) * SPEED_PERCENT).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return max(SPEED_FLOOR, percentage)


def cost_tolerance(previous_cost: Any) -> Decimal:
    previous = _parse_decimal(previous_cost, "previous_unit_cost") or DECIMAL_ZERO
    percentage = (abs(previous) * COST_PERCENT).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return max(COST_FLOOR, percentage)


def _line_ref(value: Any) -> str:
    normalized = normalize_identity(value)
    if not normalized:
        raise HistoricalInputError("line_ref is required")
    return normalized


@dataclass(frozen=True)
class HistoricalLine:
    line_ref: str
    service_id: str | None = None
    circuit_id: str | None = None
    product_type: str | None = None
    location_a: str | None = None
    location_z: str | None = None
    service_sequence: str | None = None
    line_class: str = "SERVICE"
    speed_mbps: Decimal | None = None
    unit_cost: Decimal | None = None
    currency: str | None = "USD"
    source_ref: str | None = None
    source_system: str | None = None
    source_fingerprint: str | None = None
    effective_at: datetime | None = None
    arrived_at: datetime | None = None
    source_rank: int = 3
    source_header_id: str | None = None
    source_manifest_id: str | None = None
    charge_type: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "line_ref", _line_ref(self.line_ref))
        for field_name in (
            "service_id",
            "circuit_id",
            "product_type",
            "location_a",
            "location_z",
            "service_sequence",
            "source_ref",
            "source_system",
            "source_fingerprint",
            "source_header_id",
            "source_manifest_id",
        ):
            value = normalize_identity(getattr(self, field_name)) or None
            object.__setattr__(self, field_name, value)
        object.__setattr__(self, "line_class", normalize_identity(self.line_class or "SERVICE").upper())
        object.__setattr__(
            self,
            "charge_type",
            normalize_identity(self.charge_type).upper()
            or ("ADJUSTMENT" if self.line_class == "ADJUSTMENT" else "MRC"),
        )
        object.__setattr__(self, "speed_mbps", _parse_nonnegative_measurement(
            self.speed_mbps, "speed_mbps", SPEED_QUANTUM
        ))
        object.__setattr__(self, "unit_cost", _parse_unit_cost(self.unit_cost, self.line_class))
        object.__setattr__(self, "currency", normalize_identity(self.currency or "USD").upper() or None)
        object.__setattr__(self, "effective_at", _parse_datetime(self.effective_at))
        object.__setattr__(self, "arrived_at", _parse_datetime(self.arrived_at))
        source_rank = _parse_integer(self.source_rank, "source_rank")
        if source_rank not in {1, 2, 3}:
            raise HistoricalInputError("source_rank must be one of the approved precedence ranks")
        object.__setattr__(self, "source_rank", source_rank)

    @classmethod
    def from_value(cls, value: HistoricalLine | Mapping[str, Any]) -> HistoricalLine:
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise HistoricalInputError("line item must be an object")
        aliases = {
            "line_id": "line_ref",
            "service_line_id": "line_ref",
            "service_sequence_no": "service_sequence",
            "location_from": "location_a",
            "location_to": "location_z",
            "speed": "speed_mbps",
            "cost": "unit_cost",
            "price": "unit_cost",
            "source_id": "source_ref",
            "header_id": "source_header_id",
        }
        values = {aliases.get(key, key): value for key, value in value.items()}
        line_class = normalize_identity(values.get("line_class") or "SERVICE").upper()
        source_ref = normalize_identity(values.get("source_ref")) or None
        source_system = normalize_identity(values.get("source_system")) or None
        source_fingerprint = normalize_identity(values.get("source_fingerprint")) or None
        source_header_id = normalize_identity(values.get("source_header_id")) or None
        source_manifest_id = normalize_identity(
            values.get("source_manifest_id") or values.get("manifest_id")
        ) or None
        currency = normalize_identity(values.get("currency") or "USD").upper() or None
        raw_source_rank = values.get("source_rank")
        source_rank = 3 if raw_source_rank is None or raw_source_rank == "" else _parse_integer(
            raw_source_rank, "source_rank"
        )
        if source_rank not in {1, 2, 3}:
            raise HistoricalInputError("source_rank must be one of the approved precedence ranks")
        return cls(
            line_ref=_line_ref(values.get("line_ref")),
            service_id=normalize_identity(values.get("service_id")) or None,
            circuit_id=normalize_identity(values.get("circuit_id")) or None,
            product_type=normalize_identity(values.get("product_type")) or None,
            location_a=normalize_identity(values.get("location_a")) or None,
            location_z=normalize_identity(values.get("location_z")) or None,
            service_sequence=normalize_identity(values.get("service_sequence")) or None,
            line_class=line_class,
            charge_type=normalize_identity(values.get("charge_type")).upper() or None,
            speed_mbps=_parse_nonnegative_measurement(
                values.get("speed_mbps"), "speed_mbps", SPEED_QUANTUM
            ),
            unit_cost=_parse_unit_cost(values.get("unit_cost"), line_class),
            currency=currency,
            source_ref=source_ref,
            source_system=source_system,
            source_fingerprint=source_fingerprint,
            source_header_id=source_header_id,
            source_manifest_id=source_manifest_id,
            effective_at=_parse_datetime(values.get("effective_at")),
            arrived_at=_parse_datetime(values.get("arrived_at", values.get("ingested_at"))),
            source_rank=source_rank,
        )


LineItem = HistoricalLine


@dataclass(frozen=True)
class HistoricalPeriod:
    period_start: date | None
    period_end: date | None
    lines: tuple[HistoricalLine, ...] = ()
    period_sequence: int | None = None
    source_manifest_complete: bool = True
    expected_source_count: int | None = None
    observed_source_count: int | None = None
    watermark_at: datetime | None = None
    source_window_start: datetime | None = None
    source_window_end: datetime | None = None
    source_manifest_id: str | None = None
    source_manifest_ids: tuple[str, ...] = ()
    source_headers: tuple[Mapping[str, Any], ...] = ()
    source_evidence_invalid: bool = False
    total_amount: Decimal | None = None
    currency: str | None = "USD"

    def __post_init__(self) -> None:
        object.__setattr__(self, "period_start", _parse_date(self.period_start))
        object.__setattr__(self, "period_end", _parse_date(self.period_end))
        object.__setattr__(
            self,
            "lines",
            tuple(HistoricalLine.from_value(line) for line in self.lines),
        )
        object.__setattr__(self, "period_sequence", _parse_integer(self.period_sequence, "period_sequence"))
        object.__setattr__(
            self,
            "expected_source_count",
            _parse_integer(self.expected_source_count, "expected_source_count", nonnegative=True),
        )
        object.__setattr__(
            self,
            "observed_source_count",
            _parse_integer(self.observed_source_count, "observed_source_count", nonnegative=True),
        )
        object.__setattr__(self, "watermark_at", _parse_datetime(self.watermark_at))
        object.__setattr__(self, "source_window_start", _parse_datetime(self.source_window_start))
        object.__setattr__(self, "source_window_end", _parse_datetime(self.source_window_end))
        normalized_headers = tuple(
            dict(header) for header in self.source_headers if isinstance(header, Mapping)
        )
        manifest_ids = [
            normalize_identity(value)
            for value in self.source_manifest_ids
            if normalize_identity(value)
        ]
        manifest_ids.extend(
            normalize_identity(header.get("manifest_id"))
            for header in normalized_headers
            if normalize_identity(header.get("manifest_id"))
        )
        if self.source_manifest_id:
            normalized_manifest_id = normalize_identity(self.source_manifest_id)
            if normalized_manifest_id and normalized_manifest_id not in manifest_ids:
                manifest_ids.append(normalized_manifest_id)
        manifest_ids = sorted(set(manifest_ids))
        object.__setattr__(self, "source_manifest_ids", tuple(manifest_ids))
        object.__setattr__(
            self,
            "source_manifest_id",
            manifest_ids[0] if len(manifest_ids) == 1 else None,
        )
        object.__setattr__(
            self,
            "source_headers",
            normalized_headers,
        )
        object.__setattr__(self, "source_evidence_invalid", bool(self.source_evidence_invalid))
        object.__setattr__(self, "total_amount", _parse_decimal(self.total_amount, "total_amount"))
        object.__setattr__(self, "currency", normalize_identity(self.currency or "USD").upper() or None)

    @classmethod
    def from_value(
        cls,
        value: HistoricalPeriod | Mapping[str, Any] | Sequence[Any],
        *,
        default_start: Any = None,
        default_end: Any = None,
        default_sequence: int | None = None,
        default_watermark: Any = None,
        default_manifest_complete: bool | None = None,
        default_expected_source_count: int | None = None,
        default_observed_source_count: int | None = None,
    ) -> HistoricalPeriod:
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            raw_lines = value.get("lines", value.get("line_items", ()))
            if raw_lines is None:
                raw_lines = ()
            values = value
            metadata_defaults = {
                "source_manifest_complete": default_manifest_complete,
                "expected_source_count": default_expected_source_count,
                "observed_source_count": default_observed_source_count,
            }
        else:
            raw_lines = value
            values = {}
            metadata_defaults = {
                "source_manifest_complete": default_manifest_complete,
                "expected_source_count": default_expected_source_count,
                "observed_source_count": default_observed_source_count,
            }
        manifest = values.get("manifest")
        if not isinstance(manifest, Mapping):
            manifest = {}

        def value_for(*keys: str, default: Any = None) -> Any:
            for key in keys:
                if key in values:
                    return values[key]
            for key in keys:
                if key in manifest:
                    return manifest[key]
            return default

        if isinstance(raw_lines, (str, bytes)) or not isinstance(raw_lines, Sequence):
            raise HistoricalInputError("period lines must be a sequence")
        lines = tuple(HistoricalLine.from_value(item) for item in raw_lines)
        start = _parse_date(value_for("period_start", "start", default=default_start))
        end = _parse_date(value_for("period_end", "end", default=default_end))
        expected = value_for(
            "expected_source_count",
            "expected",
            default=metadata_defaults["expected_source_count"],
        )
        observed = value_for(
            "observed_source_count",
            "observed",
            default=metadata_defaults["observed_source_count"],
        )
        expected_count = _parse_integer(expected, "expected_source_count", nonnegative=True)
        observed_count = _parse_integer(observed, "observed_source_count", nonnegative=True)
        watermark = _parse_datetime(value_for("watermark_at", "watermark", default=default_watermark))
        manifest_id = normalize_identity(value_for("source_manifest_id")) or None
        raw_manifest_ids = value_for("source_manifest_ids", default=())
        if isinstance(raw_manifest_ids, str):
            raw_manifest_ids = (raw_manifest_ids,)
        if not isinstance(raw_manifest_ids, Sequence) or isinstance(raw_manifest_ids, (bytes, bytearray)):
            raw_manifest_ids = ()
        source_headers = values.get("source_headers", ())
        if isinstance(source_headers, Mapping):
            source_headers = (source_headers,)
        if not isinstance(source_headers, Sequence) or isinstance(source_headers, (str, bytes, bytearray)):
            source_headers = ()
        currency = normalize_identity(values.get("currency") or "USD").upper() or None
        manifest_complete = value_for(
            "source_manifest_complete",
            "complete",
            default=metadata_defaults["source_manifest_complete"],
        )
        if manifest_complete is None:
            manifest_complete = False
        if not isinstance(manifest_complete, bool):
            normalized_manifest = normalize_identity(manifest_complete)
            if normalized_manifest in {"true", "false"}:
                manifest_complete = normalized_manifest == "true"
            else:
                raise HistoricalInputError("source_manifest_complete must be boolean")
        raw_sequence = value_for("period_sequence", "sequence", default=default_sequence)
        period_sequence = _parse_integer(raw_sequence, "period_sequence")
        return cls(
            period_start=start,
            period_end=end,
            lines=lines,
            period_sequence=period_sequence,
            source_manifest_complete=bool(manifest_complete),
            expected_source_count=expected_count,
            observed_source_count=observed_count,
            watermark_at=watermark,
            source_window_start=_parse_datetime(values.get("source_window_start")),
            source_window_end=_parse_datetime(values.get("source_window_end")),
            source_manifest_id=manifest_id,
            source_manifest_ids=tuple(raw_manifest_ids),
            source_headers=tuple(source_headers),
            source_evidence_invalid=bool(values.get("source_evidence_invalid", False)),
            total_amount=_parse_decimal(values.get("total_amount"), "total_amount"),
            currency=currency,
        )


ComparisonPeriod = HistoricalPeriod
PeriodInput = HistoricalPeriod


@dataclass(frozen=True)
class HistoricalWindowPair:
    prior_month: date
    current_month: date
    prior: HistoricalPeriod | None
    current: HistoricalPeriod | None
    state: str


def _month_start(value: Any, field_name: str) -> date:
    parsed = _parse_date(value)
    if parsed is None:
        raise HistoricalInputError(f"{field_name} is required")
    return date(parsed.year, parsed.month, 1)


def _add_months(month: date, offset: int) -> date:
    year, month_index = divmod(month.year * 12 + month.month - 1 + offset, 12)
    return date(year, month_index + 1, 1)


def _inventory_snapshot_month(value: Any) -> tuple[date, bool]:
    if not isinstance(value, Mapping):
        return _month_start(value, "inventory snapshot month"), True

    month = _month_start(value.get("snapshot_date"), "inventory snapshot month")
    valid = value.get("valid", True)
    if isinstance(valid, bool):
        return month, valid
    normalized = normalize_identity(valid)
    if normalized in {"true", "false"}:
        return month, normalized == "true"
    raise HistoricalInputError("inventory snapshot valid must be boolean")


def build_trailing_window_pairs(
    periods: Iterable[HistoricalPeriod | Mapping[str, Any]],
    inventory_months: Iterable[Any],
    *,
    anchor_month: Any,
    window_months: int = 12,
) -> tuple[HistoricalWindowPair, ...]:
    """Build consecutive invoice comparisons with required current-month inventory evidence."""

    if window_months < 2:
        raise HistoricalInputError("window_months must be at least 2")

    anchor = _month_start(anchor_month, "anchor_month")
    periods_by_month: dict[date, HistoricalPeriod] = {}
    for raw_period in periods:
        period = HistoricalPeriod.from_value(raw_period)
        month = _month_start(period.period_start, "period_start")
        if month in periods_by_month:
            raise HistoricalInputError(f"duplicate invoice period for {month.isoformat()}")
        periods_by_month[month] = period

    inventory_counts: dict[date, int] = {}
    inventory_is_valid: dict[date, bool] = {}
    for raw_month in inventory_months:
        month, valid = _inventory_snapshot_month(raw_month)
        inventory_counts[month] = inventory_counts.get(month, 0) + 1
        inventory_is_valid[month] = inventory_is_valid.get(month, True) and valid

    first_month = _add_months(anchor, -(window_months - 1))
    pairs: list[HistoricalWindowPair] = []
    for index in range(1, window_months):
        prior_month = _add_months(first_month, index - 1)
        current_month = _add_months(first_month, index)
        prior = periods_by_month.get(prior_month)
        current = periods_by_month.get(current_month)
        if prior is None or current is None:
            state = "INSUFFICIENT_HISTORY"
        elif inventory_counts.get(current_month) != 1 or not inventory_is_valid.get(current_month, False):
            state = "DATA_PENDING"
        else:
            state = "READY"
        pairs.append(
            HistoricalWindowPair(
                prior_month=prior_month,
                current_month=current_month,
                prior=prior,
                current=current,
                state=state,
            )
        )
    return tuple(pairs)


@dataclass(frozen=True)
class HistoricalQuarantine:
    code: str
    reason: str
    line_refs: tuple[str, ...] = ()
    identity_key: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    candidate_count: int | None = None
    candidate_summaries: tuple[Mapping[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "reason": self.reason,
            "line_refs": list(self.line_refs),
            "identity_key": self.identity_key,
            "period_start": self.period_start,
            "period_end": self.period_end,
            "candidate_count": self.candidate_count,
            "candidate_summaries": [dict(summary) for summary in self.candidate_summaries],
        }


def _late_data_quarantines(period: HistoricalPeriod) -> tuple[HistoricalQuarantine, ...]:
    if period.watermark_at is None:
        return ()
    late_cutoff = period.watermark_at + WATERMARK_DELAY
    outside_window = tuple(
        line.line_ref
        for line in period.lines
        if line.arrived_at is not None and line.arrived_at > late_cutoff
    )
    if not outside_window:
        return ()
    return (
        HistoricalQuarantine(
            code="LATE_DATA_OUTSIDE_WINDOW",
            reason="line_arrived_after_watermark_grace",
            line_refs=tuple(sorted(outside_window)),
            period_start=_period_label(period.period_start),
            period_end=_period_label(period.period_end),
        ),
    )


Quarantine = HistoricalQuarantine


@dataclass(frozen=True)
class HistoricalFinding:
    finding_id: str
    natural_key: str
    account_scope_key: str
    vendor_scope_key: str
    prior_period_start: str
    current_period_start: str
    prior_period_end: str
    current_period_end: str
    identity_key: str
    identity_method: str
    identity_evidence: Mapping[str, Any]
    line_ref: str
    finding_type: str
    rule_code: str
    previous_speed_mbps: Decimal | None
    current_speed_mbps: Decimal | None
    speed_delta_mbps: Decimal | None
    speed_tolerance_mbps: Decimal | None
    previous_unit_cost: Decimal | None
    current_unit_cost: Decimal | None
    unit_cost_delta: Decimal | None
    unit_cost_tolerance: Decimal | None
    previous_currency: str | None
    current_currency: str | None
    prior_source_ref: str | None
    current_source_ref: str | None
    source_fingerprint: str
    match_confidence: Decimal
    data_quality_state: str
    severity: str
    review_status: str = "OPEN"
    review_owner_role: str | None = REVIEW_OWNER_ROLE
    review_comment: str | None = None
    supersedes_finding_id: str | None = None
    superseded_by_finding_id: str | None = None
    affects_payment: bool = False
    rule_version: str = RULE_VERSION
    normalizer_version: str = NORMALIZER_VERSION
    ledger_contract_version: str = LEDGER_CONTRACT_VERSION
    comparison_run_id: str = ""
    source_refs_are_masked: bool = False
    public_refs_are_masked: bool = False

    @property
    def speed_changed(self) -> bool:
        return (
            self.speed_delta_mbps is not None
            and self.speed_tolerance_mbps is not None
            and abs(self.speed_delta_mbps) > self.speed_tolerance_mbps
        )

    @property
    def cost_changed(self) -> bool:
        return (
            self.unit_cost_delta is not None
            and self.unit_cost_tolerance is not None
            and abs(self.unit_cost_delta) > self.unit_cost_tolerance
        )

    def ledger_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "natural_key": self.natural_key,
            "account_scope_key": self.account_scope_key,
            "vendor_scope_key": self.vendor_scope_key,
            "prior_period_start": self.prior_period_start,
            "current_period_start": self.current_period_start,
            "prior_period_end": self.prior_period_end,
            "current_period_end": self.current_period_end,
            "identity_key": self.identity_key,
            "identity_method": self.identity_method,
            "identity_evidence": dict(self.identity_evidence),
            "line_ref": self.line_ref,
            "finding_type": self.finding_type,
            "rule_code": self.rule_code,
            "previous_speed_mbps": _decimal_output(self.previous_speed_mbps),
            "current_speed_mbps": _decimal_output(self.current_speed_mbps),
            "speed_delta_mbps": _decimal_output(self.speed_delta_mbps),
            "speed_tolerance_mbps": _decimal_output(self.speed_tolerance_mbps),
            "speed_changed": self.speed_changed,
            "previous_unit_cost": _decimal_output(self.previous_unit_cost),
            "current_unit_cost": _decimal_output(self.current_unit_cost),
            "unit_cost_delta": _decimal_output(self.unit_cost_delta),
            "unit_cost_tolerance": _decimal_output(self.unit_cost_tolerance),
            "cost_changed": self.cost_changed,
            "previous_currency": self.previous_currency,
            "current_currency": self.current_currency,
            "prior_source_ref": self.prior_source_ref,
            "current_source_ref": self.current_source_ref,
            "source_fingerprint": self.source_fingerprint,
            "match_confidence": _decimal_output(self.match_confidence),
            "data_quality_state": self.data_quality_state,
            "severity": self.severity,
            "review_status": self.review_status,
            "review_owner_role": self.review_owner_role,
            "review_comment": self.review_comment,
            "supersedes_finding_id": self.supersedes_finding_id,
            "superseded_by_finding_id": self.superseded_by_finding_id,
            "affects_payment": False,
            "rule_version": self.rule_version,
            "normalizer_version": self.normalizer_version,
            "ledger_contract_version": self.ledger_contract_version,
            "comparison_run_id": self.comparison_run_id,
        }

    def to_dict(self) -> dict[str, Any]:
        identity_evidence = {
            key: (
                _public_scope_ref(value)
                if key in {"identity_key", "prior_line_ref", "current_line_ref"}
                else value
            )
            for key, value in self.identity_evidence.items()
        }
        return {
            "finding_id": self.finding_id,
            "natural_key": self.natural_key,
            "account_scope_key": _public_scope_ref(self.account_scope_key),
            "vendor_scope_key": _public_scope_ref(self.vendor_scope_key),
            "prior_period_start": self.prior_period_start,
            "current_period_start": self.current_period_start,
            "prior_period_end": self.prior_period_end,
            "current_period_end": self.current_period_end,
            "identity_key": _public_scope_ref(self.identity_key),
            "identity_method": self.identity_method,
            "identity_evidence": identity_evidence,
            "line_ref": _public_scope_ref(self.line_ref),
            "finding_type": self.finding_type,
            "rule_code": self.rule_code,
            "previous_speed_mbps": _decimal_output(self.previous_speed_mbps),
            "current_speed_mbps": _decimal_output(self.current_speed_mbps),
            "speed_delta_mbps": _decimal_output(self.speed_delta_mbps),
            "speed_tolerance_mbps": _decimal_output(self.speed_tolerance_mbps),
            "speed_changed": self.speed_changed,
            "previous_unit_cost": _decimal_output(self.previous_unit_cost),
            "current_unit_cost": _decimal_output(self.current_unit_cost),
            "unit_cost_delta": _decimal_output(self.unit_cost_delta),
            "unit_cost_tolerance": _decimal_output(self.unit_cost_tolerance),
            "cost_changed": self.cost_changed,
            "previous_currency": self.previous_currency,
            "current_currency": self.current_currency,
            "prior_source_ref": _public_scope_ref(self.prior_source_ref),
            "current_source_ref": _public_scope_ref(self.current_source_ref),
            "source_fingerprint": self.source_fingerprint,
            "match_confidence": _decimal_output(self.match_confidence),
            "data_quality_state": self.data_quality_state,
            "severity": self.severity,
            "affects_payment": False,
            "comparison_run_id": self.comparison_run_id,
            "review_status": self.review_status,
            "review_owner_role": self.review_owner_role,
            "contract_version": OUTPUT_CONTRACT_VERSION,
        }

    def output_dict(self) -> dict[str, Any]:
        """Return the allowlisted output projection, with no restricted fields."""

        def unavailable(reason: str) -> dict[str, str]:
            return {"status": "UNAVAILABLE_EVIDENCE", "reason": reason}

        def public_value(value: Decimal | None, reason: str) -> str | dict[str, str]:
            return _decimal_output(value) if value is not None else unavailable(reason)

        def public_source_ref(value: str | None, reason: str) -> str | dict[str, str]:
            if not value:
                return unavailable(reason)
            if (
                (self.source_refs_are_masked or self.public_refs_are_masked)
                and re.fullmatch(r"[0-9a-f]{16}", value)
            ):
                return value
            return _masked_scope_ref(value)

        def public_ref(value: str, reason: str) -> str:
            if (
                self.public_refs_are_masked
                and re.fullmatch(r"[0-9a-f]{16}", value)
            ):
                return value
            return _masked_scope_ref(value)

        prior_missing = self.finding_type == "NEW_ITEM_ADDED"
        current_missing = self.finding_type == "MISSING"
        previous_value: dict[str, Any] = (
            unavailable("no_prior_line_for_identity")
            if prior_missing
            else {
                "speed_mbps": public_value(self.previous_speed_mbps, "previous_speed_missing"),
                "unit_cost": public_value(self.previous_unit_cost, "previous_unit_cost_missing"),
                "currency": self.previous_currency or unavailable("previous_currency_missing"),
            }
        )
        current_value: dict[str, Any] = (
            unavailable("no_current_line_for_identity")
            if current_missing
            else {
                "speed_mbps": public_value(self.current_speed_mbps, "current_speed_missing"),
                "unit_cost": public_value(self.current_unit_cost, "current_unit_cost_missing"),
                "currency": self.current_currency or unavailable("current_currency_missing"),
            }
        )
        if self.finding_type == "CHANGE_IN_SPEED_OR_COST":
            delta: dict[str, Any] = {
                "speed_mbps": public_value(self.speed_delta_mbps, "speed_delta_unavailable"),
                "unit_cost": public_value(self.unit_cost_delta, "unit_cost_delta_unavailable"),
                "speed_changed": bool(
                    self.speed_delta_mbps is not None
                    and self.speed_tolerance_mbps is not None
                    and abs(self.speed_delta_mbps) > self.speed_tolerance_mbps
                ),
                "cost_changed": bool(
                    self.unit_cost_delta is not None
                    and self.unit_cost_tolerance is not None
                    and abs(self.unit_cost_delta) > self.unit_cost_tolerance
                ),
            }
        else:
            delta = unavailable("no_comparable_delta_for_line_lifecycle")
        prior_source_ref: str | dict[str, str] = (
            unavailable("no_prior_line_for_identity")
            if prior_missing
            else public_source_ref(self.prior_source_ref, "prior_source_ref_missing")
        )
        current_source_ref: str | dict[str, str] = (
            unavailable("no_current_line_for_identity")
            if current_missing
            else public_source_ref(self.current_source_ref, "current_source_ref_missing")
        )
        masked_account = public_ref(self.account_scope_key, "account_ref_missing")
        masked_vendor = public_ref(self.vendor_scope_key, "vendor_ref_missing")
        masked_identity_evidence = {
            key: (
                public_ref(value, "identity_evidence_missing")
                if key in {"identity_key", "prior_line_ref", "current_line_ref"} and value
                else value
            )
            for key, value in self.identity_evidence.items()
        }
        return {
            "contract_version": OUTPUT_CONTRACT_VERSION,
            "content_type": "application/vnd.telecom-audit.sa-historical-finding+json;version=1",
            "tags": ["sa_historical_anomaly_v1"],
            "historical_finding_id": self.finding_id,
            "finding_id": self.finding_id,
            "account_ref": masked_account,
            "vendor_ref": masked_vendor,
            "account_scope_key": masked_account,
            "vendor_scope_key": masked_vendor,
            "line_ref": public_ref(self.line_ref, "line_ref_missing"),
            "flag_type": self.finding_type,
            "finding_type": self.finding_type,
            "current_value": current_value,
            "previous_value": previous_value,
            "delta": delta,
            "invoice_period": {
                "prior_start": self.prior_period_start,
                "current_start": self.current_period_start,
                "prior_end": self.prior_period_end,
                "current_end": self.current_period_end,
            },
            "period": {
                "prior_start": self.prior_period_start,
                "current_start": self.current_period_start,
                "prior_end": self.prior_period_end,
                "current_end": self.current_period_end,
            },
            "prior_source_ref": prior_source_ref,
            "current_source_ref": current_source_ref,
            "identity_evidence": masked_identity_evidence,
            "identity": {
                "key": public_ref(self.identity_key, "identity_ref_missing"),
                "method": self.identity_method,
                "evidence": masked_identity_evidence,
            },
            "rule_code": self.rule_code,
            "match_method": self.identity_method,
            "match_confidence": _decimal_output(self.match_confidence),
            "tolerance": {
                "speed_mbps": public_value(self.speed_tolerance_mbps, "speed_tolerance_unavailable"),
                "unit_cost": public_value(self.unit_cost_tolerance, "unit_cost_tolerance_unavailable"),
            },
            "values": {
                "previous_speed_mbps": public_value(self.previous_speed_mbps, "previous_speed_missing"),
                "current_speed_mbps": public_value(self.current_speed_mbps, "current_speed_missing"),
                "speed_delta_mbps": public_value(self.speed_delta_mbps, "speed_delta_unavailable"),
                "speed_tolerance_mbps": public_value(
                    self.speed_tolerance_mbps, "speed_tolerance_unavailable"
                ),
                "previous_unit_cost": public_value(self.previous_unit_cost, "previous_unit_cost_missing"),
                "current_unit_cost": public_value(self.current_unit_cost, "current_unit_cost_missing"),
                "unit_cost_delta": public_value(self.unit_cost_delta, "unit_cost_delta_unavailable"),
                "unit_cost_tolerance": public_value(
                    self.unit_cost_tolerance, "unit_cost_tolerance_unavailable"
                ),
                "previous_currency": self.previous_currency or unavailable("previous_currency_missing"),
                "current_currency": self.current_currency or unavailable("current_currency_missing"),
            },
            "source_refs": {
                "prior": prior_source_ref,
                "current": current_source_ref,
            },
            "data_quality_state": self.data_quality_state,
            "severity": self.severity,
            "review_status": self.review_status,
            "review_owner_role": self.review_owner_role or REVIEW_OWNER_ROLE,
            "supersedes_finding_id": self.supersedes_finding_id,
            "superseded_by_finding_id": self.superseded_by_finding_id,
            "affects_payment": False,
            "rule_version": self.rule_version,
            "normalizer_version": self.normalizer_version,
            "comparison_run": self.comparison_run_id,
        }


Finding = HistoricalFinding


@dataclass(frozen=True)
class HistoricalEvent:
    event_id: str
    idempotency_key: str
    event_type: str
    finding_id: str
    scope_key: str
    payload: Mapping[str, Any]
    state: str = "PENDING"
    attempt_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "idempotency_key": self.idempotency_key,
            "event_type": self.event_type,
            "finding_id": self.finding_id,
            "scope_key": self.scope_key,
            "payload": dict(self.payload),
            "state": self.state,
            "attempt_count": self.attempt_count,
            "tags": ["sa_historical_anomaly_v1"],
            "contract_version": OUTPUT_CONTRACT_VERSION,
        }


@dataclass(frozen=True)
class ComparisonResult:
    run_id: str
    scope_key: str
    account_scope_key: str
    vendor_scope_key: str
    prior_period_start: str | None
    current_period_start: str | None
    prior_period_end: str | None
    current_period_end: str | None
    data_quality_state: str
    prior_period: HistoricalPeriod | None = None
    current_period: HistoricalPeriod | None = None
    findings: tuple[HistoricalFinding, ...] = ()
    events: tuple[HistoricalEvent, ...] = ()
    quarantines: tuple[HistoricalQuarantine, ...] = ()
    speed_tolerance: Decimal | None = None
    cost_tolerance: Decimal | None = None
    ledger_contract_version: str = LEDGER_CONTRACT_VERSION
    rule_version: str = RULE_VERSION
    normalizer_version: str = NORMALIZER_VERSION
    enabled: bool = True
    period_pair_id: str | None = None
    inventory_required: bool = False

    @property
    def state(self) -> str:
        return self.data_quality_state

    @property
    def status(self) -> str:
        return self.data_quality_state

    @property
    def clean(self) -> bool:
        return self.data_quality_state == "COMPLETE" and not self.findings and not self.quarantines

    def projected_findings(self) -> tuple[dict[str, Any], ...]:
        return tuple(finding.output_dict() for finding in self.findings)

    def ledger_dict(self) -> dict[str, Any]:
        """Return the restricted ledger representation used for idempotency."""

        return {
            "contract_version": OUTPUT_CONTRACT_VERSION,
            "run_id": self.run_id,
            "scope_key": self.scope_key,
            "account_scope_key": self.account_scope_key,
            "vendor_scope_key": self.vendor_scope_key,
            "prior_period_start": self.prior_period_start,
            "current_period_start": self.current_period_start,
            "prior_period_end": self.prior_period_end,
            "current_period_end": self.current_period_end,
            "data_quality_state": self.data_quality_state,
            "findings": [finding.ledger_dict() for finding in self.findings],
            "events": [event.to_dict() for event in self.events],
            "quarantines": [item.to_dict() for item in self.quarantines],
            "speed_tolerance": _decimal_output(self.speed_tolerance),
            "cost_tolerance": _decimal_output(self.cost_tolerance),
            "ledger_contract_version": self.ledger_contract_version,
            "rule_version": self.rule_version,
            "normalizer_version": self.normalizer_version,
            "enabled": self.enabled,
            "affects_payment": False,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "scope_key": self.scope_key,
            "account_scope_key": _public_scope_ref(self.account_scope_key),
            "vendor_scope_key": _public_scope_ref(self.vendor_scope_key),
            "prior_period_start": self.prior_period_start,
            "current_period_start": self.current_period_start,
            "prior_period_end": self.prior_period_end,
            "current_period_end": self.current_period_end,
            "data_quality_state": self.data_quality_state,
            "status": self.status,
            "findings": [finding.to_dict() for finding in self.findings],
            "events": [event.to_dict() for event in self.events],
            "quarantines": [item.to_dict() for item in self.quarantines],
            "speed_tolerance": _decimal_output(self.speed_tolerance),
            "cost_tolerance": _decimal_output(self.cost_tolerance),
            "affects_payment": False,
            "enabled": self.enabled,
            "contract_version": OUTPUT_CONTRACT_VERSION,
            "finance_summary": _historical_finance_summary(self),
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


def _currency_amount(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _finding_exposure(finding: HistoricalFinding) -> tuple[Decimal, Decimal]:
    if finding.finding_type == "CHANGE_IN_SPEED_OR_COST" and finding.unit_cost_delta is not None:
        return max(finding.unit_cost_delta, DECIMAL_ZERO), max(-finding.unit_cost_delta, DECIMAL_ZERO)
    if finding.finding_type == "NEW_ITEM_ADDED" and finding.current_unit_cost is not None:
        return max(finding.current_unit_cost, DECIMAL_ZERO), DECIMAL_ZERO
    if finding.finding_type == "MISSING" and finding.previous_unit_cost is not None:
        return DECIMAL_ZERO, max(finding.previous_unit_cost, DECIMAL_ZERO)
    return DECIMAL_ZERO, DECIMAL_ZERO


def _historical_finance_summary(result: ComparisonResult) -> dict[str, Any]:
    current = result.current_period
    current_lines = current.lines if current else ()
    eligible_lines = tuple(
        line for line in current_lines
        if line.line_class in ALLOWED_LINE_CLASSES
        and line.charge_type not in NON_COMPARISON_CHARGE_TYPES
    )
    current_total = current.total_amount if current and current.total_amount is not None else DECIMAL_ZERO
    currency = current.currency if current and current.currency else "USD"
    case_exposures: dict[str, tuple[Decimal, Decimal]] = {}
    for finding in result.findings:
        key = finding.natural_key or finding.finding_id
        overcharge, underbilling = _finding_exposure(finding)
        previous = case_exposures.get(key, (DECIMAL_ZERO, DECIMAL_ZERO))
        case_exposures[key] = (
            max(previous[0], overcharge),
            max(previous[1], underbilling),
        )
    impact = sum((exposure[0] for exposure in case_exposures.values()), DECIMAL_ZERO)
    underbilling = sum((exposure[1] for exposure in case_exposures.values()), DECIMAL_ZERO)
    line_count = len(eligible_lines)
    case_count = len(case_exposures)
    complete = result.data_quality_state == "COMPLETE"
    reduction_count = max(line_count - case_count, 0) if complete else 0
    reduction_percent = (
        (Decimal(reduction_count) * Decimal("100") / Decimal(line_count)).quantize(Decimal("0.01"))
        if line_count
        else Decimal("0.00")
    )
    charge_word = "charge" if line_count == 1 else "charges"
    exception_word = "exception" if case_count == 1 else "exceptions"
    attention_verb = "requires" if case_count == 1 else "require"
    reduction_statement = (
        f"Instead of asking Finance to review {line_count} {charge_word}, "
        f"we've reduced the review population to {case_count} {exception_word} "
        f"that actually {attention_verb} attention."
        if complete
        else (
            "Finance review population reduction is unavailable while historical "
            f"comparison data is {result.data_quality_state}."
        )
    )
    return {
        "currency": currency,
        "invoice_total": _currency_amount(current_total),
        "line_items_analyzed": line_count,
        "anomalies_detected": case_count,
        "potential_financial_impact": _currency_amount(impact),
        "potential_underbilling": _currency_amount(underbilling),
        "review_population_before": line_count,
        "review_population_after": case_count if complete else None,
        "review_population_reduction_count": reduction_count,
        "review_population_reduction_percent": format(reduction_percent, "f"),
        "review_population_reduction_statement": reduction_statement,
    }


def _period_label(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def _scope_key(account: str, vendor: str, prior: HistoricalPeriod, current: HistoricalPeriod) -> str:
    scope_material = "|".join(
        [
            "SA-HIST-SCOPE",
            normalize_identity(account),
            normalize_identity(vendor),
            _period_label(prior.period_start) or "",
            _period_label(prior.period_end) or "",
            _period_label(current.period_start) or "",
            _period_label(current.period_end) or "",
            RULE_VERSION,
            NORMALIZER_VERSION,
        ]
    )
    return hmac.new(_pseudonym_key(), scope_material.encode("utf-8"), hashlib.sha256).hexdigest()


def _identity_candidates(line: HistoricalLine) -> tuple[tuple[str, str], ...]:
    candidates: list[tuple[str, str]] = []
    if line.service_id:
        candidates.append(("EXACT_SOURCE_ID", f"service_id:{line.service_id}"))
    if line.circuit_id:
        candidates.append(("EXACT_SOURCE_ID", f"circuit_id:{line.circuit_id}"))
    composite = (line.product_type, line.location_a, line.location_z, line.service_sequence)
    if all(composite):
        candidates.append(("EXACT_NORMALIZED_COMPOSITE", "composite:" + "|".join(composite)))
    return tuple(candidates)


def _candidate_summary(line: HistoricalLine) -> Mapping[str, Any]:
    return {
        "line_ref": _masked_scope_ref(line.line_ref),
        "source_fingerprint": _hash(line.source_fingerprint or _line_fingerprint(line)),
        "source_rank": line.source_rank,
        "effective_at": line.effective_at.isoformat() if line.effective_at else None,
    }


def _candidate_groups(
    period: HistoricalPeriod,
) -> tuple[
    dict[str, tuple[str, list[HistoricalLine]]],
    tuple[HistoricalQuarantine, ...],
]:
    groups: dict[str, tuple[str, list[HistoricalLine]]] = {}
    quarantines: list[HistoricalQuarantine] = []
    candidates_by_line: dict[str, tuple[tuple[str, str], ...]] = {}
    line_occurrences: dict[str, list[HistoricalLine]] = {}
    comparison_lines = tuple(
        line for line in period.lines
        if (
            line.line_class not in NON_COMPARISON_LINE_CLASSES
            and line.charge_type not in NON_COMPARISON_CHARGE_TYPES
        )
    )
    for line in comparison_lines:
        line_occurrences.setdefault(line.line_ref, []).append(line)
    duplicate_refs = {
        line_ref: lines
        for line_ref, lines in line_occurrences.items()
        if len(lines) > 1
    }
    for line_ref, lines in sorted(duplicate_refs.items()):
        candidate_keys = sorted(
            {
                candidate[1]
                for line in lines
                for candidate in _identity_candidates(line)
            }
        )
        for identity_key in candidate_keys or [None]:
            quarantines.append(
                HistoricalQuarantine(
                    code="DUPLICATE_LINE_REF",
                    reason="line_ref_occurs_multiple_times",
                    line_refs=tuple(line.line_ref for line in lines),
                    identity_key=identity_key,
                    period_start=_period_label(period.period_start),
                    period_end=_period_label(period.period_end),
                    candidate_count=len(lines),
                    candidate_summaries=tuple(_candidate_summary(line) for line in lines),
                )
            )
    for line in comparison_lines:
        if line.line_ref in duplicate_refs:
            continue
        if line.line_class not in ALLOWED_LINE_CLASSES:
            quarantines.append(
                HistoricalQuarantine(
                    code="OUT_OF_SCOPE_LINE_CLASS",
                    reason="line_class_is_not_service",
                    line_refs=(line.line_ref,),
                    period_start=_period_label(period.period_start),
                    period_end=_period_label(period.period_end),
                )
            )
            continue
        candidates = _identity_candidates(line)
        if not candidates:
            quarantines.append(
                HistoricalQuarantine(
                    code="UNAVAILABLE_EVIDENCE",
                    reason="no_exact_identity_candidate",
                    line_refs=(line.line_ref,),
                    period_start=_period_label(period.period_start),
                    period_end=_period_label(period.period_end),
                )
            )
            continue
        candidates_by_line[line.line_ref] = candidates
    for line in comparison_lines:
        candidates = candidates_by_line.get(line.line_ref)
        if not candidates:
            continue
        # A collision at the highest available identity tier is quarantined;
        # do not silently fall back to a lower-confidence composite.
        method, key = candidates[0]
        if key not in groups:
            groups[key] = (method, [line])
        else:
            groups[key][1].append(line)
    for key, (method, lines) in tuple(groups.items()):
        if len(lines) < 2:
            continue
        preferred_rank = min(line.source_rank for line in lines)
        preferred_lines = [line for line in lines if line.source_rank == preferred_rank]
        if len(preferred_lines) == 1:
            groups[key] = (method, preferred_lines)
            continue
        fingerprints = {line.source_fingerprint for line in preferred_lines if line.source_fingerprint}
        effective_dates = {line.effective_at for line in preferred_lines if line.effective_at is not None}
        code = (
            "SOURCE_CONFLICT"
            if len(fingerprints) > 1 or len(effective_dates) > 1
            else "AMBIGUOUS_IDENTITY"
        )
        reason = "same_rank_source_conflict" if code == "SOURCE_CONFLICT" else "multiple_exact_candidates"
        quarantines.append(
            HistoricalQuarantine(
                code=code,
                reason=reason,
                line_refs=tuple(sorted(line.line_ref for line in preferred_lines)),
                identity_key=key,
                period_start=_period_label(period.period_start),
                period_end=_period_label(period.period_end),
                candidate_count=len(preferred_lines),
                candidate_summaries=tuple(_candidate_summary(line) for line in preferred_lines),
            )
        )
    return groups, tuple(quarantines)


def _line_fingerprint(line: HistoricalLine) -> str:
    return _hash(
        _stable_json(
            {
                "line_ref": line.line_ref,
                "service_id": line.service_id,
                "circuit_id": line.circuit_id,
                "product_type": line.product_type,
                "location_a": line.location_a,
                "location_z": line.location_z,
                "service_sequence": line.service_sequence,
                "charge_type": line.charge_type,
                "speed_mbps": _decimal_output(line.speed_mbps),
                "unit_cost": _decimal_output(line.unit_cost),
                "currency": line.currency,
                "source_ref": line.source_ref,
                "source_system": line.source_system,
                "effective_at": line.effective_at.isoformat() if line.effective_at else None,
            }
        )
    )


def _identity_evidence(
    identity_key: str,
    method: str,
    prior_line: HistoricalLine | None,
    current_line: HistoricalLine | None,
) -> Mapping[str, Any]:
    return MappingProxyType(
        {
            "identity_key": identity_key,
            "method": method,
            "prior_line_ref": prior_line.line_ref if prior_line else None,
            "current_line_ref": current_line.line_ref if current_line else None,
            "candidate_count": int(prior_line is not None) + int(current_line is not None),
            "exact_match": True,
        }
    )


def _finding_natural_key(
    account: str,
    vendor: str,
    prior: HistoricalPeriod,
    current: HistoricalPeriod,
    identity_key: str,
    finding_type: str,
    prior_line: HistoricalLine | None,
    current_line: HistoricalLine | None,
) -> str:
    fields = [
        "SA-HIST-01",
        normalize_identity(account),
        normalize_identity(vendor),
        _period_label(prior.period_start) or "",
        _period_label(prior.period_end) or "",
        _period_label(current.period_start) or "",
        _period_label(current.period_end) or "",
        identity_key,
        finding_type,
        RULE_VERSION,
        NORMALIZER_VERSION,
        prior_line.source_fingerprint if prior_line and prior_line.source_fingerprint else (
            _line_fingerprint(prior_line) if prior_line else ""
        ),
        current_line.source_fingerprint if current_line and current_line.source_fingerprint else (
            _line_fingerprint(current_line) if current_line else ""
        ),
    ]
    return _hash("|".join(fields))


def _finding_id(natural_key: str) -> str:
    return "hf_" + _hash(natural_key)[:32]


def _event_id(natural_key: str) -> str:
    return "evt_" + _hash("|".join(("SA-HIST-OUT", natural_key)))[:32]


def _source_fingerprint(prior: HistoricalLine | None, current: HistoricalLine | None) -> str:
    return _hash(
        "|".join(
            [
                _line_fingerprint(prior) if prior else "",
                _line_fingerprint(current) if current else "",
            ]
        )
    )


def _period_input_fingerprint(period: HistoricalPeriod | None) -> Mapping[str, Any]:
    if period is None:
        return {"present": False}
    return {
        "present": True,
        "period_start": _period_label(period.period_start),
        "period_end": _period_label(period.period_end),
        "period_sequence": period.period_sequence,
        "source_manifest_complete": period.source_manifest_complete,
        "expected_source_count": period.expected_source_count,
        "observed_source_count": period.observed_source_count,
        "watermark_at": period.watermark_at.isoformat() if period.watermark_at else None,
        "source_window_start": period.source_window_start.isoformat() if period.source_window_start else None,
        "source_window_end": period.source_window_end.isoformat() if period.source_window_end else None,
        "source_manifest_id": period.source_manifest_id,
        "source_manifest_ids": list(period.source_manifest_ids),
        "source_headers": [dict(header) for header in period.source_headers],
        "source_evidence_invalid": period.source_evidence_invalid,
        "total_amount": _decimal_output(period.total_amount),
        "currency": period.currency,
        "line_fingerprints": [_line_fingerprint(line) for line in period.lines],
    }


def _comparison_input_fingerprint(result: ComparisonResult) -> str:
    return _hash(
        _stable_json(
            {
                "result": result.ledger_dict(),
                "prior_period": _period_input_fingerprint(result.prior_period),
                "current_period": _period_input_fingerprint(result.current_period),
            }
        )
    )


def _period_status(
    prior: HistoricalPeriod,
    current: HistoricalPeriod,
    *,
    expected_window_start: Any = None,
    expected_window_end: Any = None,
) -> tuple[str | None, str | None]:
    if (
        prior.period_start is None
        or prior.period_end is None
        or current.period_start is None
        or current.period_end is None
    ):
        return "INSUFFICIENT_HISTORY", "period_dates_required"
    if prior.period_sequence is None or current.period_sequence is None:
        return "INSUFFICIENT_HISTORY", "period_sequence_required"
    if current.period_sequence != prior.period_sequence + 1:
        return "INSUFFICIENT_HISTORY", "periods_are_not_adjacent"
    if prior.source_evidence_invalid or current.source_evidence_invalid:
        return "DATA_PENDING", "source_header_evidence_invalid"
    if not prior.source_manifest_complete or not current.source_manifest_complete:
        return "DATA_PENDING", "source_manifest_incomplete"
    if (
        prior.expected_source_count is None
        or prior.observed_source_count is None
        or current.expected_source_count is None
        or current.observed_source_count is None
        or prior.expected_source_count != prior.observed_source_count
        or current.expected_source_count != current.observed_source_count
    ):
        return "DATA_PENDING", "source_manifest_count_mismatch"
    prior_watermark_floor = (
        datetime.combine(prior.period_end, datetime.min.time(), tzinfo=timezone.utc) + WATERMARK_DELAY
    )
    current_watermark_floor = (
        datetime.combine(current.period_end, datetime.min.time(), tzinfo=timezone.utc) + WATERMARK_DELAY
    )
    if prior.watermark_at is None or current.watermark_at is None:
        return "DATA_PENDING", "source_watermark_missing"
    if prior.watermark_at < prior_watermark_floor or current.watermark_at < current_watermark_floor:
        return "DATA_PENDING", "source_watermark_not_reached"
    window_start = _parse_datetime(expected_window_start)
    window_end = _parse_datetime(expected_window_end)
    if window_start and prior.period_start < window_start.date():
        return "INSUFFICIENT_HISTORY", "period_before_signed_window"
    if window_end and current.period_end > window_end.date():
        return "INSUFFICIENT_HISTORY", "period_after_signed_window"
    return None, None


def _base_result(
    *,
    run_id: str,
    scope_key: str,
    account: str,
    vendor: str,
    prior: HistoricalPeriod,
    current: HistoricalPeriod,
    state: str,
    quarantines: Iterable[HistoricalQuarantine] = (),
    enabled: bool = True,
) -> ComparisonResult:
    return ComparisonResult(
        run_id=run_id,
        scope_key=scope_key,
        account_scope_key=normalize_identity(account),
        vendor_scope_key=normalize_identity(vendor),
        prior_period_start=_period_label(prior.period_start),
        current_period_start=_period_label(current.period_start),
        prior_period_end=_period_label(prior.period_end),
        current_period_end=_period_label(current.period_end),
        data_quality_state=state,
        prior_period=prior,
        current_period=current,
        quarantines=tuple(quarantines),
        speed_tolerance=None,
        cost_tolerance=None,
        enabled=enabled,
    )


def _finding_for_pair(
    *,
    account: str,
    vendor: str,
    prior: HistoricalPeriod,
    current: HistoricalPeriod,
    scope_key: str,
    identity_key: str,
    identity_method: str,
    prior_line: HistoricalLine | None,
    current_line: HistoricalLine | None,
    finding_type: str,
    rule_code: str,
    comparison_run_id: str,
    speed_delta: Decimal | None = None,
    speed_tol: Decimal | None = None,
    cost_delta: Decimal | None = None,
    cost_tol: Decimal | None = None,
) -> HistoricalFinding:
    natural_key = _finding_natural_key(
        account,
        vendor,
        prior,
        current,
        identity_key,
        finding_type,
        prior_line,
        current_line,
    )
    finding_id = _finding_id(natural_key)
    previous_speed = prior_line.speed_mbps if prior_line else None
    current_speed = current_line.speed_mbps if current_line else None
    previous_cost = prior_line.unit_cost if prior_line else None
    current_cost = current_line.unit_cost if current_line else None
    previous_currency = prior_line.currency if prior_line else None
    current_currency = current_line.currency if current_line else None
    both_changed = (
        speed_delta is not None
        and speed_tol is not None
        and abs(speed_delta) > speed_tol
        and cost_delta is not None
        and cost_tol is not None
        and abs(cost_delta) > cost_tol
    )
    severity = "HIGH" if finding_type == "CHANGE_IN_SPEED_OR_COST" and both_changed else "MEDIUM"
    return HistoricalFinding(
        finding_id=finding_id,
        natural_key=natural_key,
        account_scope_key=normalize_identity(account),
        vendor_scope_key=normalize_identity(vendor),
        prior_period_start=_period_label(prior.period_start) or "",
        current_period_start=_period_label(current.period_start) or "",
        prior_period_end=_period_label(prior.period_end) or "",
        current_period_end=_period_label(current.period_end) or "",
        identity_key=identity_key,
        identity_method=identity_method,
        identity_evidence=_identity_evidence(identity_key, identity_method, prior_line, current_line),
        line_ref=(current_line or prior_line).line_ref,
        finding_type=finding_type,
        rule_code=rule_code,
        previous_speed_mbps=previous_speed,
        current_speed_mbps=current_speed,
        speed_delta_mbps=speed_delta,
        speed_tolerance_mbps=speed_tol,
        previous_unit_cost=previous_cost,
        current_unit_cost=current_cost,
        unit_cost_delta=cost_delta,
        unit_cost_tolerance=cost_tol,
        previous_currency=previous_currency,
        current_currency=current_currency,
        prior_source_ref=prior_line.source_ref if prior_line else None,
        current_source_ref=current_line.source_ref if current_line else None,
        source_fingerprint=_source_fingerprint(prior_line, current_line),
        match_confidence=Decimal("1.0"),
        data_quality_state="COMPLETE",
        severity=severity,
        comparison_run_id=comparison_run_id,
    )


def _event_for_finding(finding: HistoricalFinding, scope_key: str) -> HistoricalEvent:
    event_id = _event_id(finding.natural_key)
    return HistoricalEvent(
        event_id=event_id,
        idempotency_key=event_id,
        event_type="sa.historical.finding.v1",
        finding_id=finding.finding_id,
        scope_key=scope_key,
        payload=finding.output_dict(),
    )


def _empty_period() -> HistoricalPeriod:
    return HistoricalPeriod(
        period_start=None,
        period_end=None,
        lines=(),
        source_manifest_complete=False,
        expected_source_count=None,
        observed_source_count=None,
        watermark_at=None,
    )


def compare_historical_lines(
    prior: HistoricalPeriod | Mapping[str, Any] | Sequence[Any] | None,
    current: HistoricalPeriod | Mapping[str, Any] | Sequence[Any] | None,
    *,
    account_scope_key: str = "",
    vendor_scope_key: str = "",
    prior_period_start: Any = None,
    prior_period_end: Any = None,
    current_period_start: Any = None,
    current_period_end: Any = None,
    prior_period_sequence: int | None = None,
    current_period_sequence: int | None = None,
    prior_source_manifest_complete: bool | None = None,
    current_source_manifest_complete: bool | None = None,
    prior_expected_source_count: int | None = None,
    current_expected_source_count: int | None = None,
    prior_observed_source_count: int | None = None,
    current_observed_source_count: int | None = None,
    prior_watermark_at: Any = None,
    current_watermark_at: Any = None,
    expected_window_start: Any = None,
    expected_window_end: Any = None,
    run_id: str | None = None,
    max_service_lines: int = MAX_SERVICE_LINES,
) -> ComparisonResult:
    """Compare one adjacent pair using exact identity and decimal-safe rules."""

    service_line_limit = _parse_integer(max_service_lines, "max_service_lines", nonnegative=True)
    provided_run_id = normalize_identity(run_id)
    prior_period = (
        _empty_period()
        if prior is None
        else HistoricalPeriod.from_value(
            prior,
            default_start=prior_period_start,
            default_end=prior_period_end,
            default_sequence=prior_period_sequence,
            default_manifest_complete=prior_source_manifest_complete,
            default_expected_source_count=prior_expected_source_count,
            default_observed_source_count=prior_observed_source_count,
            default_watermark=prior_watermark_at,
        )
    )
    current_period = (
        _empty_period()
        if current is None
        else HistoricalPeriod.from_value(
            current,
            default_start=current_period_start,
            default_end=current_period_end,
            default_sequence=current_period_sequence,
            default_manifest_complete=current_source_manifest_complete,
            default_expected_source_count=current_expected_source_count,
            default_observed_source_count=current_observed_source_count,
            default_watermark=current_watermark_at,
        )
    )
    scope_key = _scope_key(account_scope_key, vendor_scope_key, prior_period, current_period)
    run_id = provided_run_id or "run_" + scope_key[:32]
    if not normalize_identity(account_scope_key) or not normalize_identity(vendor_scope_key):
        return _base_result(
            run_id=run_id,
            scope_key=scope_key,
            account=account_scope_key,
            vendor=vendor_scope_key,
            prior=prior_period,
            current=current_period,
            state="UNAVAILABLE_EVIDENCE",
            quarantines=(
                HistoricalQuarantine(
                    code="UNAVAILABLE_EVIDENCE",
                    reason="account_and_vendor_scope_required",
                ),
            ),
        )
    if prior is None or current is None:
        return _base_result(
            run_id=run_id,
            scope_key=scope_key,
            account=account_scope_key,
            vendor=vendor_scope_key,
            prior=prior_period,
            current=current_period,
            state="INSUFFICIENT_HISTORY",
            quarantines=(
                HistoricalQuarantine(code="INSUFFICIENT_HISTORY", reason="adjacent_prior_and_current_required"),
            ),
        )
    service_count = sum(line.line_class in ALLOWED_LINE_CLASSES for line in prior_period.lines + current_period.lines)
    effective_service_limit = min(
        MAX_SERVICE_LINES if service_line_limit is None else service_line_limit,
        MAX_SERVICE_LINES,
    )
    if service_count > effective_service_limit:
        return _base_result(
            run_id=run_id,
            scope_key=scope_key,
            account=account_scope_key,
            vendor=vendor_scope_key,
            prior=prior_period,
            current=current_period,
            state="QUARANTINED",
            quarantines=(
                HistoricalQuarantine(
                    code="SERVICE_LINE_LIMIT_EXCEEDED",
                    reason=f"service_line_count_exceeds_{effective_service_limit}",
                ),
            ),
        )
    period_state, period_reason = _period_status(
        prior_period,
        current_period,
        expected_window_start=expected_window_start,
        expected_window_end=expected_window_end,
    )
    if period_state:
        return _base_result(
            run_id=run_id,
            scope_key=scope_key,
            account=account_scope_key,
            vendor=vendor_scope_key,
            prior=prior_period,
            current=current_period,
            state=period_state,
            quarantines=(
                HistoricalQuarantine(code=period_state, reason=period_reason or "period_not_eligible"),
            ),
        )
    late_quarantines = _late_data_quarantines(prior_period) + _late_data_quarantines(current_period)
    if late_quarantines:
        return _base_result(
            run_id=run_id,
            scope_key=scope_key,
            account=account_scope_key,
            vendor=vendor_scope_key,
            prior=prior_period,
            current=current_period,
            state="LATE_DATA_OUTSIDE_WINDOW",
            quarantines=late_quarantines,
        )
    prior_groups, prior_quarantines = _candidate_groups(prior_period)
    current_groups, current_quarantines = _candidate_groups(current_period)
    all_quarantines = list(prior_quarantines + current_quarantines)
    ambiguous_keys = {
        item.identity_key
        for item in all_quarantines
        if item.code in {"AMBIGUOUS_IDENTITY", "SOURCE_CONFLICT", "DUPLICATE_LINE_REF"} and item.identity_key
    }
    findings: list[HistoricalFinding] = []
    all_keys = sorted(set(prior_groups) | set(current_groups))
    for identity_key in all_keys:
        if identity_key in ambiguous_keys:
            continue
        prior_group = prior_groups.get(identity_key)
        current_group = current_groups.get(identity_key)
        prior_method, prior_lines = prior_group if prior_group else (None, [])
        current_method, current_lines = current_group if current_group else (None, [])
        if len(prior_lines) > 1 or len(current_lines) > 1:
            continue
        prior_line = prior_lines[0] if prior_lines else None
        current_line = current_lines[0] if current_lines else None
        identity_method = current_method or prior_method or "EXACT_NORMALIZED_COMPOSITE"
        if prior_line is None:
            findings.append(
                _finding_for_pair(
                    account=account_scope_key,
                    vendor=vendor_scope_key,
                    prior=prior_period,
                    current=current_period,
                    scope_key=scope_key,
                    identity_key=identity_key,
                    identity_method=identity_method,
                    prior_line=None,
                    current_line=current_line,
                    finding_type="NEW_ITEM_ADDED",
                    rule_code="SA-HIST-NEW-1",
                    comparison_run_id=run_id,
                )
            )
            continue
        if current_line is None:
            findings.append(
                _finding_for_pair(
                    account=account_scope_key,
                    vendor=vendor_scope_key,
                    prior=prior_period,
                    current=current_period,
                    scope_key=scope_key,
                    identity_key=identity_key,
                    identity_method=identity_method,
                    prior_line=prior_line,
                    current_line=None,
                    finding_type="MISSING",
                    rule_code="SA-HIST-MISSING-1",
                    comparison_run_id=run_id,
                )
            )
            continue
        if (
            prior_line.currency not in APPROVED_CURRENCIES
            or current_line.currency not in APPROVED_CURRENCIES
        ):
            all_quarantines.append(
                HistoricalQuarantine(
                    code="DATA_PENDING",
                    reason="currency_not_approved",
                    line_refs=(prior_line.line_ref, current_line.line_ref),
                    identity_key=identity_key,
                )
            )
            continue
        if prior_line.currency and current_line.currency and prior_line.currency != current_line.currency:
            all_quarantines.append(
                HistoricalQuarantine(
                    code="DATA_PENDING",
                    reason="currency_mismatch",
                    line_refs=(prior_line.line_ref, current_line.line_ref),
                    identity_key=identity_key,
                )
            )
            continue
        speed_delta = (
            current_line.speed_mbps - prior_line.speed_mbps
            if current_line.speed_mbps is not None and prior_line.speed_mbps is not None
            else None
        )
        cost_delta = (
            current_line.unit_cost - prior_line.unit_cost
            if current_line.unit_cost is not None and prior_line.unit_cost is not None
            else None
        )
        speed_tol = speed_tolerance(prior_line.speed_mbps) if speed_delta is not None else None
        cost_tol = cost_tolerance(prior_line.unit_cost) if cost_delta is not None else None
        speed_changed = speed_delta is not None and abs(speed_delta) > speed_tol
        cost_changed = cost_delta is not None and abs(cost_delta) > cost_tol
        if speed_changed or cost_changed:
            findings.append(
                _finding_for_pair(
                    account=account_scope_key,
                    vendor=vendor_scope_key,
                    prior=prior_period,
                    current=current_period,
                    scope_key=scope_key,
                    identity_key=identity_key,
                    identity_method=identity_method,
                    prior_line=prior_line,
                    current_line=current_line,
                    finding_type="CHANGE_IN_SPEED_OR_COST",
                    rule_code="SA-HIST-SPEED-COST-1",
                    comparison_run_id=run_id,
                    speed_delta=speed_delta,
                    speed_tol=speed_tol,
                    cost_delta=cost_delta,
                    cost_tol=cost_tol,
                )
            )
        elif (
            (prior_line.speed_mbps is None and current_line.speed_mbps is None)
            or (prior_line.unit_cost is None and current_line.unit_cost is None)
            or (prior_line.speed_mbps is None) != (current_line.speed_mbps is None)
            or (prior_line.unit_cost is None) != (current_line.unit_cost is None)
        ):
            all_quarantines.append(
                HistoricalQuarantine(
                    code="UNAVAILABLE_EVIDENCE",
                    reason="comparison_metric_missing",
                    line_refs=(prior_line.line_ref, current_line.line_ref),
                    identity_key=identity_key,
                )
            )
    findings.sort(key=lambda item: (item.identity_key, item.finding_type, item.finding_id))
    if len(findings) > MAX_FINDINGS:
        return _base_result(
            run_id=run_id,
            scope_key=scope_key,
            account=account_scope_key,
            vendor=vendor_scope_key,
            prior=prior_period,
            current=current_period,
            state="QUARANTINED",
            quarantines=(
                HistoricalQuarantine(
                    code="FINDING_LIMIT_EXCEEDED",
                    reason=f"finding_count_exceeds_{MAX_FINDINGS}",
                ),
            ),
        )
    events = tuple(_event_for_finding(finding, scope_key) for finding in findings)
    if len(events) > MAX_EVENTS or sum(
        len(_stable_json(dict(event.payload)).encode("utf-8")) for event in events
    ) > MAX_EVENT_BYTES:
        return _base_result(
            run_id=run_id,
            scope_key=scope_key,
            account=account_scope_key,
            vendor=vendor_scope_key,
            prior=prior_period,
            current=current_period,
            state="QUARANTINED",
            quarantines=(
                HistoricalQuarantine(
                    code="EVENT_LIMIT_EXCEEDED",
                    reason="historical_event_bounds_exceeded",
                ),
            ),
        )
    quarantine_codes = {item.code for item in all_quarantines}
    state = (
        next(
            (
                candidate
                for candidate in (
                    "SOURCE_CONFLICT",
                    "AMBIGUOUS_IDENTITY",
                    "DATA_PENDING",
                    "UNAVAILABLE_EVIDENCE",
                )
                if candidate in quarantine_codes
            ),
            "QUARANTINED",
        )
        if all_quarantines
        else "COMPLETE"
    )
    speed_values = [
        speed_tolerance(line.speed_mbps)
        for line in prior_period.lines
        if line.line_class in ALLOWED_LINE_CLASSES and line.speed_mbps is not None
    ]
    cost_values = [
        cost_tolerance(line.unit_cost)
        for line in prior_period.lines
        if line.line_class in ALLOWED_LINE_CLASSES and line.unit_cost is not None
    ]
    return replace(
        _base_result(
            run_id=run_id,
            scope_key=scope_key,
            account=account_scope_key,
            vendor=vendor_scope_key,
            prior=prior_period,
            current=current_period,
            state=state,
            quarantines=all_quarantines,
        ),
        findings=tuple(findings),
        events=events,
        speed_tolerance=max(speed_values) if speed_values else None,
        cost_tolerance=max(cost_values) if cost_values else None,
    )


compare = compare_historical_lines
compare_historical = compare_historical_lines


def _feature_flag_enabled(name: str, env: Mapping[str, str] | None = None) -> bool:
    raw = env.get(name) if env is not None else os.getenv(name)
    return normalize_identity(raw) == "true"


def historical_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Read the optional feature flag and fail closed for every other value."""

    return _feature_flag_enabled("SA_HIST_ENABLED", env)


def historical_outbox_enabled(env: Mapping[str, str] | None = None) -> bool:
    return _feature_flag_enabled("SA_HIST_OUTBOX_ENABLED", env)


def _disabled_result(
    account_scope_key: str,
    vendor_scope_key: str,
    run_id: str | None,
) -> ComparisonResult:
    prior = _empty_period()
    current = _empty_period()
    return _base_result(
        run_id=normalize_identity(run_id) or "disabled",
        scope_key=_scope_key(account_scope_key, vendor_scope_key, prior, current),
        account=account_scope_key,
        vendor=vendor_scope_key,
        prior=prior,
        current=current,
        state="DISABLED",
        quarantines=(HistoricalQuarantine(code="DISABLED", reason="SA_HIST_ENABLED_is_not_true"),),
        enabled=False,
    )


def _contains_forbidden_key(value: Any) -> str | None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if normalize_identity(key).replace("-", "_") in OUTPUT_FORBIDDEN_KEYS:
                return str(key)
            found = _contains_forbidden_key(child)
            if found:
                return found
    elif isinstance(value, (list, tuple)):
        for child in value:
            found = _contains_forbidden_key(child)
            if found:
                return found
    return None


def validate_output(payload: Mapping[str, Any]) -> bool:
    """Validate the minimal public output contract and its redaction boundary."""

    if not isinstance(payload, Mapping):
        raise HistoricalInputError("output must be an object")
    forbidden = _contains_forbidden_key(payload)
    if forbidden:
        raise HistoricalInputError(f"forbidden output field: {forbidden}")
    required = {
        "contract_version",
        "historical_finding_id",
        "account_ref",
        "vendor_ref",
        "line_ref",
        "flag_type",
        "current_value",
        "previous_value",
        "delta",
        "invoice_period",
        "prior_source_ref",
        "current_source_ref",
        "identity_evidence",
        "match_method",
        "match_confidence",
        "tolerance",
        "comparison_run",
        "identity",
        "finding_type",
        "rule_code",
        "values",
        "source_refs",
        "data_quality_state",
        "affects_payment",
    }
    missing = sorted(required - set(payload))
    if missing:
        raise HistoricalInputError("output is missing required fields: " + ",".join(missing))
    if payload["contract_version"] != OUTPUT_CONTRACT_VERSION:
        raise HistoricalInputError("unsupported output contract version")
    if payload["flag_type"] not in FINAL_FINDING_TYPES:
        raise HistoricalInputError("output finding type is not final")
    if payload["affects_payment"] is not False:
        raise HistoricalInputError("historical findings cannot affect payment")
    if payload["data_quality_state"] != "COMPLETE":
        raise HistoricalInputError("only complete findings may be projected")
    for key in ("account_ref", "vendor_ref"):
        if not re.fullmatch(r"[0-9a-f]{16}", str(payload[key])):
            raise HistoricalInputError(f"{key} must be a masked scope reference")
    for key in ("line_ref", "prior_source_ref", "current_source_ref"):
        value = payload[key]
        if isinstance(value, str):
            if not re.fullmatch(r"[0-9a-f]{16}", value):
                raise HistoricalInputError(f"{key} must be a masked source reference")
        elif (
            not isinstance(value, Mapping)
            or value.get("status") != "UNAVAILABLE_EVIDENCE"
            or not value.get("reason")
        ):
            raise HistoricalInputError(f"{key} must be a masked source reference or unavailable evidence")
    return True


def redact_output(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Copy an output projection while removing restricted keys recursively."""

    if isinstance(payload, Mapping):
        return {
            key: redact_output(value)
            for key, value in payload.items()
            if normalize_identity(key).replace("-", "_") not in OUTPUT_FORBIDDEN_KEYS
        }
    if isinstance(payload, list):
        return [redact_output(value) for value in payload]
    if isinstance(payload, tuple):
        return [redact_output(value) for value in payload]
    return payload


def project_historical_finding_row(
    row: Mapping[str, Any],
    *,
    account_scope_key: str,
    vendor_scope_key: str,
    source_refs_are_masked: bool = False,
    public_refs_are_masked: bool | None = None,
) -> dict[str, Any]:
    """Build the allowlisted output contract from one restricted ledger row."""

    values = {str(key).upper(): value for key, value in row.items()}

    def get(name: str, default: Any = None) -> Any:
        return values.get(name.upper(), default)

    def decimal(name: str) -> Decimal | None:
        value = get(name)
        if value is None or value == "":
            return None
        return Decimal(str(value))

    public_aliases = (
        "ACCOUNT_PUBLIC_REF",
        "VENDOR_PUBLIC_REF",
        "IDENTITY_PUBLIC_REF",
        "LINE_PUBLIC_REF",
        "PRIOR_SOURCE_PUBLIC_REF",
        "CURRENT_SOURCE_PUBLIC_REF",
    )
    use_public_aliases = (
        any(get(name) not in (None, "") for name in public_aliases)
        if public_refs_are_masked is None
        else bool(public_refs_are_masked)
    )
    account_ref = get("ACCOUNT_PUBLIC_REF") if use_public_aliases else account_scope_key
    vendor_ref = get("VENDOR_PUBLIC_REF") if use_public_aliases else vendor_scope_key
    identity_ref = (
        get("IDENTITY_PUBLIC_REF")
        if use_public_aliases and get("IDENTITY_PUBLIC_REF")
        else get("IDENTITY_KEY")
    )
    line_ref = (
        get("LINE_PUBLIC_REF")
        if use_public_aliases and get("LINE_PUBLIC_REF")
        else get("LINE_REF")
    )
    prior_source_ref = (
        get("PRIOR_SOURCE_PUBLIC_REF")
        if use_public_aliases and get("PRIOR_SOURCE_PUBLIC_REF")
        else get("PRIOR_SOURCE_REF")
    )
    current_source_ref = (
        get("CURRENT_SOURCE_PUBLIC_REF")
        if use_public_aliases and get("CURRENT_SOURCE_PUBLIC_REF")
        else get("CURRENT_SOURCE_REF")
    )
    finding_type = str(get("FINDING_TYPE", ""))
    data_quality_state = str(get("DATA_QUALITY_STATE", ""))
    if finding_type not in FINAL_FINDING_TYPES or data_quality_state != "COMPLETE":
        raise HistoricalInputError("only complete final findings may be projected")
    source_fingerprint = (
        get("SOURCE_PUBLIC_FINGERPRINT")
        if use_public_aliases and get("SOURCE_PUBLIC_FINGERPRINT")
        else get("SOURCE_FINGERPRINT")
    )
    finding = HistoricalFinding(
        finding_id=str(get("FINDING_ID", "")),
        natural_key=str(get("NATURAL_KEY", "")),
        account_scope_key=account_scope_key,
        vendor_scope_key=vendor_scope_key,
        prior_period_start=str(get("PRIOR_PERIOD_START", "")),
        current_period_start=str(get("CURRENT_PERIOD_START", "")),
        prior_period_end=str(get("PRIOR_PERIOD_END", "")),
        current_period_end=str(get("CURRENT_PERIOD_END", "")),
        identity_key=str(identity_ref or "unavailable-evidence"),
        identity_method=str(get("IDENTITY_METHOD", "UNAVAILABLE_EVIDENCE")),
        identity_evidence={"status": "UNAVAILABLE_EVIDENCE", "reason": "restricted_ledger_evidence"},
        line_ref=str(line_ref or "unavailable-line"),
        finding_type=finding_type,
        rule_code=str(get("RULE_CODE", "")),
        previous_speed_mbps=decimal("PREVIOUS_SPEED_MBPS"),
        current_speed_mbps=decimal("CURRENT_SPEED_MBPS"),
        speed_delta_mbps=decimal("SPEED_DELTA_MBPS"),
        speed_tolerance_mbps=decimal("SPEED_TOLERANCE_MBPS"),
        previous_unit_cost=decimal("PREVIOUS_UNIT_COST"),
        current_unit_cost=decimal("CURRENT_UNIT_COST"),
        unit_cost_delta=decimal("UNIT_COST_DELTA"),
        unit_cost_tolerance=decimal("UNIT_COST_TOLERANCE"),
        previous_currency=get("PREVIOUS_CURRENCY"),
        current_currency=get("CURRENT_CURRENCY"),
        prior_source_ref=prior_source_ref,
        current_source_ref=current_source_ref,
        source_fingerprint=str(source_fingerprint or "unavailable"),
        match_confidence=decimal("MATCH_CONFIDENCE") or DECIMAL_ZERO,
        data_quality_state=data_quality_state,
        severity=str(get("SEVERITY", "MEDIUM")),
        review_status=str(get("REVIEW_STATUS", "OPEN")),
        review_owner_role=get("REVIEW_OWNER_ROLE") or REVIEW_OWNER_ROLE,
        review_comment=None,
        supersedes_finding_id=get("SUPERSEDES_FINDING_ID"),
        superseded_by_finding_id=get("SUPERSEDED_BY_FINDING_ID"),
        affects_payment=False,
        rule_version=str(get("RULE_VERSION", RULE_VERSION)),
        normalizer_version=str(get("NORMALIZER_VERSION", NORMALIZER_VERSION)),
        ledger_contract_version=str(get("LEDGER_CONTRACT_VERSION", LEDGER_CONTRACT_VERSION)),
        comparison_run_id=str(get("RUN_ID", "")),
        source_refs_are_masked=source_refs_are_masked,
        public_refs_are_masked=use_public_aliases,
    )
    finding = replace(
        finding,
        account_scope_key=str(account_ref or account_scope_key),
        vendor_scope_key=str(vendor_ref or vendor_scope_key),
    )
    projected = finding.output_dict()
    validate_output(projected)
    return redact_output(projected)


class HistoricalLedger:
    """Atomic in-memory ledger with the same idempotency boundaries as storage."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._runs: dict[str, dict[str, Any]] = {}
        self._run_results: dict[str, ComparisonResult] = {}
        self._findings: dict[str, HistoricalFinding] = {}
        self._outbox: dict[str, HistoricalEvent] = {}
        self._rolled_back = False

    @property
    def findings(self) -> Mapping[str, HistoricalFinding]:
        with self._lock:
            return MappingProxyType(dict(self._findings))

    @property
    def outbox(self) -> Mapping[str, HistoricalEvent]:
        with self._lock:
            return MappingProxyType(dict(self._outbox))

    @property
    def runs(self) -> Mapping[str, Mapping[str, Any]]:
        with self._lock:
            return MappingProxyType({key: dict(value) for key, value in self._runs.items()})

    @property
    def rolled_back(self) -> bool:
        return self._rolled_back

    def commit(self, result: ComparisonResult, *, failure_at: str | None = None) -> ComparisonResult:
        """Stage all rows and publish them together, or publish nothing."""

        with self._lock:
            if self._rolled_back:
                raise AtomicCommitError("historical ledger is rolled back")
            if result.run_id in self._run_results:
                return self._run_results[result.run_id]
            staged_findings = dict(self._findings)
            staged_outbox = dict(self._outbox)
            staged_runs = {key: dict(value) for key, value in self._runs.items()}
            staged_run_results = dict(self._run_results)
            if failure_at == "source_staging":
                raise AtomicCommitError("injected failure at source staging")
            if failure_at == "comparison_staging":
                raise AtomicCommitError("injected failure at comparison staging")
            persisted_findings: list[HistoricalFinding] = []
            for finding in result.findings:
                validate_output(finding.output_dict())
                existing = staged_findings.get(finding.finding_id)
                if existing is not None and existing.review_status != "SUPERSEDED":
                    finding = replace(
                        finding,
                        review_status=existing.review_status,
                        review_owner_role=existing.review_owner_role,
                        review_comment=existing.review_comment,
                        supersedes_finding_id=existing.supersedes_finding_id,
                        superseded_by_finding_id=existing.superseded_by_finding_id,
                    )
                prior_candidates = (
                    [
                        old
                        for old in staged_findings.values()
                        if old.account_scope_key == finding.account_scope_key
                        and old.vendor_scope_key == finding.vendor_scope_key
                        and old.current_period_start == finding.current_period_start
                        and old.identity_key == finding.identity_key
                        and old.finding_id != finding.finding_id
                        and old.review_status != "SUPERSEDED"
                    ]
                    if _trusted_authoritative_result(result)
                    else []
                )
                if prior_candidates:
                    old = sorted(prior_candidates, key=lambda item: item.finding_id)[-1]
                    finding = replace(
                        finding,
                        review_status=old.review_status if old.review_status != "SUPERSEDED" else "OPEN",
                        review_owner_role=old.review_owner_role,
                        review_comment=old.review_comment,
                        supersedes_finding_id=old.finding_id,
                    )
                    staged_findings[old.finding_id] = replace(
                        old,
                        review_status="SUPERSEDED",
                        superseded_by_finding_id=finding.finding_id,
                    )
                    superseded_old = staged_findings[old.finding_id]
                    for event_key, event in tuple(staged_outbox.items()):
                        if event.finding_id == old.finding_id:
                            staged_outbox[event_key] = replace(
                                event,
                                state="SUPERSEDED",
                                payload=superseded_old.output_dict(),
                            )
                    for cached_run_id, cached_result in tuple(staged_run_results.items()):
                        if not any(item.finding_id == old.finding_id for item in cached_result.findings):
                            continue
                        cached_findings = tuple(
                            superseded_old if item.finding_id == old.finding_id else item
                            for item in cached_result.findings
                        )
                        cached_events = tuple(
                            replace(event, payload=superseded_old.output_dict())
                            if event.finding_id == old.finding_id
                            else event
                            for event in cached_result.events
                        )
                        staged_run_results[cached_run_id] = replace(
                            cached_result,
                            findings=cached_findings,
                            events=cached_events,
                        )
                if failure_at == "finding_persistence":
                    raise AtomicCommitError("injected failure at finding persistence")
                staged_findings[finding.finding_id] = finding
                persisted_findings.append(finding)
            if _trusted_authoritative_result(result):
                current_finding_ids = {finding.finding_id for finding in result.findings}
                stale_ids: set[str] = set()
                for old_id, old in staged_findings.items():
                    if old_id in current_finding_ids or old.review_status == "SUPERSEDED":
                        continue
                    if (
                        old.account_scope_key == result.account_scope_key
                        and old.vendor_scope_key == result.vendor_scope_key
                        and old.current_period_start == result.current_period_start
                        and old.current_period_end == result.current_period_end
                        and old.prior_period_start == result.prior_period_start
                        and old.prior_period_end == result.prior_period_end
                    ):
                        stale_ids.add(old_id)
                        staged_findings[old_id] = replace(
                            old,
                            review_status="SUPERSEDED",
                            superseded_by_finding_id=None,
                        )
                for event_key, event in tuple(staged_outbox.items()):
                    if event.finding_id in stale_ids and event.state != "SUPERSEDED":
                        staged_outbox[event_key] = replace(
                            event,
                            state="SUPERSEDED",
                            payload=staged_findings[event.finding_id].output_dict(),
                        )
                for cached_run_id, cached_result in tuple(staged_run_results.items()):
                    if not any(item.finding_id in stale_ids for item in cached_result.findings):
                        continue
                    cached_findings = tuple(
                        staged_findings[item.finding_id] if item.finding_id in stale_ids else item
                        for item in cached_result.findings
                    )
                    cached_events = tuple(
                        replace(
                            event,
                            state="SUPERSEDED",
                            payload=staged_findings[event.finding_id].output_dict(),
                        )
                        if event.finding_id in stale_ids
                        else event
                        for event in cached_result.events
                    )
                    staged_run_results[cached_run_id] = replace(
                        cached_result,
                        findings=cached_findings,
                        events=cached_events,
                    )
            persisted_events: list[HistoricalEvent] = []
            for finding in persisted_findings:
                event = _event_for_finding(finding, result.scope_key)
                if failure_at == "outbox_intent":
                    raise AtomicCommitError("injected failure at outbox intent")
                existing_event = staged_outbox.get(event.idempotency_key)
                if existing_event is None or existing_event.state == "SUPERSEDED":
                    staged_outbox[event.idempotency_key] = event
                persisted_events.append(staged_outbox[event.idempotency_key])
            persisted_result = replace(
                result,
                findings=tuple(persisted_findings),
                events=tuple(persisted_events),
            )
            if failure_at == "run_state":
                raise AtomicCommitError("injected failure at run state")
            staged_runs[result.run_id] = {
                "run_id": result.run_id,
                "scope_key": result.scope_key,
                "state": result.data_quality_state,
                "result": persisted_result,
            }
            self._findings = staged_findings
            self._outbox = staged_outbox
            self._runs = staged_runs
            staged_run_results[result.run_id] = persisted_result
            self._run_results = staged_run_results
            return persisted_result

    def acknowledge(
        self,
        finding_id: str,
        *,
        owner_role: str,
        comment: str | None = None,
    ) -> HistoricalFinding:
        with self._lock:
            finding = self._findings[finding_id]
            acknowledged = replace(
                finding,
                review_status="ACKNOWLEDGED",
                review_owner_role=normalize_identity(owner_role),
                review_comment=comment,
            )
            self._findings[finding_id] = acknowledged
            for key, event in tuple(self._outbox.items()):
                if event.finding_id == finding_id:
                    self._outbox[key] = replace(event, payload=acknowledged.output_dict())
            for run_id, result in tuple(self._run_results.items()):
                if not any(item.finding_id == finding_id for item in result.findings):
                    continue
                findings = tuple(
                    acknowledged if item.finding_id == finding_id else item
                    for item in result.findings
                )
                events = tuple(
                    replace(event, payload=acknowledged.output_dict())
                    if event.finding_id == finding_id
                    else event
                    for event in result.events
                )
                self._run_results[run_id] = replace(result, findings=findings, events=events)
            return acknowledged

    def send_pending(
        self,
        sender: Callable[[Mapping[str, Any]], Any],
        *,
        dlq_sender: Callable[[Mapping[str, Any]], Any] | None = None,
        max_attempts: int = 3,
    ) -> tuple[HistoricalEvent, ...]:
        """Send each idempotency key once at a time and retain failed work."""

        completed: list[HistoricalEvent] = []
        effective_max_attempts = min(max(1, int(max_attempts)), 3)
        with self._lock:
            def deliver_to_dlq(key: str, event: HistoricalEvent) -> HistoricalEvent:
                if dlq_sender is None:
                    self._outbox[key] = event
                    return event
                dlq_event = replace(event, state="DLQ")
                try:
                    dlq_sender(dlq_event.to_dict())
                except Exception:
                    self._outbox[key] = event
                    return event
                self._outbox[key] = dlq_event
                return dlq_event

            for key, event in sorted(tuple(self._outbox.items())):
                if event.state not in {"PENDING", "RETRY", "SENDING"}:
                    continue
                if event.state == "RETRY" and event.attempt_count >= effective_max_attempts:
                    completed.append(deliver_to_dlq(key, event))
                    continue
                attempt = event.attempt_count + 1
                sending = replace(event, state="SENDING", attempt_count=attempt)
                self._outbox[key] = sending
                try:
                    sender(sending.payload)
                except Exception:
                    if attempt >= effective_max_attempts:
                        failed = replace(sending, state="RETRY")
                        completed.append(deliver_to_dlq(key, failed))
                    else:
                        retry = replace(sending, state="RETRY")
                        self._outbox[key] = retry
                        completed.append(retry)
                else:
                    published = replace(sending, state="PUBLISHED")
                    self._outbox[key] = published
                    completed.append(published)
        return tuple(completed)

    def rollback(self) -> None:
        """Disable future historical work without deleting review evidence."""

        with self._lock:
            self._rolled_back = True
            for run_id, run in tuple(self._runs.items()):
                self._runs[run_id] = {**run, "state": "ROLLED_BACK"}
            self._outbox = {
                key: replace(event, state="ROLLED_BACK")
                if event.state in {"PENDING", "RETRY", "SENDING"}
                else event
                for key, event in self._outbox.items()
            }
            self._run_results = {
                run_id: replace(result, data_quality_state="ROLLED_BACK", events=())
                for run_id, result in self._run_results.items()
            }


_RUN_MERGE_SQL = """
MERGE INTO SA_HIST_RUN AS target
USING (
    SELECT %s AS RUN_ID, %s AS SCOPE_KEY, %s AS ACCOUNT_SCOPE_KEY,
           %s AS VENDOR_SCOPE_KEY, %s AS PRIOR_PERIOD_START,
           %s AS PRIOR_PERIOD_END, %s AS CURRENT_PERIOD_START,
           %s AS CURRENT_PERIOD_END, %s AS STATE, %s AS ENABLED,
           %s AS RULE_VERSION, %s AS NORMALIZER_VERSION,
           %s AS LEDGER_CONTRACT_VERSION, %s AS OUTPUT_CONTRACT_VERSION,
           %s AS SCHEMA_VERSION, %s AS INPUT_FINGERPRINT,
           %s AS SOURCE_MANIFEST_HASH
) AS source
ON target.RUN_ID = source.RUN_ID
WHEN MATCHED THEN UPDATE SET
    STATE = source.STATE,
    ENABLED = source.ENABLED,
    INPUT_FINGERPRINT = source.INPUT_FINGERPRINT,
    SOURCE_MANIFEST_HASH = source.SOURCE_MANIFEST_HASH,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
    RUN_ID, SCOPE_KEY, ACCOUNT_SCOPE_KEY, VENDOR_SCOPE_KEY,
    PRIOR_PERIOD_START, PRIOR_PERIOD_END, CURRENT_PERIOD_START,
    CURRENT_PERIOD_END, STATE, ENABLED, RULE_VERSION, NORMALIZER_VERSION,
    LEDGER_CONTRACT_VERSION, OUTPUT_CONTRACT_VERSION, SCHEMA_VERSION,
    INPUT_FINGERPRINT, SOURCE_MANIFEST_HASH
) VALUES (
    source.RUN_ID, source.SCOPE_KEY, source.ACCOUNT_SCOPE_KEY,
    source.VENDOR_SCOPE_KEY, source.PRIOR_PERIOD_START, source.PRIOR_PERIOD_END,
    source.CURRENT_PERIOD_START, source.CURRENT_PERIOD_END, source.STATE,
    source.ENABLED, source.RULE_VERSION, source.NORMALIZER_VERSION,
    source.LEDGER_CONTRACT_VERSION, source.OUTPUT_CONTRACT_VERSION,
    source.SCHEMA_VERSION, source.INPUT_FINGERPRINT, source.SOURCE_MANIFEST_HASH
)
"""

_PERIOD_PAIR_MERGE_SQL = """
MERGE INTO SA_HIST_PERIOD_PAIR AS target
USING (
    SELECT %s AS PERIOD_PAIR_ID, %s AS RUN_ID, %s AS SCOPE_KEY,
           %s AS PRIOR_PERIOD_START, %s AS PRIOR_PERIOD_END,
           %s AS CURRENT_PERIOD_START, %s AS CURRENT_PERIOD_END,
           %s AS PRIOR_TOTAL_AMOUNT, %s AS CURRENT_TOTAL_AMOUNT,
           %s AS TOTAL_DELTA, %s AS PRIOR_CURRENCY, %s AS CURRENT_CURRENCY,
           %s AS PRIOR_PERIOD_SEQUENCE, %s AS CURRENT_PERIOD_SEQUENCE,
           %s AS ADJACENCY_VALID, %s AS STATE,
           %s AS PRIOR_WATERMARK_AT, %s AS CURRENT_WATERMARK_AT,
          %s AS SOURCE_WINDOW_START, %s AS SOURCE_WINDOW_END,
          %s AS INVENTORY_REQUIRED,
          %s AS CLAIM_TOKEN
) AS source
ON target.PERIOD_PAIR_ID = source.PERIOD_PAIR_ID
WHEN MATCHED AND (
   (
       source.CLAIM_TOKEN IS NULL
       AND (target.STATE <> 'PROCESSING' OR target.CLAIM_TOKEN IS NULL)
   )
   OR (
       source.CLAIM_TOKEN IS NOT NULL
       AND target.STATE = 'PROCESSING'
       AND target.CLAIM_TOKEN = source.CLAIM_TOKEN
   )
) THEN UPDATE SET
    RUN_ID = source.RUN_ID,
    PRIOR_PERIOD_SEQUENCE = source.PRIOR_PERIOD_SEQUENCE,
    CURRENT_PERIOD_SEQUENCE = source.CURRENT_PERIOD_SEQUENCE,
    PRIOR_TOTAL_AMOUNT = source.PRIOR_TOTAL_AMOUNT,
    CURRENT_TOTAL_AMOUNT = source.CURRENT_TOTAL_AMOUNT,
    TOTAL_DELTA = source.TOTAL_DELTA,
    PRIOR_CURRENCY = source.PRIOR_CURRENCY,
    CURRENT_CURRENCY = source.CURRENT_CURRENCY,
    ADJACENCY_VALID = source.ADJACENCY_VALID,
    INVENTORY_REQUIRED = target.INVENTORY_REQUIRED OR source.INVENTORY_REQUIRED,
    STATE = source.STATE,
    PRIOR_WATERMARK_AT = source.PRIOR_WATERMARK_AT,
    CURRENT_WATERMARK_AT = source.CURRENT_WATERMARK_AT,
    SOURCE_WINDOW_START = source.SOURCE_WINDOW_START,
    SOURCE_WINDOW_END = source.SOURCE_WINDOW_END,
    CLAIM_TOKEN = CASE WHEN source.CLAIM_TOKEN IS NULL THEN target.CLAIM_TOKEN ELSE NULL END,
    CLAIMED_AT = CASE WHEN source.CLAIM_TOKEN IS NULL THEN target.CLAIMED_AT ELSE NULL END,
    CLAIM_LEASE_UNTIL = CASE WHEN source.CLAIM_TOKEN IS NULL THEN target.CLAIM_LEASE_UNTIL ELSE NULL END,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHEN NOT MATCHED AND source.CLAIM_TOKEN IS NULL THEN INSERT (
    PERIOD_PAIR_ID, RUN_ID, SCOPE_KEY, PRIOR_PERIOD_START, PRIOR_PERIOD_END,
    CURRENT_PERIOD_START, CURRENT_PERIOD_END, PRIOR_TOTAL_AMOUNT,
    CURRENT_TOTAL_AMOUNT, TOTAL_DELTA, PRIOR_CURRENCY, CURRENT_CURRENCY,
    PRIOR_PERIOD_SEQUENCE, CURRENT_PERIOD_SEQUENCE, ADJACENCY_VALID, INVENTORY_REQUIRED, STATE, PRIOR_WATERMARK_AT,
    CURRENT_WATERMARK_AT, SOURCE_WINDOW_START, SOURCE_WINDOW_END
) VALUES (
    source.PERIOD_PAIR_ID, source.RUN_ID, source.SCOPE_KEY,
    source.PRIOR_PERIOD_START, source.PRIOR_PERIOD_END,
    source.CURRENT_PERIOD_START, source.CURRENT_PERIOD_END,
    source.PRIOR_TOTAL_AMOUNT, source.CURRENT_TOTAL_AMOUNT, source.TOTAL_DELTA,
    source.PRIOR_CURRENCY, source.CURRENT_CURRENCY,
    source.PRIOR_PERIOD_SEQUENCE, source.CURRENT_PERIOD_SEQUENCE,
    source.ADJACENCY_VALID, source.INVENTORY_REQUIRED, source.STATE, source.PRIOR_WATERMARK_AT,
    source.CURRENT_WATERMARK_AT, source.SOURCE_WINDOW_START,
    source.SOURCE_WINDOW_END
)
"""


_SOURCE_HEADER_MERGE_SQL = """
MERGE INTO SA_HIST_SOURCE_HEADER AS target
USING (
    SELECT %s AS SOURCE_HEADER_ID, %s AS PERIOD_PAIR_ID, %s AS RUN_ID,
           %s AS PERIOD_START, %s AS PERIOD_END, %s AS SOURCE_KIND,
           %s AS SOURCE_SYSTEM, %s AS SOURCE_REF, %s AS SOURCE_FINGERPRINT,
           %s AS SOURCE_MANIFEST_ID, %s AS SOURCE_RANK, %s AS EFFECTIVE_AT,
           %s AS EXPECTED_SOURCE_COUNT, %s AS OBSERVED_SOURCE_COUNT,
           %s AS MANIFEST_COMPLETE, %s AS WATERMARK_AT, TRUE AS ACTIVE
) AS source
ON target.SOURCE_HEADER_ID = source.SOURCE_HEADER_ID
WHEN MATCHED THEN UPDATE SET
    PERIOD_PAIR_ID = source.PERIOD_PAIR_ID,
    RUN_ID = source.RUN_ID,
    PERIOD_START = source.PERIOD_START,
    PERIOD_END = source.PERIOD_END,
    SOURCE_KIND = source.SOURCE_KIND,
    SOURCE_SYSTEM = source.SOURCE_SYSTEM,
    SOURCE_REF = source.SOURCE_REF,
    SOURCE_FINGERPRINT = source.SOURCE_FINGERPRINT,
    SOURCE_MANIFEST_ID = source.SOURCE_MANIFEST_ID,
    SOURCE_RANK = source.SOURCE_RANK,
    EFFECTIVE_AT = source.EFFECTIVE_AT,
    EXPECTED_SOURCE_COUNT = source.EXPECTED_SOURCE_COUNT,
    OBSERVED_SOURCE_COUNT = source.OBSERVED_SOURCE_COUNT,
    MANIFEST_COMPLETE = source.MANIFEST_COMPLETE,
    WATERMARK_AT = source.WATERMARK_AT,
    ACTIVE = TRUE,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
    SOURCE_HEADER_ID, PERIOD_PAIR_ID, RUN_ID, PERIOD_START, PERIOD_END,
    SOURCE_KIND, SOURCE_SYSTEM, SOURCE_REF, SOURCE_FINGERPRINT,
    SOURCE_MANIFEST_ID, SOURCE_RANK, EFFECTIVE_AT, EXPECTED_SOURCE_COUNT,
    OBSERVED_SOURCE_COUNT, MANIFEST_COMPLETE, WATERMARK_AT, ACTIVE
) VALUES (
    source.SOURCE_HEADER_ID, source.PERIOD_PAIR_ID, source.RUN_ID,
    source.PERIOD_START, source.PERIOD_END, source.SOURCE_KIND,
    source.SOURCE_SYSTEM, source.SOURCE_REF, source.SOURCE_FINGERPRINT,
    source.SOURCE_MANIFEST_ID, source.SOURCE_RANK, source.EFFECTIVE_AT,
    source.EXPECTED_SOURCE_COUNT, source.OBSERVED_SOURCE_COUNT,
    source.MANIFEST_COMPLETE, source.WATERMARK_AT, source.ACTIVE
)
"""


_SOURCE_LINE_VALUE_COLUMNS = (
    "SOURCE_LINE_ID",
    "SOURCE_HEADER_ID",
    "PERIOD_PAIR_ID",
    "RUN_ID",
    "PERIOD_START",
    "PERIOD_END",
    "LINE_REF",
    "LINE_CLASS",
    "SERVICE_ID",
    "CIRCUIT_ID",
    "PRODUCT_TYPE",
    "LOCATION_A",
    "LOCATION_Z",
    "SERVICE_SEQUENCE",
    "SPEED_MBPS",
    "UNIT_COST",
    "CURRENCY",
    "SOURCE_SYSTEM",
    "SOURCE_REF",
    "SOURCE_FINGERPRINT",
    "SOURCE_RANK",
    "EFFECTIVE_AT",
    "LINE_FINGERPRINT",
    "NORMALIZED_IDENTITY_KEY",
    "NORMALIZED_IDENTITY_METHOD",
    "ARRIVED_AT",
    "OCCURRENCE_NO",
    "CHARGE_TYPE",
)


_SOURCE_LINE_MERGE_SQL = """
MERGE INTO SA_HIST_SOURCE_LINE AS target
USING (
    SELECT {source_value_columns}, TRUE AS ACTIVE
    FROM VALUES
        {value_rows}
    AS source_values ({source_columns})
) AS source
ON target.SOURCE_LINE_ID = source.SOURCE_LINE_ID
WHEN MATCHED THEN UPDATE SET
    SOURCE_HEADER_ID = source.SOURCE_HEADER_ID,
    PERIOD_PAIR_ID = source.PERIOD_PAIR_ID,
    RUN_ID = source.RUN_ID,
    PERIOD_START = source.PERIOD_START,
    PERIOD_END = source.PERIOD_END,
    LINE_REF = source.LINE_REF,
    LINE_CLASS = source.LINE_CLASS,
    SERVICE_ID = source.SERVICE_ID,
    CIRCUIT_ID = source.CIRCUIT_ID,
    PRODUCT_TYPE = source.PRODUCT_TYPE,
    LOCATION_A = source.LOCATION_A,
    LOCATION_Z = source.LOCATION_Z,
    SERVICE_SEQUENCE = source.SERVICE_SEQUENCE,
    SPEED_MBPS = source.SPEED_MBPS,
    UNIT_COST = source.UNIT_COST,
    CURRENCY = source.CURRENCY,
    SOURCE_SYSTEM = source.SOURCE_SYSTEM,
    SOURCE_REF = source.SOURCE_REF,
    SOURCE_FINGERPRINT = source.SOURCE_FINGERPRINT,
    SOURCE_RANK = source.SOURCE_RANK,
    EFFECTIVE_AT = source.EFFECTIVE_AT,
    LINE_FINGERPRINT = source.LINE_FINGERPRINT,
    NORMALIZED_IDENTITY_KEY = source.NORMALIZED_IDENTITY_KEY,
    NORMALIZED_IDENTITY_METHOD = source.NORMALIZED_IDENTITY_METHOD,
    ARRIVED_AT = source.ARRIVED_AT,
    OCCURRENCE_NO = source.OCCURRENCE_NO,
    CHARGE_TYPE = source.CHARGE_TYPE,
    ACTIVE = TRUE,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
    SOURCE_LINE_ID, SOURCE_HEADER_ID, PERIOD_PAIR_ID, RUN_ID, PERIOD_START,
    PERIOD_END, LINE_REF, LINE_CLASS, SERVICE_ID, CIRCUIT_ID, PRODUCT_TYPE,
    LOCATION_A, LOCATION_Z, SERVICE_SEQUENCE, SPEED_MBPS, UNIT_COST, CURRENCY,
    SOURCE_SYSTEM, SOURCE_REF, SOURCE_FINGERPRINT, SOURCE_RANK, EFFECTIVE_AT,
    LINE_FINGERPRINT, NORMALIZED_IDENTITY_KEY, NORMALIZED_IDENTITY_METHOD, ARRIVED_AT,
    OCCURRENCE_NO, CHARGE_TYPE, ACTIVE
) VALUES (
    source.SOURCE_LINE_ID, source.SOURCE_HEADER_ID, source.PERIOD_PAIR_ID,
    source.RUN_ID, source.PERIOD_START, source.PERIOD_END, source.LINE_REF,
    source.LINE_CLASS, source.SERVICE_ID, source.CIRCUIT_ID,
    source.PRODUCT_TYPE, source.LOCATION_A, source.LOCATION_Z,
    source.SERVICE_SEQUENCE, source.SPEED_MBPS, source.UNIT_COST,
    source.CURRENCY, source.SOURCE_SYSTEM, source.SOURCE_REF,
    source.SOURCE_FINGERPRINT, source.SOURCE_RANK, source.EFFECTIVE_AT,
    source.LINE_FINGERPRINT, source.NORMALIZED_IDENTITY_KEY,
    source.NORMALIZED_IDENTITY_METHOD, source.ARRIVED_AT, source.OCCURRENCE_NO,
    source.CHARGE_TYPE,
    source.ACTIVE
)
"""


_SOURCE_HEADER_RECONCILE_SQL = """
UPDATE SA_HIST_SOURCE_HEADER
SET ACTIVE = FALSE,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE PERIOD_PAIR_ID = %s
  AND PERIOD_START = %s
  AND ACTIVE = TRUE
"""

_SOURCE_LINE_RECONCILE_SQL = """
UPDATE SA_HIST_SOURCE_LINE
SET ACTIVE = FALSE,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE PERIOD_PAIR_ID = %s
  AND PERIOD_START = %s
  AND ACTIVE = TRUE
"""


_QUARANTINE_MERGE_SQL = """
MERGE INTO SA_HIST_QUARANTINE AS target
USING (
    SELECT %s AS QUARANTINE_ID, %s AS RUN_ID, %s AS PERIOD_PAIR_ID,
           %s AS SCOPE_KEY, %s AS PERIOD_START, %s AS PERIOD_END,
           %s AS CODE, %s AS REASON, %s AS IDENTITY_KEY,
           PARSE_JSON(%s) AS LINE_REFS, PARSE_JSON(%s) AS SOURCE_REFS,
           %s AS CANDIDATE_COUNT, PARSE_JSON(%s) AS CANDIDATE_SUMMARIES
) AS source
ON target.QUARANTINE_ID = source.QUARANTINE_ID
WHEN MATCHED THEN UPDATE SET
    RUN_ID = source.RUN_ID,
    PERIOD_PAIR_ID = source.PERIOD_PAIR_ID,
    CODE = source.CODE,
    REASON = source.REASON,
    LINE_REFS = source.LINE_REFS,
    SOURCE_REFS = source.SOURCE_REFS,
    CANDIDATE_COUNT = source.CANDIDATE_COUNT,
    CANDIDATE_SUMMARIES = source.CANDIDATE_SUMMARIES
WHEN NOT MATCHED THEN INSERT (
    QUARANTINE_ID, RUN_ID, PERIOD_PAIR_ID, SCOPE_KEY, PERIOD_START,
    PERIOD_END, CODE, REASON, IDENTITY_KEY, LINE_REFS, SOURCE_REFS,
    CANDIDATE_COUNT, CANDIDATE_SUMMARIES
) VALUES (
    source.QUARANTINE_ID, source.RUN_ID, source.PERIOD_PAIR_ID,
    source.SCOPE_KEY, source.PERIOD_START, source.PERIOD_END,
    source.CODE, source.REASON, source.IDENTITY_KEY, source.LINE_REFS,
    source.SOURCE_REFS, source.CANDIDATE_COUNT, source.CANDIDATE_SUMMARIES
)
"""


_FINDING_MERGE_SQL = """
MERGE INTO SA_HIST_FINDING AS target
USING (
    SELECT %s AS FINDING_ID, %s AS NATURAL_KEY, %s AS RUN_ID,
           %s AS PERIOD_PAIR_ID, %s AS SCOPE_KEY, %s AS ACCOUNT_SCOPE_KEY,
           %s AS VENDOR_SCOPE_KEY, %s AS ACCOUNT_PUBLIC_REF,
           %s AS VENDOR_PUBLIC_REF, %s AS IDENTITY_PUBLIC_REF,
           %s AS LINE_PUBLIC_REF, %s AS PRIOR_SOURCE_PUBLIC_REF,
           %s AS CURRENT_SOURCE_PUBLIC_REF, %s AS SOURCE_PUBLIC_FINGERPRINT,
           %s AS PRIOR_PERIOD_START,
           %s AS CURRENT_PERIOD_START, %s AS PRIOR_PERIOD_END,
           %s AS CURRENT_PERIOD_END, %s AS IDENTITY_KEY,
           %s AS IDENTITY_METHOD, PARSE_JSON(%s) AS IDENTITY_EVIDENCE,
           %s AS LINE_REF, %s AS FINDING_TYPE, %s AS RULE_CODE,
           %s AS PREVIOUS_SPEED_MBPS, %s AS CURRENT_SPEED_MBPS,
           %s AS SPEED_DELTA_MBPS, %s AS SPEED_TOLERANCE_MBPS,
           %s AS PREVIOUS_UNIT_COST, %s AS CURRENT_UNIT_COST,
           %s AS UNIT_COST_DELTA, %s AS UNIT_COST_TOLERANCE,
           %s AS PREVIOUS_CURRENCY, %s AS CURRENT_CURRENCY,
           %s AS PRIOR_SOURCE_REF, %s AS CURRENT_SOURCE_REF,
           %s AS SOURCE_FINGERPRINT, %s AS MATCH_CONFIDENCE,
           %s AS DATA_QUALITY_STATE, %s AS SEVERITY,
           %s AS REVIEW_STATUS, %s AS REVIEW_OWNER_ROLE,
           %s AS REVIEW_COMMENT, %s AS SUPERSEDES_FINDING_ID,
           %s AS SUPERSEDED_BY_FINDING_ID, FALSE AS AFFECTS_PAYMENT,
           %s AS RULE_VERSION, %s AS NORMALIZER_VERSION,
           %s AS LEDGER_CONTRACT_VERSION, %s AS OUTPUT_CONTRACT_VERSION
) AS source
ON target.NATURAL_KEY = source.NATURAL_KEY
WHEN MATCHED THEN UPDATE SET
    RUN_ID = source.RUN_ID,
    ACCOUNT_PUBLIC_REF = source.ACCOUNT_PUBLIC_REF,
    VENDOR_PUBLIC_REF = source.VENDOR_PUBLIC_REF,
    IDENTITY_PUBLIC_REF = source.IDENTITY_PUBLIC_REF,
    LINE_PUBLIC_REF = source.LINE_PUBLIC_REF,
    PRIOR_SOURCE_PUBLIC_REF = source.PRIOR_SOURCE_PUBLIC_REF,
    CURRENT_SOURCE_PUBLIC_REF = source.CURRENT_SOURCE_PUBLIC_REF,
    SOURCE_PUBLIC_FINGERPRINT = source.SOURCE_PUBLIC_FINGERPRINT,
    DATA_QUALITY_STATE = source.DATA_QUALITY_STATE,
    REVIEW_STATUS = CASE
        WHEN target.REVIEW_STATUS = 'SUPERSEDED' THEN source.REVIEW_STATUS
        ELSE target.REVIEW_STATUS
    END,
    REVIEW_OWNER_ROLE = CASE
        WHEN target.REVIEW_STATUS = 'SUPERSEDED' THEN source.REVIEW_OWNER_ROLE
        ELSE target.REVIEW_OWNER_ROLE
    END,
    REVIEW_COMMENT = CASE
        WHEN target.REVIEW_STATUS = 'SUPERSEDED' THEN source.REVIEW_COMMENT
        ELSE target.REVIEW_COMMENT
    END,
    SUPERSEDES_FINDING_ID = source.SUPERSEDES_FINDING_ID,
    SUPERSEDED_BY_FINDING_ID = source.SUPERSEDED_BY_FINDING_ID,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
    FINDING_ID, NATURAL_KEY, RUN_ID, PERIOD_PAIR_ID, SCOPE_KEY,
    ACCOUNT_SCOPE_KEY, VENDOR_SCOPE_KEY, ACCOUNT_PUBLIC_REF,
    VENDOR_PUBLIC_REF, IDENTITY_PUBLIC_REF, LINE_PUBLIC_REF,
    PRIOR_SOURCE_PUBLIC_REF, CURRENT_SOURCE_PUBLIC_REF, SOURCE_PUBLIC_FINGERPRINT,
    PRIOR_PERIOD_START,
    CURRENT_PERIOD_START, PRIOR_PERIOD_END, CURRENT_PERIOD_END,
    IDENTITY_KEY, IDENTITY_METHOD, IDENTITY_EVIDENCE, LINE_REF,
    FINDING_TYPE, RULE_CODE, PREVIOUS_SPEED_MBPS, CURRENT_SPEED_MBPS,
    SPEED_DELTA_MBPS, SPEED_TOLERANCE_MBPS, PREVIOUS_UNIT_COST,
    CURRENT_UNIT_COST, UNIT_COST_DELTA, UNIT_COST_TOLERANCE,
    PREVIOUS_CURRENCY, CURRENT_CURRENCY, PRIOR_SOURCE_REF,
    CURRENT_SOURCE_REF, SOURCE_FINGERPRINT, MATCH_CONFIDENCE,
    DATA_QUALITY_STATE, SEVERITY, REVIEW_STATUS, REVIEW_OWNER_ROLE,
    REVIEW_COMMENT, SUPERSEDES_FINDING_ID, SUPERSEDED_BY_FINDING_ID,
    AFFECTS_PAYMENT, RULE_VERSION, NORMALIZER_VERSION,
    LEDGER_CONTRACT_VERSION, OUTPUT_CONTRACT_VERSION
) VALUES (
    source.FINDING_ID, source.NATURAL_KEY, source.RUN_ID,
    source.PERIOD_PAIR_ID, source.SCOPE_KEY, source.ACCOUNT_SCOPE_KEY,
    source.VENDOR_SCOPE_KEY, source.ACCOUNT_PUBLIC_REF,
    source.VENDOR_PUBLIC_REF, source.IDENTITY_PUBLIC_REF,
    source.LINE_PUBLIC_REF, source.PRIOR_SOURCE_PUBLIC_REF,
    source.CURRENT_SOURCE_PUBLIC_REF, source.SOURCE_PUBLIC_FINGERPRINT,
    source.PRIOR_PERIOD_START,
    source.CURRENT_PERIOD_START, source.PRIOR_PERIOD_END,
    source.CURRENT_PERIOD_END, source.IDENTITY_KEY,
    source.IDENTITY_METHOD, source.IDENTITY_EVIDENCE, source.LINE_REF,
    source.FINDING_TYPE, source.RULE_CODE, source.PREVIOUS_SPEED_MBPS,
    source.CURRENT_SPEED_MBPS, source.SPEED_DELTA_MBPS,
    source.SPEED_TOLERANCE_MBPS, source.PREVIOUS_UNIT_COST,
    source.CURRENT_UNIT_COST, source.UNIT_COST_DELTA,
    source.UNIT_COST_TOLERANCE, source.PREVIOUS_CURRENCY,
    source.CURRENT_CURRENCY, source.PRIOR_SOURCE_REF,
    source.CURRENT_SOURCE_REF, source.SOURCE_FINGERPRINT,
    source.MATCH_CONFIDENCE, source.DATA_QUALITY_STATE, source.SEVERITY,
    source.REVIEW_STATUS, source.REVIEW_OWNER_ROLE, source.REVIEW_COMMENT,
    source.SUPERSEDES_FINDING_ID, source.SUPERSEDED_BY_FINDING_ID,
    source.AFFECTS_PAYMENT, source.RULE_VERSION, source.NORMALIZER_VERSION,
    source.LEDGER_CONTRACT_VERSION, source.OUTPUT_CONTRACT_VERSION
)
"""

_FINDING_SUPERSEDE_SELECT_SQL = """
SELECT FINDING_ID, REVIEW_STATUS, REVIEW_OWNER_ROLE, REVIEW_COMMENT
FROM SA_HIST_FINDING
WHERE ACCOUNT_SCOPE_KEY = %s
  AND VENDOR_SCOPE_KEY = %s
  AND CURRENT_PERIOD_START = %s
  AND CURRENT_PERIOD_END = %s
  AND IDENTITY_KEY = %s
  AND NATURAL_KEY <> %s
  AND REVIEW_STATUS <> 'SUPERSEDED'
ORDER BY FINDING_ID DESC
"""

_FINDING_SUPERSEDE_UPDATE_SQL = """
UPDATE SA_HIST_FINDING
SET REVIEW_STATUS = 'SUPERSEDED',
    SUPERSEDED_BY_FINDING_ID = %s,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE FINDING_ID = %s
  AND REVIEW_STATUS <> 'SUPERSEDED'
"""

_OUTBOX_SUPERSEDE_UPDATE_SQL = """
UPDATE SA_HIST_OUTBOX
SET STATE = 'SUPERSEDED',
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE FINDING_ID = %s
  AND STATE IN ('PENDING', 'RETRY', 'SENDING', 'PUBLISHED')
"""

_FINDING_RECONCILE_SELECT_SQL = """
SELECT FINDING_ID
FROM SA_HIST_FINDING
WHERE ACCOUNT_SCOPE_KEY = %s
  AND VENDOR_SCOPE_KEY = %s
  AND CURRENT_PERIOD_START = %s
  AND CURRENT_PERIOD_END = %s
  AND PRIOR_PERIOD_START = %s
  AND PRIOR_PERIOD_END = %s
  AND PERIOD_PAIR_ID = %s
  AND REVIEW_STATUS <> 'SUPERSEDED'
"""

_FINDING_RECONCILE_UPDATE_SQL = """
UPDATE SA_HIST_FINDING
SET REVIEW_STATUS = 'SUPERSEDED',
    SUPERSEDED_BY_FINDING_ID = NULL,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE FINDING_ID = %s
  AND PERIOD_PAIR_ID = %s
  AND REVIEW_STATUS <> 'SUPERSEDED'
"""

_OUTBOX_RECONCILE_UPDATE_SQL = """
UPDATE SA_HIST_OUTBOX
SET STATE = 'SUPERSEDED',
    UPDATED_AT = CURRENT_TIMESTAMP()
WHERE FINDING_ID = %s
  AND PERIOD_PAIR_ID = %s
  AND STATE IN ('PENDING', 'RETRY', 'SENDING', 'PUBLISHED')
"""

_OUTBOX_MERGE_SQL = """
MERGE INTO SA_HIST_OUTBOX AS target
USING (
    SELECT %s AS EVENT_ID, %s AS IDEMPOTENCY_KEY, %s AS RUN_ID,
           %s AS PERIOD_PAIR_ID, %s AS FINDING_ID, %s AS SCOPE_KEY,
           %s AS EVENT_TYPE, %s AS CONTRACT_VERSION,
           PARSE_JSON(%s) AS PAYLOAD
) AS source
ON target.IDEMPOTENCY_KEY = source.IDEMPOTENCY_KEY
WHEN MATCHED THEN UPDATE SET
    FINDING_ID = source.FINDING_ID,
    PAYLOAD = source.PAYLOAD,
    STATE = CASE WHEN target.STATE = 'SUPERSEDED' THEN 'PENDING' ELSE target.STATE END,
    UPDATED_AT = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
    EVENT_ID, IDEMPOTENCY_KEY, RUN_ID, PERIOD_PAIR_ID, FINDING_ID,
    SCOPE_KEY, EVENT_TYPE, CONTRACT_VERSION, PAYLOAD
) VALUES (
    source.EVENT_ID, source.IDEMPOTENCY_KEY, source.RUN_ID,
    source.PERIOD_PAIR_ID, source.FINDING_ID, source.SCOPE_KEY,
    source.EVENT_TYPE, source.CONTRACT_VERSION, source.PAYLOAD
)
"""


def _default_connection_factory() -> Any:
    from src.shared import get_snowflake_connection

    return get_snowflake_connection()


def _period_lines_for_persistence(period: HistoricalPeriod) -> tuple[HistoricalLine, ...]:
    return tuple(period.lines)


@dataclass(frozen=True)
class _SourceHeaderSpec:
    header_id: str
    external_header_id: str | None
    source_ref: str
    source_fingerprint: str
    source_manifest_id: str | None
    source_kind: str = "INVOICE_LINE_SOURCE"
    source_system: str = "unknown"
    source_rank: Any = 3
    effective_at: Any = None
    expected_source_count: Any = None
    observed_source_count: Any = None
    manifest_complete: Any = False
    watermark_at: Any = None


@dataclass(frozen=True)
class _SourcePersistenceRecord:
    line: HistoricalLine | None
    header: _SourceHeaderSpec


def _lineage_text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    return text or None


def _source_persistence_records(
    period: HistoricalPeriod,
    *,
    period_pair_id: str,
    run_id: str,
) -> tuple[_SourcePersistenceRecord, ...]:
    if period.period_start is None or period.period_end is None:
        return ()
    records: list[_SourcePersistenceRecord] = []
    headers: dict[tuple[str, str, str], _SourceHeaderSpec] = {}
    headers_by_external_id: dict[str, list[_SourceHeaderSpec]] = {}
    header_order: list[str] = []
    used_headers: set[str] = set()
    period_manifest_id = period.source_manifest_id
    if period_manifest_id is None and len(period.source_manifest_ids) == 1:
        period_manifest_id = period.source_manifest_ids[0]

    def add_header(
        source_ref: str | None,
        source_manifest_id: str | None,
        *,
        header_id: str | None = None,
        source_fingerprint: str | None = None,
        source_header: Mapping[str, Any] | None = None,
        line: HistoricalLine | None = None,
    ) -> _SourceHeaderSpec:
        source_ref = source_ref or "period:" + period_pair_id + ":" + period.period_start.isoformat()
        source_manifest_id = source_manifest_id or period_manifest_id
        source_fingerprint = source_fingerprint or _hash(
            _stable_json(
                {
                    "source_ref": source_ref,
                    "source_manifest_id": source_manifest_id,
                }
            )
        )
        source_header = source_header or {}
        supplied_header_id = _lineage_text(header_id)
        lineage_key = (
            normalize_identity(source_ref),
            source_fingerprint,
            normalize_identity(source_manifest_id),
        )
        generated_id = "sh_" + _hash(
            "|".join(
                (
                    period_pair_id,
                    period.period_start.isoformat(),
                    source_ref,
                    source_fingerprint,
                    source_manifest_id or "",
                )
            )
        )[:32]
        effective_header_id = generated_id
        header_key = lineage_key
        if header_key in headers:
            return headers[header_key]
        line_source_system = line.source_system if line is not None else None
        spec = _SourceHeaderSpec(
            header_id=effective_header_id,
            external_header_id=supplied_header_id,
            source_ref=source_ref,
            source_fingerprint=source_fingerprint,
            source_manifest_id=source_manifest_id,
            source_kind=_lineage_text(
                source_header.get("source_kind") or source_header.get("kind")
            ) or "INVOICE_LINE_SOURCE",
            source_system=_lineage_text(
                source_header.get("source_system")
            ) or line_source_system or "unknown",
            source_rank=source_header.get("source_rank") or (
                line.source_rank if line is not None else 3
            ),
            effective_at=source_header.get("effective_at"),
            expected_source_count=source_header.get(
                "expected", source_header.get("expected_source_count", period.expected_source_count)
            ),
            observed_source_count=source_header.get(
                "observed", source_header.get("observed_source_count", period.observed_source_count)
            ),
            manifest_complete=source_header.get(
                "manifest_complete",
                source_header.get("complete", period.source_manifest_complete),
            ),
            watermark_at=source_header.get(
                "watermark", source_header.get("watermark_at", period.watermark_at)
            ),
        )
        headers[header_key] = spec
        if supplied_header_id:
            headers_by_external_id.setdefault(normalize_identity(supplied_header_id), []).append(spec)
        header_order.append(header_key)
        return spec

    source_headers = tuple(period.source_headers)
    for source_header in source_headers:
        if not isinstance(source_header, Mapping):
            continue
        source_manifest_id = _lineage_text(
            source_header.get("manifest_id") or source_header.get("source_manifest_id")
        )
        source_ref = _lineage_text(
            source_header.get("source_ref")
            or source_header.get("header_ref")
            or source_manifest_id
        )
        source_fingerprint = _lineage_text(
            source_header.get("source_fingerprint")
            or source_header.get("header_fingerprint")
            or source_header.get("fingerprint")
        )
        add_header(
            source_ref,
            source_manifest_id,
            header_id=_lineage_text(
                source_header.get("header_id") or source_header.get("source_header_id")
            ),
            source_fingerprint=source_fingerprint,
            source_header=source_header,
        )

    def resolve_header(line: HistoricalLine) -> _SourceHeaderSpec:
        explicit_key = normalize_identity(line.source_header_id)
        candidates = list(headers_by_external_id.get(explicit_key, ())) if explicit_key else []
        if not candidates:
            candidates = [
                item
                for item in headers.values()
                if normalize_identity(item.source_ref) == normalize_identity(line.source_ref)
            ]
        if line.source_manifest_id:
            manifest_matches = [
                item
                for item in candidates
                if normalize_identity(item.source_manifest_id) == normalize_identity(line.source_manifest_id)
            ]
            if manifest_matches:
                candidates = manifest_matches
        if len(candidates) > 1 and line.source_fingerprint:
            fingerprint_matches = [
                item
                for item in candidates
                if item.source_fingerprint == line.source_fingerprint
            ]
            if fingerprint_matches:
                candidates = fingerprint_matches
        if len(candidates) == 1:
            return candidates[0]
        line_fingerprint = _line_fingerprint(line)
        if explicit_key:
            return add_header(
                line.source_ref,
                line.source_manifest_id,
                header_id=line.source_header_id,
                source_fingerprint=line.source_fingerprint,
                line=line,
            )
        if candidates:
            return add_header(
                line.source_ref or "unavailable:" + line_fingerprint[:32],
                line.source_manifest_id,
                source_fingerprint=line.source_fingerprint or line_fingerprint,
                line=line,
            )
        return add_header(
            line.source_ref or "unavailable:" + line_fingerprint[:32],
            line.source_manifest_id,
            line=line,
        )

    for line in _period_lines_for_persistence(period):
        header = resolve_header(line)
        used_headers.add(header.header_id)
        records.append(_SourcePersistenceRecord(line=line, header=header))

    if not headers:
        add_header(period_manifest_id, period_manifest_id)
    for header_key in header_order:
        header = headers[header_key]
        if header.header_id not in used_headers:
            records.append(_SourcePersistenceRecord(line=None, header=header))
    return tuple(records)


def _source_period_is_authoritative(period: HistoricalPeriod | None) -> bool:
    return bool(
        period
        and period.source_manifest_complete
        and not period.source_evidence_invalid
        and period.expected_source_count is not None
        and period.observed_source_count is not None
        and period.expected_source_count == period.observed_source_count
        and period.watermark_at is not None
        and period.period_end is not None
        and period.watermark_at
        >= datetime.combine(period.period_end, datetime.min.time(), tzinfo=timezone.utc) + WATERMARK_DELAY
    )


def _source_reconciliation_allowed(result: ComparisonResult) -> bool:
    return _trusted_authoritative_result(result)


def _trusted_authoritative_result(result: ComparisonResult) -> bool:
    return bool(
        result.data_quality_state == "COMPLETE"
        and not result.quarantines
        and _source_period_is_authoritative(result.prior_period)
        and _source_period_is_authoritative(result.current_period)
    )


def _trusted_zero_finding_result(result: ComparisonResult) -> bool:
    return _trusted_authoritative_result(result) and not result.findings


def _execute_many(cursor: Any, sql: str, params: Sequence[tuple[Any, ...]]) -> None:
    if not params:
        return
    executemany = getattr(cursor, "executemany", None)
    if callable(executemany):
        executemany(sql, params)
        return
    for row in params:
        cursor.execute(sql, row)


def _source_line_merge_sql(row_count: int) -> str:
    if row_count < 1:
        raise ValueError("source line merge requires at least one row")
    row_placeholders = "(" + ", ".join("%s" for _ in _SOURCE_LINE_VALUE_COLUMNS) + ")"
    return _SOURCE_LINE_MERGE_SQL.format(
        source_value_columns=", ".join(f"source_values.{column}" for column in _SOURCE_LINE_VALUE_COLUMNS),
        source_columns=", ".join(_SOURCE_LINE_VALUE_COLUMNS),
        value_rows=",\n        ".join(row_placeholders for _ in range(row_count)),
    )


def _execute_source_line_merges(cursor: Any, params: Sequence[tuple[Any, ...]]) -> None:
    for start in range(0, len(params), SOURCE_LINE_MERGE_CHUNK_SIZE):
        chunk = params[start : start + SOURCE_LINE_MERGE_CHUNK_SIZE]
        cursor.execute(
            _source_line_merge_sql(len(chunk)),
            tuple(value for row in chunk for value in row),
        )


class SnowflakeHistoricalLedger:
    """Persist a comparison with one transaction and MERGE idempotency keys."""

    def __init__(self, connection_factory: Callable[[], Any] | None = None) -> None:
        self.connection_factory = connection_factory or _default_connection_factory

    def commit(self, result: ComparisonResult, *, claim_token: str | None = None) -> ComparisonResult:
        connection = self.connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("BEGIN")
            input_fingerprint = _comparison_input_fingerprint(result)
            manifest_hash = _hash(_stable_json([item.to_dict() for item in result.quarantines]))
            cursor.execute(
                _RUN_MERGE_SQL,
                (
                    result.run_id,
                    result.scope_key,
                    result.account_scope_key,
                    result.vendor_scope_key,
                    result.prior_period_start,
                    result.prior_period_end,
                    result.current_period_start,
                    result.current_period_end,
                    result.data_quality_state,
                    result.enabled,
                    result.rule_version,
                    result.normalizer_version,
                    result.ledger_contract_version,
                    OUTPUT_CONTRACT_VERSION,
                    SCHEMA_VERSION,
                    input_fingerprint,
                    manifest_hash,
                ),
            )
            pair_id = result.period_pair_id or (
                "hp_"
                + _hash(
                    "|".join((result.scope_key, result.prior_period_start or "", result.current_period_start or ""))
                )[:32]
            )
            if result.prior_period_start and result.current_period_start:
                prior_period = result.prior_period
                current_period = result.current_period
                adjacent = bool(
                    prior_period
                    and current_period
                    and (
                        prior_period.period_sequence is not None
                        and current_period.period_sequence is not None
                        and current_period.period_sequence == prior_period.period_sequence + 1
                    )
                )
                cursor.execute(
                    _PERIOD_PAIR_MERGE_SQL,
                    (
                        pair_id,
                        result.run_id,
                        result.scope_key,
                        result.prior_period_start,
                        result.prior_period_end,
                        result.current_period_start,
                        result.current_period_end,
                        prior_period.total_amount if prior_period else None,
                        current_period.total_amount if current_period else None,
                        (
                            current_period.total_amount - prior_period.total_amount
                            if prior_period
                            and current_period
                            and prior_period.total_amount is not None
                            and current_period.total_amount is not None
                            else None
                        ),
                        prior_period.currency if prior_period else None,
                        current_period.currency if current_period else None,
                        prior_period.period_sequence if prior_period else None,
                        current_period.period_sequence if current_period else None,
                        adjacent,
                        result.data_quality_state,
                        prior_period.watermark_at if prior_period else None,
                        current_period.watermark_at if current_period else None,
                        (
                            (prior_period.source_window_start if prior_period else None)
                            or (current_period.source_window_start if current_period else None)
                        ),
                        (
                            (current_period.source_window_end if current_period else None)
                            or (prior_period.source_window_end if prior_period else None)
                        ),
                        result.inventory_required,
                        claim_token,
                    ),
                )
                if getattr(cursor, "rowcount", 1) == 0:
                    raise AtomicCommitError("historical period pair claim was lost")
            source_header_params: dict[str, tuple[Any, ...]] = {}
            source_line_params: list[tuple[Any, ...]] = []
            source_reconciliation: list[tuple[HistoricalPeriod, tuple[str, ...], tuple[str, ...]]] = []
            for period in (result.prior_period, result.current_period):
                if period is None:
                    continue
                persistence_records = _source_persistence_records(
                    period,
                    period_pair_id=pair_id,
                    run_id=result.run_id,
                )
                line_occurrences: dict[tuple[str, str, str, str], int] = {}
                line_counts: dict[tuple[str, str, str], int] = {}
                for record in persistence_records:
                    line = record.line
                    if line is None:
                        continue
                    primary_identity = (
                        _identity_candidates(line)[0][1]
                        if _identity_candidates(line)
                        else "line_ref:" + line.line_ref
                    )
                    key = (record.header.header_id, line.line_ref, primary_identity)
                    line_counts[key] = line_counts.get(key, 0) + 1
                header_ids: list[str] = []
                line_ids: list[str] = []
                for record in persistence_records:
                    line = record.line
                    header = record.header
                    header_id = header.header_id
                    if header_id not in header_ids:
                        header_ids.append(header_id)
                    source_header_params.setdefault(
                        header_id,
                        (
                            header_id,
                            pair_id,
                            result.run_id,
                            period.period_start,
                            period.period_end,
                            header.source_kind,
                            line.source_system if line is not None and line.source_system else header.source_system,
                            header.source_ref,
                            header.source_fingerprint,
                            header.source_manifest_id,
                            line.source_rank if line is not None else header.source_rank,
                            line.effective_at if line is not None else header.effective_at,
                            header.expected_source_count,
                            header.observed_source_count,
                            header.manifest_complete,
                            header.watermark_at,
                        ),
                    )
                    if line is None:
                        continue
                    candidates = _identity_candidates(line)
                    line_fingerprint = _line_fingerprint(line)
                    primary_identity = (
                        candidates[0][1] if candidates else "line_ref:" + line.line_ref
                    )
                    identity_key = (header_id, line.line_ref, primary_identity)
                    occurrence_key = (*identity_key, line_fingerprint)
                    occurrence = line_occurrences.get(occurrence_key, 0)
                    line_occurrences[occurrence_key] = occurrence + 1
                    line_identity = "|".join((line.line_ref, primary_identity))
                    if line_counts[identity_key] > 1:
                        line_identity = "|".join(
                            (line.line_ref, primary_identity, line_fingerprint, str(occurrence))
                        )
                    source_line_id = "sl_" + _hash("|".join((header_id, line_identity)))[:32]
                    line_ids.append(source_line_id)
                    line_source_fingerprint = line.source_fingerprint or line_fingerprint
                    source_line_params.append(
                        (
                            source_line_id,
                            header_id,
                            pair_id,
                            result.run_id,
                            period.period_start,
                            period.period_end,
                            line.line_ref,
                            line.line_class,
                            line.service_id,
                            line.circuit_id,
                            line.product_type,
                            line.location_a,
                            line.location_z,
                            line.service_sequence,
                            line.speed_mbps,
                            line.unit_cost,
                            line.currency,
                            line.source_system or "unknown",
                            line.source_ref or header.source_ref,
                            line_source_fingerprint,
                            line.source_rank,
                            line.effective_at,
                            line_fingerprint,
                            _stable_json([candidate[1] for candidate in candidates]),
                            _stable_json([candidate[0] for candidate in candidates]),
                            line.arrived_at,
                            occurrence,
                            line.charge_type,
                        )
                    )
                source_reconciliation.append(
                    (period, tuple(header_ids), tuple(line_ids))
                )
            _execute_many(cursor, _SOURCE_HEADER_MERGE_SQL, tuple(source_header_params.values()))
            _execute_source_line_merges(cursor, source_line_params)
            for period, header_ids, line_ids in source_reconciliation:
                if (
                    not _source_reconciliation_allowed(result)
                    or not _source_period_is_authoritative(period)
                ):
                    continue
                header_sql = _SOURCE_HEADER_RECONCILE_SQL
                header_params: tuple[Any, ...] = (pair_id, period.period_start)
                if header_ids:
                    header_sql += "  AND SOURCE_HEADER_ID NOT IN (" + ", ".join(
                        "%s" for _ in header_ids
                    ) + ")"
                    header_params += header_ids
                cursor.execute(header_sql, header_params)
                line_sql = _SOURCE_LINE_RECONCILE_SQL
                line_params: tuple[Any, ...] = (pair_id, period.period_start)
                if line_ids:
                    line_sql += "  AND SOURCE_LINE_ID NOT IN (" + ", ".join(
                        "%s" for _ in line_ids
                    ) + ")"
                    line_params += line_ids
                cursor.execute(line_sql, line_params)
            for quarantine in result.quarantines:
                quarantine_id = "hq_" + _hash(
                    "|".join(
                        (
                            result.run_id,
                            pair_id,
                            quarantine.code,
                            quarantine.identity_key or "",
                            quarantine.period_start or "",
                            quarantine.period_end or "",
                        )
                    )
                )[:32]
                cursor.execute(
                    _QUARANTINE_MERGE_SQL,
                    (
                        quarantine_id,
                        result.run_id,
                        pair_id,
                        result.scope_key,
                        quarantine.period_start,
                        quarantine.period_end,
                        quarantine.code,
                        quarantine.reason,
                        quarantine.identity_key,
                        _stable_json(list(quarantine.line_refs)),
                        _stable_json({"status": "UNAVAILABLE_EVIDENCE", "reason": "redacted"}),
                        quarantine.candidate_count,
                        _stable_json(list(quarantine.candidate_summaries)),
                    ),
                )
            persisted_findings: list[HistoricalFinding] = []
            for finding in result.findings:
                superseded_rows: list[tuple[Any, ...]] = []
                if _trusted_authoritative_result(result) and hasattr(cursor, "fetchall"):
                    cursor.execute(
                        _FINDING_SUPERSEDE_SELECT_SQL,
                        (
                            finding.account_scope_key,
                            finding.vendor_scope_key,
                            finding.current_period_start,
                            finding.current_period_end,
                            finding.identity_key,
                            finding.natural_key,
                        ),
                    )
                    for row in cursor.fetchall() or ():
                        if isinstance(row, Mapping):
                            candidate = (
                                row.get("FINDING_ID"),
                                row.get("REVIEW_STATUS"),
                                row.get("REVIEW_OWNER_ROLE"),
                                row.get("REVIEW_COMMENT"),
                            )
                        else:
                            candidate = tuple(row[:4])
                        if candidate[0]:
                            superseded_rows.append(candidate)
                if superseded_rows:
                    old_finding_id, old_review_status, old_owner_role, old_comment = superseded_rows[0]
                    for old_id, _, _, _ in superseded_rows:
                        cursor.execute(
                            _FINDING_SUPERSEDE_UPDATE_SQL,
                            (finding.finding_id, old_id),
                        )
                        cursor.execute(_OUTBOX_SUPERSEDE_UPDATE_SQL, (old_id,))
                    finding = replace(
                        finding,
                        review_status=old_review_status or finding.review_status,
                        review_owner_role=old_owner_role or finding.review_owner_role,
                        review_comment=old_comment,
                        supersedes_finding_id=str(old_finding_id),
                    )
                cursor.execute(
                    _FINDING_MERGE_SQL,
                    (
                        finding.finding_id,
                        finding.natural_key,
                        result.run_id,
                        pair_id,
                        result.scope_key,
                        finding.account_scope_key,
                        finding.vendor_scope_key,
                        mask_scope_ref(finding.account_scope_key),
                        mask_scope_ref(finding.vendor_scope_key),
                        mask_scope_ref(finding.identity_key),
                        mask_scope_ref(finding.line_ref),
                        mask_scope_ref(finding.prior_source_ref) if finding.prior_source_ref else None,
                        mask_scope_ref(finding.current_source_ref) if finding.current_source_ref else None,
                        mask_scope_ref(finding.source_fingerprint),
                        finding.prior_period_start,
                        finding.current_period_start,
                        finding.prior_period_end,
                        finding.current_period_end,
                        finding.identity_key,
                        finding.identity_method,
                        _stable_json(dict(finding.identity_evidence)),
                        finding.line_ref,
                        finding.finding_type,
                        finding.rule_code,
                        finding.previous_speed_mbps,
                        finding.current_speed_mbps,
                        finding.speed_delta_mbps,
                        finding.speed_tolerance_mbps,
                        finding.previous_unit_cost,
                        finding.current_unit_cost,
                        finding.unit_cost_delta,
                        finding.unit_cost_tolerance,
                        finding.previous_currency,
                        finding.current_currency,
                        mask_scope_ref(finding.prior_source_ref) if finding.prior_source_ref else None,
                        mask_scope_ref(finding.current_source_ref) if finding.current_source_ref else None,
                        finding.source_fingerprint,
                        finding.match_confidence,
                        finding.data_quality_state,
                        finding.severity,
                        finding.review_status,
                        finding.review_owner_role,
                        finding.review_comment,
                        finding.supersedes_finding_id,
                        finding.superseded_by_finding_id,
                        finding.rule_version,
                        finding.normalizer_version,
                        finding.ledger_contract_version,
                        OUTPUT_CONTRACT_VERSION,
                    ),
                )
                persisted_findings.append(finding)
            if _trusted_authoritative_result(result):
                current_finding_ids = {finding.finding_id for finding in result.findings}
                cursor.execute(
                    _FINDING_RECONCILE_SELECT_SQL,
                    (
                        result.account_scope_key,
                        result.vendor_scope_key,
                        result.current_period_start,
                        result.current_period_end,
                        result.prior_period_start,
                        result.prior_period_end,
                        pair_id,
                    ),
                )
                stale_finding_ids: list[str] = []
                fetchall = getattr(cursor, "fetchall", None)
                rows = fetchall() if callable(fetchall) else ()
                for row in rows or ():
                    finding_id = row.get("FINDING_ID") if isinstance(row, Mapping) else row[0]
                    if finding_id and str(finding_id) not in current_finding_ids:
                        stale_finding_ids.append(str(finding_id))
                for stale_finding_id in stale_finding_ids:
                    cursor.execute(
                        _FINDING_RECONCILE_UPDATE_SQL,
                        (stale_finding_id, pair_id),
                    )
                    cursor.execute(
                        _OUTBOX_RECONCILE_UPDATE_SQL,
                        (stale_finding_id, pair_id),
                    )
            persisted_events = tuple(
                _event_for_finding(finding, result.scope_key) for finding in persisted_findings
            )
            for event in persisted_events:
                validate_output(event.payload)
                cursor.execute(
                    _OUTBOX_MERGE_SQL,
                    (
                        event.event_id,
                        event.idempotency_key,
                        result.run_id,
                        pair_id,
                        event.finding_id,
                        event.scope_key,
                        event.event_type,
                        OUTPUT_CONTRACT_VERSION,
                        _stable_json(dict(event.payload)),
                    ),
                )
            cursor.execute("COMMIT")
            return replace(result, findings=tuple(persisted_findings), events=persisted_events)
        except Exception:
            try:
                if hasattr(connection, "rollback"):
                    connection.rollback()
                elif cursor is not None:
                    cursor.execute("ROLLBACK")
            finally:
                raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()


class HistoricalOrchestrator:
    """Isolated wrapper that never invokes current anomaly or model paths."""

    def __init__(self, *, ledger: HistoricalLedger | None = None, enabled: bool | None = None) -> None:
        self.ledger = ledger
        configured = historical_enabled()
        self.enabled = configured if enabled is None else configured and bool(enabled)

    def process(self, prior: Any, current: Any, **kwargs: Any) -> ComparisonResult:
        account = kwargs.get("account_scope_key", "")
        vendor = kwargs.get("vendor_scope_key", "")
        run_id = kwargs.get("run_id")
        raw_period_pair_id = kwargs.pop("period_pair_id", None)
        period_pair_id = str(raw_period_pair_id).strip() if raw_period_pair_id is not None else None
        if not self.enabled or not historical_enabled() or (self.ledger and self.ledger.rolled_back):
            return _disabled_result(account, vendor, run_id)
        result = compare_historical_lines(prior, current, **kwargs)
        if period_pair_id:
            result = replace(result, period_pair_id=period_pair_id)
        return self.ledger.commit(result) if self.ledger else result


def run_historical_comparison(
    prior: Any,
    current: Any,
    *,
    enabled: bool | None = None,
    ledger: HistoricalLedger | None = None,
    **kwargs: Any,
) -> ComparisonResult:
    """Run the isolated comparison only when explicitly enabled."""

    return HistoricalOrchestrator(ledger=ledger, enabled=enabled).process(prior, current, **kwargs)
