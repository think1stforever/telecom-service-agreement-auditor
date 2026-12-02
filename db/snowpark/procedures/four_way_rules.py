"""Pure-Python 4-way reconciliation, confidence gating, and threshold helpers.

Designed for deterministic offline unit testing as well as direct import from
Snowpark procedures and Azure Function pipelines without requiring an active
Snowflake connection.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable

_LOG = logging.getLogger("sa.four_way_rules")

_VALID_SEVERITIES = frozenset({"low", "medium", "high", "critical"})
_NON_RECURRING_CHARGE_TYPES = frozenset({"nrc", "adjustment", "credit", "reversal"})
_DISCONNECTED_STATUSES = frozenset({
    "disconnected",
    "deactivated",
    "terminated",
    "cancelled",
    "canceled",
    "inactive",
    "decommissioned",
})
_USAC_KEYWORDS = ("usac", "rhc", "universal service", "hcf")


@dataclass(frozen=True)
class RuleThresholds:
    """Configurable anomaly and governance thresholds backed by SA_RULE_CONFIG."""

    price_variance_low_pct: Decimal = Decimal("5.0")
    price_variance_medium_pct: Decimal = Decimal("15.0")
    price_variance_high_pct: Decimal = Decimal("30.0")
    price_variance_critical_pct: Decimal = Decimal("50.0")
    underbilling_severity: str = "low"
    extraction_review_threshold: float = 0.75
    match_auto_approve_threshold: float = 0.85
    idle_circuit_days: int = 30
    idle_circuit_max_utilization_pct: Decimal = Decimal("1.0")
    sla_min_qoe_score: Decimal = Decimal("6.0")
    invoice_approval_threshold_usd: Decimal = Decimal("25000.0")


@dataclass(frozen=True)
class DataQualityException:
    """Structured data-quality review item corresponding to DATA_QUALITY_EXCEPTION."""

    source_table: str
    source_record_id: str
    rule_code: str
    severity: str
    message: str
    field_name: str | None = None
    status: str = "open"
    owner: str | None = None


@dataclass(frozen=True)
class FourWayAnomaly:
    """Structured finding emitted by 4-way and USAC RHC reconciliation rules."""

    anomaly_type: str
    severity: str
    circuit_id: str | None
    description: str
    invoice_amount: Decimal | None
    expected_amount: Decimal | None
    delta_pct: Decimal | None
    billing_direction: str
    evidence: dict[str, Any] = field(default_factory=dict)


_DECIMAL_THRESHOLD_KEYS = frozenset({
    "price_variance_low_pct",
    "price_variance_medium_pct",
    "price_variance_high_pct",
    "price_variance_critical_pct",
    "idle_circuit_max_utilization_pct",
    "sla_min_qoe_score",
    "invoice_approval_threshold_usd",
})
_FLOAT_THRESHOLD_KEYS = frozenset({
    "extraction_review_threshold",
    "match_auto_approve_threshold",
})
_INT_THRESHOLD_KEYS = frozenset({"idle_circuit_days"})


def _row_to_dict(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    if hasattr(row, "as_dict"):
        return dict(row.as_dict())
    if isinstance(row, dict):
        return row
    return {}


def _get_value(row: Any, *keys: str, default: Any = None) -> Any:
    """Case-insensitive lookup across dicts, Snowpark Rows, and attribute objects."""
    data = _row_to_dict(row)
    if data:
        lowered = {str(k).casefold(): v for k, v in data.items()}
        for key in keys:
            if key in data:
                return data[key]
            found = lowered.get(key.casefold())
            if key.casefold() in lowered:
                return found
        return default
    for key in keys:
        if hasattr(row, key):
            return getattr(row, key)
    return default


def _normalize_circuit_id(circuit_id: Any) -> str | None:
    if circuit_id is None:
        return None
    normalized = re.sub(r"[^0-9A-Za-z]", "", str(circuit_id)).upper()
    return normalized or None


def _to_optional_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


def _to_optional_int(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(Decimal(str(value).strip()))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _quantize_4(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def load_rule_thresholds(session: Any | None) -> RuleThresholds:
    """Load configurable rule thresholds from SA_RULE_CONFIG, falling back to defaults."""
    if session is None:
        return RuleThresholds()
    try:
        rows = session.sql(
            "SELECT config_key, config_value FROM SA_RULE_CONFIG"
        ).collect()
    except Exception as exc:
        _LOG.warning("Failed to load SA_RULE_CONFIG; using defaults: %s", exc)
        return RuleThresholds()

    overrides: dict[str, Any] = {}
    for row in rows or []:
        raw_key = _get_value(row, "config_key", "CONFIG_KEY")
        raw_val = _get_value(row, "config_value", "CONFIG_VALUE")
        if raw_key is None or raw_val is None:
            continue
        key = str(raw_key).strip().lower()
        val_text = str(raw_val).strip()
        if key in _DECIMAL_THRESHOLD_KEYS:
            parsed = _to_optional_decimal(val_text)
            if parsed is not None:
                overrides[key] = parsed
            else:
                _LOG.warning("Invalid decimal config for %s=%r", key, val_text)
        elif key in _FLOAT_THRESHOLD_KEYS:
            try:
                overrides[key] = float(val_text)
            except ValueError:
                _LOG.warning("Invalid float config for %s=%r", key, val_text)
        elif key in _INT_THRESHOLD_KEYS:
            parsed_int = _to_optional_int(val_text)
            if parsed_int is not None:
                overrides[key] = parsed_int
            else:
                _LOG.warning("Invalid integer config for %s=%r", key, val_text)
        elif key == "underbilling_severity":
            sev = val_text.lower()
            if sev in _VALID_SEVERITIES:
                overrides[key] = sev
            else:
                _LOG.warning("Invalid severity config for %s=%r", key, val_text)

    return RuleThresholds(**overrides)


def classify_price_variance_severity(
    delta_pct: Decimal,
    thresholds: RuleThresholds | None = None,
) -> tuple[str, str]:
    """Classify price variance severity and billing direction asymmetrically.

    Overbilling (delta_pct > 0) scales across low/medium/high/critical using
    thresholds; underbilling (delta_pct < 0) returns
    (thresholds.underbilling_severity, 'underbilling'); zero returns
    ('low', 'neutral').
    """
    cfg = thresholds or RuleThresholds()
    delta = delta_pct if isinstance(delta_pct, Decimal) else Decimal(str(delta_pct))
    if delta == Decimal("0"):
        return ("low", "neutral")
    if delta < Decimal("0"):
        return (cfg.underbilling_severity, "underbilling")
    if delta >= cfg.price_variance_critical_pct:
        return ("critical", "overbilling")
    if delta >= cfg.price_variance_high_pct:
        return ("high", "overbilling")
    if delta >= cfg.price_variance_medium_pct:
        return ("medium", "overbilling")
    return ("low", "overbilling")


def compute_match_confidence(
    *,
    circuit_id_matched: bool,
    provider_matched: bool,
    bandwidth_matched: bool,
    location_matched: bool,
    amount_within_tolerance: bool,
) -> float:
    """Compute weighted match confidence score in [0.0, 1.0] rounded to 4 decimals."""
    weighted_signals = (
        (circuit_id_matched, Decimal("0.40")),
        (provider_matched, Decimal("0.20")),
        (bandwidth_matched, Decimal("0.15")),
        (location_matched, Decimal("0.15")),
        (amount_within_tolerance, Decimal("0.10")),
    )
    score = sum(
        (weight for matched, weight in weighted_signals if matched),
        Decimal("0.0"),
    )
    return float(_quantize_4(score))


def requires_match_review(confidence: float, threshold: float = 0.85) -> bool:
    """Return True when match confidence is below the auto-approval threshold."""
    return float(confidence) < float(threshold)


def evaluate_extraction_gate(
    source_table: str,
    source_record_id: str,
    confidence: float | None,
    threshold: float = 0.75,
) -> tuple[str, DataQualityException | None]:
    """Gate an extracted record to 'validated' or 'needs_review' by confidence."""
    if confidence is not None and float(confidence) >= float(threshold):
        return ("validated", None)
    if confidence is None:
        rule_code = "MISSING_EXTRACTION_CONFIDENCE"
        message = (
            f"{source_table} record {source_record_id} is missing "
            f"extraction_confidence (threshold {threshold:.2f})"
        )
    else:
        rule_code = "LOW_EXTRACTION_CONFIDENCE"
        message = (
            f"{source_table} record {source_record_id} extraction_confidence "
            f"{float(confidence):.4f} is below threshold {threshold:.2f}"
        )
    return (
        "needs_review",
        DataQualityException(
            source_table=source_table,
            source_record_id=source_record_id,
            rule_code=rule_code,
            severity="medium",
            field_name="extraction_confidence",
            message=message,
        ),
    )


def _recency_key(row: Any, date_keys: tuple[str, ...]) -> str:
    for key in date_keys:
        val = _get_value(row, key)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return ""


def _latest_rows_by_circuit(
    rows: Iterable[Any],
    circuit_keys: tuple[str, ...],
    date_keys: tuple[str, ...],
) -> dict[str, Any]:
    latest: dict[str, tuple[str, Any]] = {}
    for row in rows or []:
        cid = _normalize_circuit_id(_get_value(row, *circuit_keys))
        if cid is None:
            continue
        candidate_date = _recency_key(row, date_keys)
        existing = latest.get(cid)
        if existing is None or (candidate_date and candidate_date >= existing[0]):
            latest[cid] = (candidate_date, row)
    return {cid: pair[1] for cid, pair in latest.items()}


def _is_billable_recurring_charge(row: Any) -> bool:
    amount = _to_optional_decimal(_get_value(row, "invoiced_amount", "amount"))
    if amount is None or amount <= Decimal("0"):
        return False
    match_status = str(_get_value(row, "match_status") or "").strip().casefold()
    if match_status == "excluded":
        return False
    charge_type = str(_get_value(row, "charge_type") or "").strip().casefold()
    return charge_type not in _NON_RECURRING_CHARGE_TYPES


def _normalize_location_tokens(raw: str) -> list[str]:
    cleaned = re.sub(r"[^0-9A-Za-z]+", " ", raw).upper().strip()
    return cleaned.split()


def _locations_disagree(loc_a: str, loc_b: str) -> bool:
    tokens_a = _normalize_location_tokens(loc_a)
    tokens_b = _normalize_location_tokens(loc_b)
    if not tokens_a or not tokens_b:
        return False
    joined_a = " ".join(tokens_a)
    joined_b = " ".join(tokens_b)
    if joined_a == joined_b or joined_a in joined_b or joined_b in joined_a:
        return False
    if tokens_a[0].isdigit() and tokens_b[0].isdigit() and tokens_a[0] != tokens_b[0]:
        return True
    overlap = set(tokens_a) & set(tokens_b)
    smaller = min(len(set(tokens_a)), len(set(tokens_b)))
    return len(overlap) < max(1, smaller // 2)


def _match_inventory_for_order_service(
    svc: Any,
    inv_by_circuit: dict[str, Any],
    inv_by_so_service: dict[tuple[str, str], Any],
    inv_by_service: dict[str, Any],
) -> Any | None:
    cid = _normalize_circuit_id(_get_value(svc, "normalized_circuit_id", "circuit_id"))
    if cid and cid in inv_by_circuit:
        return inv_by_circuit[cid]
    so_id = _get_value(svc, "so_id", "ab_number")
    service_id = _get_value(svc, "service_id", "service_number")
    if so_id and service_id:
        matched = inv_by_so_service.get((str(so_id).strip(), str(service_id).strip()))
        if matched is not None:
            return matched
    if service_id:
        return inv_by_service.get(str(service_id).strip())
    return None


def detect_inventory_drift(
    order_services: Iterable[Any],
    inventory_rows: Iterable[Any],
) -> list[FourWayAnomaly]:
    """Detect contracted service order specs that disagree with deployed inventory."""
    inv_list = list(inventory_rows or [])
    inv_by_circuit = _latest_rows_by_circuit(
        inv_list,
        ("normalized_circuit_id", "circuit_id"),
        ("snapshot_date", "updated_at", "load_timestamp"),
    )
    inv_by_so_service: dict[tuple[str, str], Any] = {}
    inv_by_service: dict[str, Any] = {}
    for row in inv_list:
        so_id = _get_value(row, "so_id", "ab_number")
        service_id = _get_value(row, "service_id", "service_number")
        if so_id and service_id:
            inv_by_so_service[(str(so_id).strip(), str(service_id).strip())] = row
        if service_id:
            inv_by_service[str(service_id).strip()] = row

    anomalies: list[FourWayAnomaly] = []
    for svc in order_services or []:
        inv = _match_inventory_for_order_service(
            svc, inv_by_circuit, inv_by_so_service, inv_by_service
        )
        if inv is None:
            continue

        cid = _normalize_circuit_id(
            _get_value(inv, "normalized_circuit_id", "circuit_id")
            or _get_value(svc, "normalized_circuit_id", "circuit_id")
        )
        drift_fields: list[str] = []
        details: list[str] = []

        svc_bw = _to_optional_decimal(_get_value(svc, "bandwidth_mbps", "contracted_bandwidth_mbps"))
        inv_bw = _to_optional_decimal(
            _get_value(inv, "bandwidth_mbps", "service_speed_mbps", "invoiced_bandwidth_mbps")
        )
        if svc_bw is not None and inv_bw is not None and svc_bw != inv_bw:
            drift_fields.append("bandwidth")
            details.append(f"bandwidth contracted {svc_bw}Mbps vs inventory {inv_bw}Mbps")

        inv_status_raw = _get_value(inv, "status")
        if inv_status_raw is not None and str(inv_status_raw).strip() != "":
            svc_status_raw = _get_value(svc, "status", "so_status", "order_status")
            svc_status = str(svc_status_raw or "active").strip().casefold()
            inv_status = str(inv_status_raw).strip().casefold()
            if svc_status != inv_status:
                drift_fields.append("status")
                details.append(f"status contracted '{svc_status}' vs inventory '{inv_status}'")

        svc_loc = _get_value(
            svc, "normalized_address_key", "raw_address", "location_a", "location", "address"
        )
        inv_loc = _get_value(
            inv,
            "normalized_address_key",
            "a_location_address",
            "raw_address",
            "location_a",
            "location",
            "address",
        )
        if svc_loc and inv_loc and _locations_disagree(str(svc_loc), str(inv_loc)):
            drift_fields.append("location")
            details.append(f"location contracted '{svc_loc}' vs inventory '{inv_loc}'")

        if not drift_fields:
            continue

        anomalies.append(
            FourWayAnomaly(
                anomaly_type="INVENTORY_DRIFT",
                severity="medium",
                circuit_id=cid,
                description=f"Circuit {cid or '(unknown)'}: inventory drift ({'; '.join(details)})",
                invoice_amount=None,
                expected_amount=_to_optional_decimal(_get_value(svc, "mrc")),
                delta_pct=None,
                billing_direction="neutral",
                evidence={
                    "drift_fields": drift_fields,
                    "service_id": _get_value(svc, "service_id"),
                    "so_id": _get_value(svc, "so_id"),
                    "contracted_bandwidth_mbps": str(svc_bw) if svc_bw is not None else None,
                    "inventory_bandwidth_mbps": str(inv_bw) if inv_bw is not None else None,
                    "inventory_status": inv_status_raw,
                },
            )
        )
    return anomalies


def _is_disconnected_record(row: Any | None) -> tuple[bool, str | None]:
    if row is None:
        return (False, None)
    status_raw = _get_value(row, "status")
    status_text = str(status_raw).strip() if status_raw is not None else ""
    status_norm = status_text.casefold()
    deactivated_date = _get_value(row, "deactivated_date")
    if (
        status_norm in _DISCONNECTED_STATUSES
        or "disconnect" in status_norm
        or "deactivat" in status_norm
    ):
        return (True, status_text or "disconnected")
    if deactivated_date is not None and str(deactivated_date).strip() != "" and status_norm != "active":
        return (True, status_text or f"deactivated:{deactivated_date}")
    return (False, status_text or None)


def detect_disconnected_still_billed(
    charges: Iterable[Any],
    inventory_rows: Iterable[Any],
    service_instances: Iterable[Any] | None = None,
) -> list[FourWayAnomaly]:
    """Detect recurring invoice charges on circuits marked disconnected or deactivated."""
    inv_by_circuit = _latest_rows_by_circuit(
        inventory_rows or [],
        ("normalized_circuit_id", "circuit_id"),
        ("snapshot_date", "updated_at", "load_timestamp"),
    )
    inst_list = list(service_instances or [])
    inst_by_circuit = _latest_rows_by_circuit(
        inst_list,
        ("normalized_circuit_id", "circuit_id"),
        ("deactivated_date", "updated_at"),
    )
    inst_by_id: dict[str, Any] = {}
    for inst in inst_list:
        for key in ("instance_id", "service_id"):
            val = _get_value(inst, key)
            if val:
                inst_by_id[str(val).strip()] = inst

    anomalies: list[FourWayAnomaly] = []
    for charge in charges or []:
        if not _is_billable_recurring_charge(charge):
            continue
        cid = _normalize_circuit_id(_get_value(charge, "normalized_circuit_id", "circuit_id"))
        inv = inv_by_circuit.get(cid) if cid else None
        inst = inst_by_circuit.get(cid) if cid else None
        if inst is None:
            ref_id = _get_value(charge, "service_instance_id", "instance_id", "service_id")
            if ref_id:
                inst = inst_by_id.get(str(ref_id).strip())

        inv_disc, inv_status = _is_disconnected_record(inv)
        inst_disc, inst_status = _is_disconnected_record(inst)
        if not (inv_disc or inst_disc):
            continue

        invoiced = _to_optional_decimal(_get_value(charge, "invoiced_amount", "amount")) or Decimal("0")
        effective_status = inst_status if inst_disc else inv_status
        anomalies.append(
            FourWayAnomaly(
                anomaly_type="DISCONNECTED_STILL_BILLED",
                severity="critical",
                circuit_id=cid,
                description=(
                    f"Circuit {cid or '(unknown)'}: recurring charge ${invoiced} billed "
                    f"on disconnected/deactivated circuit (status={effective_status})"
                ),
                invoice_amount=invoiced,
                expected_amount=Decimal("0.00"),
                delta_pct=None,
                billing_direction="overbilling",
                evidence={
                    "charge_id": _get_value(charge, "charge_id"),
                    "inventory_status": inv_status,
                    "instance_status": inst_status,
                    "deactivated_date": str(_get_value(inst, "deactivated_date"))
                    if _get_value(inst, "deactivated_date") is not None
                    else None,
                },
            )
        )
    return anomalies


def detect_idle_circuits(
    charges: Iterable[Any],
    telemetry_rows: Iterable[Any],
    thresholds: RuleThresholds | None = None,
) -> list[FourWayAnomaly]:
    """Detect recurring charges on circuits with zero active days or near-zero utilization."""
    cfg = thresholds or RuleThresholds()
    telemetry_by_circuit = _latest_rows_by_circuit(
        telemetry_rows or [],
        ("normalized_circuit_id", "circuit_id"),
        ("window_end", "last_seen_at", "ingested_at"),
    )
    anomalies: list[FourWayAnomaly] = []
    for charge in charges or []:
        if not _is_billable_recurring_charge(charge):
            continue
        cid = _normalize_circuit_id(_get_value(charge, "normalized_circuit_id", "circuit_id"))
        if cid is None:
            continue
        obs = telemetry_by_circuit.get(cid)
        if obs is None:
            continue

        active_days = _to_optional_int(_get_value(obs, "active_days_30d"))
        avg_util = _to_optional_decimal(_get_value(obs, "avg_utilization_pct"))
        is_idle = (
            (active_days is not None and active_days == 0)
            or (avg_util is not None and avg_util <= cfg.idle_circuit_max_utilization_pct)
        )
        if not is_idle:
            continue

        invoiced = _to_optional_decimal(_get_value(charge, "invoiced_amount", "amount")) or Decimal("0")
        anomalies.append(
            FourWayAnomaly(
                anomaly_type="IDLE_CIRCUIT",
                severity="medium",
                circuit_id=cid,
                description=(
                    f"Circuit {cid}: billed ${invoiced} with idle telemetry "
                    f"(active_days_30d={active_days}, avg_utilization_pct={avg_util}%)"
                ),
                invoice_amount=invoiced,
                expected_amount=_to_optional_decimal(_get_value(charge, "contracted_amount")),
                delta_pct=None,
                billing_direction="neutral",
                evidence={
                    "charge_id": _get_value(charge, "charge_id"),
                    "active_days_30d": active_days,
                    "avg_utilization_pct": str(avg_util) if avg_util is not None else None,
                    "idle_circuit_days": cfg.idle_circuit_days,
                    "max_utilization_threshold_pct": str(cfg.idle_circuit_max_utilization_pct),
                },
            )
        )
    return anomalies


def _parse_sla_pct(value: Any) -> Decimal | None:
    direct = _to_optional_decimal(value)
    if direct is not None:
        return direct
    if value is None:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*%", str(value))
    if match:
        return _to_optional_decimal(match.group(1))
    return None


def detect_sla_mismatch(
    order_services: Iterable[Any],
    telemetry_rows: Iterable[Any],
    thresholds: RuleThresholds | None = None,
) -> list[FourWayAnomaly]:
    """Detect circuits whose observed availability or QoE falls below SLA thresholds."""
    cfg = thresholds or RuleThresholds()
    telemetry_list = list(telemetry_rows or [])
    telemetry_by_circuit = _latest_rows_by_circuit(
        telemetry_list,
        ("normalized_circuit_id", "circuit_id"),
        ("window_end", "last_seen_at", "ingested_at"),
    )
    telemetry_by_site: dict[str, list[Any]] = {}
    for row in telemetry_list:
        site = _get_value(row, "site_code")
        if site:
            telemetry_by_site.setdefault(str(site).strip().upper(), []).append(row)

    anomalies: list[FourWayAnomaly] = []
    for svc in order_services or []:
        cid = _normalize_circuit_id(_get_value(svc, "normalized_circuit_id", "circuit_id"))
        obs = telemetry_by_circuit.get(cid) if cid else None
        if obs is None:
            site = _get_value(svc, "site_code")
            if site:
                site_matches = telemetry_by_site.get(str(site).strip().upper(), [])
                if len(site_matches) == 1:
                    obs = site_matches[0]
        if obs is None:
            continue

        obs_cid = cid or _normalize_circuit_id(
            _get_value(obs, "normalized_circuit_id", "circuit_id")
        )
        contracted_sla = _parse_sla_pct(
            _get_value(
                svc, "contracted_sla_pct", "sla_availability_pct", "sla_pct", "service_level"
            )
        )
        observed_avail = _to_optional_decimal(_get_value(obs, "availability_pct"))
        observed_qoe = _to_optional_decimal(_get_value(obs, "mean_qoe_score"))

        avail_breach = (
            contracted_sla is not None
            and observed_avail is not None
            and observed_avail < contracted_sla
        )
        qoe_breach = observed_qoe is not None and observed_qoe < cfg.sla_min_qoe_score
        if not (avail_breach or qoe_breach):
            continue

        reasons: list[str] = []
        delta_pct: Decimal | None = None
        if avail_breach and contracted_sla is not None and observed_avail is not None:
            reasons.append(f"availability {observed_avail}% < SLA {contracted_sla}%")
            delta_pct = _quantize_4(observed_avail - contracted_sla)
        if qoe_breach and observed_qoe is not None:
            reasons.append(f"mean QoE {observed_qoe} < min {cfg.sla_min_qoe_score}")

        anomalies.append(
            FourWayAnomaly(
                anomaly_type="SLA_MISMATCH",
                severity="high",
                circuit_id=obs_cid,
                description=f"Circuit {obs_cid or '(unknown)'}: SLA breach ({'; '.join(reasons)})",
                invoice_amount=None,
                expected_amount=_to_optional_decimal(_get_value(svc, "mrc")),
                delta_pct=delta_pct,
                billing_direction="neutral",
                evidence={
                    "contracted_sla_pct": str(contracted_sla) if contracted_sla is not None else None,
                    "observed_availability_pct": str(observed_avail)
                    if observed_avail is not None
                    else None,
                    "min_qoe_score": str(cfg.sla_min_qoe_score),
                    "observed_mean_qoe_score": str(observed_qoe)
                    if observed_qoe is not None
                    else None,
                    "reasons": reasons,
                },
            )
        )
    return anomalies


def _is_usac_credit_charge(charge: Any) -> bool:
    amount = _to_optional_decimal(_get_value(charge, "invoiced_amount", "amount"))
    charge_type = str(_get_value(charge, "charge_type") or "").strip().casefold()
    desc = str(_get_value(charge, "description") or "").strip().casefold()
    is_credit_line = (amount is not None and amount < Decimal("0")) or charge_type in {
        "credit",
        "adjustment",
    }
    has_usac_tag = any(kw in desc for kw in _USAC_KEYWORDS) or bool(
        _get_value(charge, "frn_number", "hcp_no")
    )
    return is_credit_line and has_usac_tag


def _is_usac_eligible(row: Any) -> bool:
    if bool(_get_value(row, "usac_eligible")):
        return True
    if _get_value(row, "frn_number", "hcp_no"):
        return True
    program = str(_get_value(row, "funding_program", "service_program") or "").strip().casefold()
    return any(kw in program for kw in _USAC_KEYWORDS)


def _credit_circuit_id(credit: Any) -> str | None:
    return _normalize_circuit_id(
        _get_value(
            credit,
            "normalized_circuit_id",
            "circuit_id",
            "circuit_number",
            "related_circuit",
            "circuit_account_number",
        )
    )


def _credit_amount(credit: Any) -> Decimal:
    val = _to_optional_decimal(
        _get_value(credit, "credit_amount", "amount", "reimbursement_amount", "subsidy_amount")
    )
    return val if val is not None else Decimal("0")


def _credit_period_key(credit: Any) -> str:
    inv = _get_value(
        credit, "invoice_id", "release_invoice", "filing_co_inv_number", "sc_inv_number"
    )
    if inv:
        return f"inv:{str(inv).strip()}"
    dt = _get_value(credit, "billing_period_start", "check_or_invoice_date", "fa_date")
    if dt:
        return f"period:{str(dt).strip()[:7]}"
    return "__unscoped__"


def detect_usac_reimbursement_anomalies(
    charges: Iterable[Any],
    credits: Iterable[Any],
    inventory_rows: Iterable[Any] | None = None,
) -> list[FourWayAnomaly]:
    """Reconcile USAC RHC subsidy credits against billed charges and inventory."""
    billed_by_cid: dict[str, Decimal] = {}
    invoice_credit_by_cid: dict[str, Decimal] = {}
    explicit_invoice_credit_cids: set[str] = set()
    expected_credit_by_cid: dict[str, Decimal] = {}
    eligible_cids: set[str] = set()

    for charge in charges or []:
        cid = _normalize_circuit_id(_get_value(charge, "normalized_circuit_id", "circuit_id"))
        if cid is None:
            continue
        amount = _to_optional_decimal(_get_value(charge, "invoiced_amount", "amount"))
        if _is_usac_credit_charge(charge):
            explicit_invoice_credit_cids.add(cid)
            invoice_credit_by_cid[cid] = invoice_credit_by_cid.get(cid, Decimal("0")) + abs(
                amount or Decimal("0")
            )
            eligible_cids.add(cid)
            continue
        if _is_billable_recurring_charge(charge) and amount is not None:
            billed_by_cid[cid] = billed_by_cid.get(cid, Decimal("0")) + amount
        applied = _to_optional_decimal(_get_value(charge, "applied_usac_credit", "invoice_credit_amount"))
        if applied is not None:
            explicit_invoice_credit_cids.add(cid)
            invoice_credit_by_cid[cid] = invoice_credit_by_cid.get(cid, Decimal("0")) + abs(applied)
        expected_cred = _to_optional_decimal(
            _get_value(charge, "expected_credit", "expected_usac_credit")
        )
        if expected_cred is not None:
            expected_credit_by_cid[cid] = expected_cred
        if _is_usac_eligible(charge):
            eligible_cids.add(cid)

    inv_by_cid: dict[str, Any] = {}
    if inventory_rows is not None:
        inv_by_cid = _latest_rows_by_circuit(
            inventory_rows,
            ("normalized_circuit_id", "circuit_id"),
            ("snapshot_date", "updated_at", "load_timestamp"),
        )
        for cid, inv in inv_by_cid.items():
            if _is_usac_eligible(inv):
                eligible_cids.add(cid)
            expected_cred = _to_optional_decimal(
                _get_value(inv, "expected_credit", "expected_usac_credit")
            )
            if expected_cred is not None and cid not in expected_credit_by_cid:
                expected_credit_by_cid[cid] = expected_cred

    anomalies: list[FourWayAnomaly] = []
    linked_credits_by_cid: dict[str, list[Any]] = {}
    total_credit_by_cid: dict[str, Decimal] = {}

    for credit in credits or []:
        amt = _credit_amount(credit)
        if amt <= Decimal("0"):
            continue
        cid = _credit_circuit_id(credit)
        in_charges = cid is not None and cid in billed_by_cid
        in_inventory = inventory_rows is not None and cid is not None and cid in inv_by_cid
        if cid is None or (not in_charges and not in_inventory):
            anomalies.append(
                FourWayAnomaly(
                    anomaly_type="ORPHAN_CREDIT",
                    severity="medium",
                    circuit_id=cid,
                    description=(
                        f"USAC credit ${amt} on circuit {cid or '(unknown)'} "
                        "has no matching billed charge or inventory circuit"
                    ),
                    invoice_amount=Decimal("0.00"),
                    expected_amount=amt,
                    delta_pct=None,
                    billing_direction="neutral",
                    evidence={
                        "credit_id": _get_value(credit, "credit_id"),
                        "frn_number": _get_value(credit, "frn_number"),
                        "hcp_no": _get_value(credit, "hcp_no"),
                    },
                )
            )
            continue

        linked_credits_by_cid.setdefault(cid, []).append(credit)
        total_credit_by_cid[cid] = total_credit_by_cid.get(cid, Decimal("0")) + amt
        expected_cred = _to_optional_decimal(
            _get_value(credit, "expected_credit", "expected_usac_credit", "committed_amount")
        )
        if expected_cred is not None and cid not in expected_credit_by_cid:
            expected_credit_by_cid[cid] = expected_cred

    double_reimbursed_cids: set[str] = set()
    for cid in sorted(linked_credits_by_cid):
        bucketed: dict[str, list[Any]] = {}
        for credit in linked_credits_by_cid[cid]:
            bucketed.setdefault(_credit_period_key(credit), []).append(credit)
        for period_key, group in sorted(bucketed.items()):
            if len(group) <= 1:
                continue
            double_reimbursed_cids.add(cid)
            dup_total = sum((_credit_amount(item) for item in group), Decimal("0"))
            first_amt = _credit_amount(group[0])
            anomalies.append(
                FourWayAnomaly(
                    anomaly_type="DOUBLE_REIMBURSEMENT",
                    severity="critical",
                    circuit_id=cid,
                    description=(
                        f"Circuit {cid}: {len(group)} duplicate USAC credits totaling "
                        f"${dup_total} for scope {period_key}"
                    ),
                    invoice_amount=billed_by_cid.get(cid),
                    expected_amount=first_amt,
                    delta_pct=None,
                    billing_direction="overbilling",
                    evidence={
                        "credit_count": len(group),
                        "period_key": period_key,
                        "total_credit_amount": str(dup_total),
                        "credit_ids": [_get_value(item, "credit_id") for item in group],
                    },
                )
            )

    for cid in sorted(total_credit_by_cid):
        total_credit = total_credit_by_cid[cid]
        billed = billed_by_cid.get(cid)
        if cid in explicit_invoice_credit_cids:
            inv_credit = invoice_credit_by_cid.get(cid, Decimal("0"))
            if abs(inv_credit - total_credit) > Decimal("0.01"):
                direction = "underbilling" if inv_credit < total_credit else "overbilling"
                delta_pct = (
                    _quantize_4((inv_credit - total_credit) / total_credit * Decimal("100"))
                    if total_credit > Decimal("0")
                    else None
                )
                anomalies.append(
                    FourWayAnomaly(
                        anomaly_type="CREDIT_VS_INVOICE_MISMATCH",
                        severity="high",
                        circuit_id=cid,
                        description=(
                            f"Circuit {cid}: invoice USAC credit ${inv_credit} "
                            f"differs from USAC_CREDIT ledger ${total_credit}"
                        ),
                        invoice_amount=inv_credit,
                        expected_amount=total_credit,
                        delta_pct=delta_pct,
                        billing_direction=direction,
                        evidence={
                            "invoice_credit": str(inv_credit),
                            "usac_credit_total": str(total_credit),
                        },
                    )
                )
                continue
        if billed is not None and cid not in double_reimbursed_cids and total_credit > billed:
            delta_pct = (
                _quantize_4((total_credit - billed) / billed * Decimal("100"))
                if billed > Decimal("0")
                else None
            )
            anomalies.append(
                FourWayAnomaly(
                    anomaly_type="CREDIT_VS_INVOICE_MISMATCH",
                    severity="high",
                    circuit_id=cid,
                    description=(
                        f"Circuit {cid}: USAC credit ${total_credit} exceeds "
                        f"billed invoice amount ${billed}"
                    ),
                    invoice_amount=billed,
                    expected_amount=total_credit,
                    delta_pct=delta_pct,
                    billing_direction="overbilling",
                    evidence={
                        "billed_amount": str(billed),
                        "usac_credit_total": str(total_credit),
                    },
                )
            )

    for cid in sorted(eligible_cids | set(expected_credit_by_cid)):
        actual_credit = total_credit_by_cid.get(cid, Decimal("0"))
        expected_cred = expected_credit_by_cid.get(cid)
        if cid in eligible_cids and cid in billed_by_cid and actual_credit <= Decimal("0"):
            anomalies.append(
                FourWayAnomaly(
                    anomaly_type="REIMBURSEMENT_GAP",
                    severity="high",
                    circuit_id=cid,
                    description=(
                        f"Circuit {cid}: USAC-eligible billed charge ${billed_by_cid[cid]} "
                        "has no matching USAC reimbursement credit"
                    ),
                    invoice_amount=billed_by_cid[cid],
                    expected_amount=expected_cred,
                    delta_pct=None,
                    billing_direction="underbilling",
                    evidence={
                        "billed_amount": str(billed_by_cid[cid]),
                        "usac_credit_total": "0",
                        "expected_credit": str(expected_cred) if expected_cred is not None else None,
                    },
                )
            )
        elif expected_cred is not None and (expected_cred - actual_credit) > Decimal("0.01"):
            delta_pct = (
                _quantize_4((actual_credit - expected_cred) / expected_cred * Decimal("100"))
                if expected_cred > Decimal("0")
                else None
            )
            anomalies.append(
                FourWayAnomaly(
                    anomaly_type="REIMBURSEMENT_GAP",
                    severity="high",
                    circuit_id=cid,
                    description=(
                        f"Circuit {cid}: USAC credit ${actual_credit} is below "
                        f"expected reimbursement ${expected_cred}"
                    ),
                    invoice_amount=actual_credit,
                    expected_amount=expected_cred,
                    delta_pct=delta_pct,
                    billing_direction="underbilling",
                    evidence={
                        "usac_credit_total": str(actual_credit),
                        "expected_credit": str(expected_cred),
                    },
                )
            )

    return anomalies
