-- =============================================================================
-- V1.0.20 -- Deterministic duplicate circuit anomalies
--
-- Rule 6 flags each additional occurrence of a canonical circuit ID on an
-- invoice, including occurrences with different charge amounts. Anomaly rows
-- are merged by a stable identity so replay preserves operator status and
-- never purges findings when the source condition changes. Historical
-- DUPLICATE_BILLING rows are retained separately because their old occurrence
-- order cannot be reconstructed safely. Exact-new-type natural-key matches
-- guard invoice, type, detection method, and nullable-safe charge identity;
-- deterministic candidate collisions receive a UUID fallback.
-- =============================================================================
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

CREATE OR REPLACE PROCEDURE sp_detect_anomalies(invoice_id VARCHAR)
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    COMMENT = 'Phase 1: deterministic duplicate circuit anomaly detection with idempotent anomaly persistence.'
    EXECUTE AS CALLER
AS
$$from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from snowflake.snowpark import Session

_LOG = logging.getLogger("sa.sp_detect_anomalies")

_DETECTION_RULE = "rule"
_DETECTION_LLM = "llm"

_CORTEX_MODEL = "mistral-large2"

_SEVERITY_LOW = "low"
_SEVERITY_MEDIUM = "medium"
_SEVERITY_HIGH = "high"
_SEVERITY_CRITICAL = "critical"

_STATUS_OPEN = "open"

_INVOICE_STATUS_PASS = "PASS"
_INVOICE_STATUS_WARNING = "WARNING"
_INVOICE_STATUS_FAIL = "FAIL"
_INVOICE_APPROVAL_THRESHOLD = Decimal("25000")

_CREDIT_KEYWORDS = frozenset([
    "usac", "e-rate", "rhc", "discount", "promo", "promotional",
    "adjustment", "rebate", "refund", "credit",
])

_LLM_PROMPT = """You are a telecom contract analyst. A price variance was detected on an invoice.
Decide if there is a legitimate rate amendment or special pricing that explains it.
Return ONLY valid JSON: {"legitimate": bool, "reasoning": string, "severity": "low"|"medium"|"high"|"critical"}.

Vendor inventory excerpt:
{contract_excerpt}

Invoice charge:
{invoice_excerpt}
"""


@dataclass(frozen=True)
class _ChargeRow:
    charge_id: str
    invoice_id: str
    so_id: str | None
    service_id: str | None
    circuit_id: str | None
    description: str | None
    charge_type: str | None
    invoiced_amount: Decimal
    contracted_amount: Decimal | None
    delta_pct: Decimal | None
    match_status: str | None
    invoiced_bandwidth_mbps: float | None
    contracted_bandwidth_mbps: float | None
    billing_period_start: Any
    billing_period_end: Any


@dataclass
class _DetectedAnomaly:
    anomaly_type: str
    severity: str
    description: str
    invoice_amount: Decimal | None
    expected_amount: Decimal | None
    delta_pct: Decimal | None
    detection_method: str
    so_id: str | None = None
    contract_id: str | None = None
    cortex_reasoning: dict[str, Any] | None = None
    source_charge_id: str | None = None


@dataclass
class _RunCounters:
    by_type: dict[str, int] = field(default_factory=dict)
    by_severity: dict[str, int] = field(default_factory=dict)

    def record(self, anomaly: _DetectedAnomaly) -> None:
        self.by_type[anomaly.anomaly_type] = self.by_type.get(anomaly.anomaly_type, 0) + 1
        self.by_severity[anomaly.severity] = self.by_severity.get(anomaly.severity, 0) + 1


def _log(event: str, **fields: Any) -> None:
    _LOG.info(json.dumps({"event": event, **fields}, default=str))


def _row_get(row: Any, key: str) -> Any:
    upper = key.upper()
    if hasattr(row, "as_dict"):
        data = row.as_dict()
        return data.get(upper, data.get(key))
    if isinstance(row, dict):
        return row.get(upper, row.get(key))
    try:
        return row[upper]
    except (KeyError, TypeError, IndexError):
        return row[key]


def _row_get_optional(row: Any, key: str) -> Any:
    try:
        return _row_get(row, key)
    except (KeyError, TypeError, IndexError, AttributeError):
        return None


def _snapshot_is_newer(candidate: Any, current: Any) -> bool:
    if candidate is None:
        return False
    if current is None:
        return True
    return candidate > current


def _latest_inventory_rows_by_circuit(rows: list[Any]) -> list[Any]:
    latest: dict[str, Any] = {}
    for row in rows:
        circuit_id = _row_get_optional(row, "CIRCUIT_ID")
        if not circuit_id:
            continue
        key = str(circuit_id)
        current = latest.get(key)
        row_snapshot = _row_get_optional(row, "SNAPSHOT_DATE")
        current_snapshot = _row_get_optional(current, "SNAPSHOT_DATE") if current else None
        if current is None or _snapshot_is_newer(row_snapshot, current_snapshot):
            latest[key] = row
    return list(latest.values())


def _to_decimal(value: Any) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    return Decimal(str(value))


def _to_optional_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _normalize_circuit_id(circuit_id: str | None) -> str | None:
    if circuit_id is None:
        return None
    normalized = re.sub(r"[^0-9A-Za-z]", "", str(circuit_id)).upper()
    return normalized or None


def _format_invoice_amount(amount: Decimal) -> str:
    text = format(amount, "f")
    if "." not in text:
        return f"${text}.00"
    integer, fraction = text.split(".", 1)
    fraction = fraction.rstrip("0")
    return f"${integer}.{fraction.ljust(2, '0')}"


# ---------------------------------------------------------------------------
# Invoice existence check -- now reads from LLM_INVOICE_EXTRACT
# ---------------------------------------------------------------------------


def _ensure_invoice_exists(session: Session, invoice_id: str) -> dict[str, Any]:
    """Verify invoice exists in LLM_INVOICE_EXTRACT and return header data."""
    rows = session.sql(
        "SELECT invoice_extract_id, invoice_id, vendor_name, total_amount, "
        "  billing_period_start, billing_period_end, invoice_date "
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT WHERE invoice_id = ?",
        params=[invoice_id],
    ).collect()
    if not rows:
        raise ValueError(f"invoice_id={invoice_id} not found in LLM_INVOICE_EXTRACT")
    row = rows[0]
    return {
        "invoice_id": _row_get(row, "INVOICE_ID"),
        "invoice_extract_id": str(_row_get(row, "INVOICE_EXTRACT_ID")),
        "vendor_name": _row_get(row, "VENDOR_NAME"),
        "total_amount": _to_decimal(_row_get(row, "TOTAL_AMOUNT")),
        "period_start": _row_get(row, "BILLING_PERIOD_START"),
        "period_end": _row_get(row, "BILLING_PERIOD_END"),
        "invoice_date": _row_get(row, "INVOICE_DATE"),
    }


def _fetch_charges(session: Session, invoice_id: str) -> list[_ChargeRow]:
    rows = session.sql(
        "SELECT charge_id, invoice_id, so_id, service_id, circuit_id, description, "
        "  charge_type, invoiced_amount, contracted_amount, delta_pct, match_status, "
        "  invoiced_bandwidth_mbps, contracted_bandwidth_mbps, "
        "  billing_period_start, billing_period_end "
        "FROM SA_INVOICE_CHARGE WHERE invoice_id = ?",
        params=[invoice_id],
    ).collect()
    charges: list[_ChargeRow] = []
    for row in rows:
        charges.append(
            _ChargeRow(
                charge_id=str(_row_get(row, "CHARGE_ID")),
                invoice_id=str(_row_get(row, "INVOICE_ID")),
                so_id=_row_get(row, "SO_ID"),
                service_id=_row_get(row, "SERVICE_ID"),
                circuit_id=_row_get(row, "CIRCUIT_ID"),
                description=_row_get(row, "DESCRIPTION"),
                charge_type=_row_get(row, "CHARGE_TYPE"),
                invoiced_amount=_to_decimal(_row_get(row, "INVOICED_AMOUNT")),
                contracted_amount=_to_optional_decimal(_row_get(row, "CONTRACTED_AMOUNT")),
                delta_pct=_to_optional_decimal(_row_get(row, "DELTA_PCT")),
                match_status=_row_get(row, "MATCH_STATUS"),
                invoiced_bandwidth_mbps=_row_get(row, "INVOICED_BANDWIDTH_MBPS"),
                contracted_bandwidth_mbps=_row_get(row, "CONTRACTED_BANDWIDTH_MBPS"),
                billing_period_start=_row_get(row, "BILLING_PERIOD_START"),
                billing_period_end=_row_get(row, "BILLING_PERIOD_END"),
            )
        )
    return charges


# ---------------------------------------------------------------------------
# Rule 1: PRICE_VARIANCE (invoice vs vendor-stated MRC)
# ---------------------------------------------------------------------------


def _severity_for_price_variance(delta_pct: Decimal) -> str:
    magnitude = abs(delta_pct)
    if magnitude > Decimal("50"):
        return _SEVERITY_CRITICAL
    if magnitude > Decimal("20"):
        return _SEVERITY_HIGH
    if magnitude > Decimal("10"):
        return _SEVERITY_MEDIUM
    return _SEVERITY_LOW


def _check_price_variance(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for charge in charges:
        # Compare amounts directly for exact-match detection.
        # Skip if contracted_amount is None/0 -- cannot compute meaningful variance
        # (None means unmatched circuit; 0 means vendor MRC is zero, likely data gap).
        if charge.contracted_amount is None or charge.contracted_amount == 0:
            continue
        if charge.invoiced_amount == charge.contracted_amount:
            continue
        # Compute delta_pct for severity/messaging if not already available
        delta_pct = charge.delta_pct
        if delta_pct is None:
            delta_pct = (
                (charge.invoiced_amount - charge.contracted_amount)
                / charge.contracted_amount * 100
            )
        out.append(
            _DetectedAnomaly(
                anomaly_type="PRICE_VARIANCE",
                severity=_severity_for_price_variance(delta_pct),
                description=(
                    f"Circuit {charge.circuit_id}: invoiced ${charge.invoiced_amount} "
                    f"vs vendor-stated MRC ${charge.contracted_amount} "
                    f"(delta {delta_pct:.1f}%)"
                ),
                invoice_amount=charge.invoiced_amount,
                expected_amount=charge.contracted_amount,
                delta_pct=delta_pct,
                detection_method=_DETECTION_RULE,
                so_id=charge.so_id,
                source_charge_id=charge.charge_id,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Rule 2: PHANTOM_BILLING (billed circuit not in vendor inventory)
# ---------------------------------------------------------------------------


def _check_phantom_billing(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for charge in charges:
        if (charge.match_status or "").lower() != "unmatched":
            continue
        out.append(
            _DetectedAnomaly(
                anomaly_type="PHANTOM_BILLING",
                severity=_SEVERITY_HIGH,
                description=(
                    f"Circuit {charge.circuit_id or '(unknown)'}: billed ${charge.invoiced_amount} "
                    f"but not found in vendor inventory"
                ),
                invoice_amount=charge.invoiced_amount,
                expected_amount=None,
                delta_pct=None,
                detection_method=_DETECTION_RULE,
                so_id=None,
                source_charge_id=charge.charge_id,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Rule 3: DISCONNECTED_BILLING (circuit in inventory but status != Active)
# ---------------------------------------------------------------------------


def _check_disconnected_billing(
    session: Session, charges: list[_ChargeRow], target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Flag charges where the circuit exists in inventory but is not Active."""
    # Collect all relevant circuit IDs to prefetch in one query
    relevant_circuits = [
        str(c.circuit_id) for c in charges
        if c.circuit_id and (c.match_status or "").lower() != "unmatched"
    ]
    if not relevant_circuits:
        return []

    # Prefetch all statuses in a single query
    status_cache: dict[str, str | None] = {}
    placeholders = ", ".join(["?"] * len(relevant_circuits))
    snapshot_filter = (
        " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE)"
        " = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
        if target_snapshot is not None else ""
    )
    qualify_clause = (
        " QUALIFY ROW_NUMBER() OVER "
        "(PARTITION BY CIRCUIT_ID ORDER BY SNAPSHOT_DATE DESC) = 1"
    )
    query_params = relevant_circuits + ([target_snapshot] if target_snapshot is not None else [])
    rows = session.sql(
        f"SELECT CIRCUIT_ID, STATUS FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        f"WHERE CIRCUIT_ID IN ({placeholders}){snapshot_filter}{qualify_clause}",
        params=query_params,
    ).collect()
    for row in rows:
        cid = str(_row_get(row, "CIRCUIT_ID"))
        status_cache[cid] = _row_get(row, "STATUS")

    out: list[_DetectedAnomaly] = []
    for charge in charges:
        if not charge.circuit_id:
            continue
        if (charge.match_status or "").lower() == "unmatched":
            continue  # Already flagged as PHANTOM_BILLING
        circuit = str(charge.circuit_id)
        status = status_cache.get(circuit)
        if status is None or status == "Active":
            continue
        out.append(
            _DetectedAnomaly(
                anomaly_type="DISCONNECTED_BILLING",
                severity=_SEVERITY_HIGH,
                description=(
                    f"Circuit {circuit}: billed ${charge.invoiced_amount} but "
                    f"inventory shows status '{status}' (not Active)"
                ),
                invoice_amount=charge.invoiced_amount,
                expected_amount=None,
                delta_pct=None,
                detection_method=_DETECTION_RULE,
                so_id=charge.so_id,
                source_charge_id=charge.charge_id,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Rule 4: MISSING_BILLING (active in vendor inventory, not on invoice)
# ---------------------------------------------------------------------------


def _check_missing_billing(
    session: Session, invoice_id: str, charges: list[_ChargeRow], vendor_name: str,
    target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Find active circuits in SERVICE_INVENTORY for this vendor not billed on invoice."""
    billed_circuits = {c.circuit_id for c in charges if c.circuit_id}
    query = (
        "SELECT CIRCUIT_ID, MRC, SERVICE_SUMMARY, SERVICE_SPEED_MBPS, SNAPSHOT_DATE "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        "WHERE STATUS = 'Active' AND VENDOR = ?"
    )
    params = [vendor_name]
    if target_snapshot is not None:
        query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
        params.append(target_snapshot)
    rows_raw = session.sql(query, params=params).collect()
    out: list[_DetectedAnomaly] = []
    for row in _latest_inventory_rows_by_circuit(rows_raw):
        circuit = str(_row_get(row, "CIRCUIT_ID"))
        if circuit in billed_circuits:
            continue
        mrc = _to_optional_decimal(_row_get(row, "MRC"))
        summary = _row_get(row, "SERVICE_SUMMARY") or ""
        out.append(
            _DetectedAnomaly(
                anomaly_type="MISSING_BILLING",
                severity=_SEVERITY_MEDIUM,
                description=(
                    f"Active circuit {circuit} ({summary[:80]}) "
                    f"not billed on invoice {invoice_id}. Vendor MRC: ${mrc}"
                ),
                invoice_amount=Decimal("0"),
                expected_amount=mrc,
                delta_pct=None,
                detection_method=_DETECTION_RULE,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Rule 5: BANDWIDTH_MISMATCH
# ---------------------------------------------------------------------------


def _check_bandwidth_mismatch(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for charge in charges:
        if charge.invoiced_bandwidth_mbps is None or charge.contracted_bandwidth_mbps is None:
            continue
        if float(charge.invoiced_bandwidth_mbps) == float(charge.contracted_bandwidth_mbps):
            continue
        out.append(
            _DetectedAnomaly(
                anomaly_type="BANDWIDTH_MISMATCH",
                severity=_SEVERITY_MEDIUM,
                description=(
                    f"Circuit {charge.circuit_id}: invoice shows "
                    f"{charge.invoiced_bandwidth_mbps}Mbps but inventory shows "
                    f"{charge.contracted_bandwidth_mbps}Mbps"
                ),
                invoice_amount=charge.invoiced_amount,
                expected_amount=charge.contracted_amount,
                delta_pct=charge.delta_pct,
                detection_method=_DETECTION_RULE,
                so_id=charge.so_id,
                source_charge_id=charge.charge_id,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Rule 6: duplicate circuit on invoice
# ---------------------------------------------------------------------------


def _check_duplicate_circuit_on_invoice(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    """Flag every additional occurrence of a normalized circuit on an invoice."""
    buckets: dict[str, list[_ChargeRow]] = {}
    for charge in charges:
        circuit_id = _normalize_circuit_id(charge.circuit_id)
        if circuit_id is None:
            continue
        buckets.setdefault(circuit_id, []).append(charge)

    out: list[_DetectedAnomaly] = []
    for circuit_id in sorted(buckets):
        group = sorted(
            buckets[circuit_id],
            key=lambda charge: (str(charge.charge_id), charge.invoiced_amount),
        )
        total_occurrences = len(group)
        if total_occurrences <= 1:
            continue
        amount_details = ", ".join(_format_invoice_amount(charge.invoiced_amount) for charge in group)
        for occurrence, charge in enumerate(group[1:], start=2):
            out.append(
                _DetectedAnomaly(
                    anomaly_type="duplicate_circuit_on_invoice",
                    severity=_SEVERITY_CRITICAL,
                    description=(
                        f"circuit_id={circuit_id}; total_occurrences={total_occurrences}; "
                        f"occurrence={occurrence}; charge_amounts=[{amount_details}]"
                    ),
                    invoice_amount=charge.invoiced_amount,
                    expected_amount=charge.contracted_amount,
                    delta_pct=charge.delta_pct,
                    detection_method=_DETECTION_RULE,
                    so_id=charge.so_id,
                    source_charge_id=charge.charge_id,
                )
            )
    return out


# ---------------------------------------------------------------------------
# Rule 7: INCORRECT_MAPPING (service category mismatch)
# ---------------------------------------------------------------------------


def _extract_category_from_description(description: str | None) -> str | None:
    """Infer service category from invoice description text."""
    if not description:
        return None
    desc_lower = description.lower()
    if any(kw in desc_lower for kw in ("dia", "dedicated internet", "internet access")):
        return "Internet"
    if any(kw in desc_lower for kw in ("evpl", "e-lan", "ethernet", "vpls")):
        return "Ethernet"
    if "dark fiber" in desc_lower:
        return "Dark Fiber"
    if "voice" in desc_lower or "pots" in desc_lower:
        return "Voice"
    return None


def _check_incorrect_mapping(
    session: Session, charges: list[_ChargeRow], target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Flag charges where invoice description implies a different service category than inventory."""
    out: list[_DetectedAnomaly] = []
    category_cache: dict[str, str | None] = {}
    for charge in charges:
        if not charge.circuit_id or (charge.match_status or "").lower() == "unmatched":
            continue
        invoice_category = _extract_category_from_description(charge.description)
        if not invoice_category:
            continue
        circuit = str(charge.circuit_id)
        if circuit not in category_cache:
            ic_query = "SELECT SERVICE_CATEGORY FROM VENDOR_INVENTORY.SERVICE_INVENTORY WHERE CIRCUIT_ID = ?"
            ic_params: list[Any] = [circuit]
            if target_snapshot is not None:
                ic_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
                ic_params.append(target_snapshot)
            ic_query += " ORDER BY SNAPSHOT_DATE DESC LIMIT 1"
            ic_rows = session.sql(ic_query, params=ic_params).collect()
            category_cache[circuit] = str(_row_get(ic_rows[0], "SERVICE_CATEGORY")) if ic_rows else None
        inventory_category = category_cache[circuit]
        if not inventory_category:
            continue
        if invoice_category.lower() == inventory_category.lower():
            continue
        out.append(
            _DetectedAnomaly(
                anomaly_type="INCORRECT_MAPPING",
                severity=_SEVERITY_MEDIUM,
                description=(
                    f"Circuit {circuit}: invoice describes as '{invoice_category}' "
                    f"but inventory categorizes as '{inventory_category}'"
                ),
                invoice_amount=charge.invoiced_amount,
                expected_amount=charge.contracted_amount,
                delta_pct=None,
                detection_method=_DETECTION_RULE,
                so_id=charge.so_id,
                source_charge_id=charge.charge_id,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Rule 8: UNKNOWN_CREDIT (negative amount without known credit keywords)
# ---------------------------------------------------------------------------


def _check_unknown_credit(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    """Flag credit lines (negative amounts) that don't have a known credit source."""
    out: list[_DetectedAnomaly] = []
    for charge in charges:
        if charge.invoiced_amount >= 0:
            continue
        desc_lower = (charge.description or "").lower()
        if any(kw in desc_lower for kw in _CREDIT_KEYWORDS):
            continue  # Known credit type -- skip
        out.append(
            _DetectedAnomaly(
                anomaly_type="UNKNOWN_CREDIT",
                severity=_SEVERITY_LOW,
                description=(
                    f"Credit of ${abs(charge.invoiced_amount)} on circuit "
                    f"{charge.circuit_id or '(unknown)'} -- source unclear: "
                    f"'{(charge.description or '')[:100]}'"
                ),
                invoice_amount=charge.invoiced_amount,
                expected_amount=None,
                delta_pct=None,
                detection_method=_DETECTION_RULE,
                source_charge_id=charge.charge_id,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Rule 9: UNCONTRACTED_SERVICE (in inventory, not in any SOF)
# ---------------------------------------------------------------------------


def _check_uncontracted_service(
    session: Session, vendor_name: str, target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Flag circuits in vendor inventory that have no matching SA_ORDER_SERVICE entry by location+MRC."""
    # Get all contracted services for this vendor from SA tables
    sof_rows = session.sql(
        "SELECT loc.RAW_ADDRESS, os.MRC, os.PRODUCT_TYPE "
        "FROM SA_ORDER_SERVICE os "
        "JOIN SA_SERVICE_ORDER so ON so.SO_ID = os.SO_ID "
        "JOIN SA_LOCATION loc ON loc.LOCATION_ID = os.LOCATION_A_ID "
        "WHERE so.PROVIDER = ? AND so.STATUS = 'active'",
        params=[vendor_name],
    ).collect()
    if not sof_rows:
        return []  # No SA_ORDER_SERVICE data for this vendor -- can't compare

    # Build set of (location_prefix, mrc) tuples from SA for matching
    sof_signatures: set[tuple[str, Decimal]] = set()
    for row in sof_rows:
        loc = (str(_row_get(row, "RAW_ADDRESS") or "")).strip().lower()[:30]
        mrc = _to_decimal(_row_get(row, "MRC") or "0")
        sof_signatures.add((loc, mrc))

    # Get all active inventory circuits
    uc_query = (
        "SELECT CIRCUIT_ID, A_LOCATION_ADDRESS, MRC, SERVICE_SUMMARY, STATUS, SNAPSHOT_DATE "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        "WHERE STATUS = 'Active' AND VENDOR = ?"
    )
    uc_params = [vendor_name]
    if target_snapshot is not None:
        uc_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
        uc_params.append(target_snapshot)
    inv_rows = session.sql(uc_query, params=uc_params).collect()

    out: list[_DetectedAnomaly] = []
    for row in _latest_inventory_rows_by_circuit(inv_rows):
        loc = (str(_row_get(row, "A_LOCATION_ADDRESS") or "")).strip().lower()[:30]
        mrc = _to_decimal(_row_get(row, "MRC") or "0")
        if (loc, mrc) in sof_signatures:
            continue  # Has a matching SOF entry
        circuit_id = str(_row_get(row, "CIRCUIT_ID"))
        summary = _row_get(row, "SERVICE_SUMMARY") or ""
        out.append(
            _DetectedAnomaly(
                anomaly_type="UNCONTRACTED_SERVICE",
                severity=_SEVERITY_MEDIUM,
                description=(
                    f"Circuit {circuit_id} ({summary[:60]}) is in vendor inventory "
                    f"but has no matching Service Order"
                ),
                invoice_amount=None,
                expected_amount=_to_optional_decimal(_row_get(row, "MRC")),
                delta_pct=None,
                detection_method=_DETECTION_RULE,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Rule 10: MISSING_CONTRACTED_CHARGE (in SA_ORDER_SERVICE but not billed)
# ---------------------------------------------------------------------------


def _check_missing_contracted_charge(
    session: Session, charges: list[_ChargeRow], vendor_name: str,
    target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Flag SA_ORDER_SERVICE entries with MRC > 0 that are not billed on this invoice."""
    billed_circuits = {c.circuit_id for c in charges if c.circuit_id}

    # Get contracted services for this vendor from SA tables
    sof_rows = session.sql(
        "SELECT os.SERVICE_SEQUENCE, so.SO_ID, os.PRODUCT_TYPE, os.MRC, "
        "  loc.RAW_ADDRESS, os.BANDWIDTH_MBPS "
        "FROM SA_ORDER_SERVICE os "
        "JOIN SA_SERVICE_ORDER so ON so.SO_ID = os.SO_ID "
        "JOIN SA_LOCATION loc ON loc.LOCATION_ID = os.LOCATION_A_ID "
        "WHERE so.PROVIDER = ? AND so.STATUS = 'active' AND os.MRC > 0",
        params=[vendor_name],
    ).collect()

    # Prefetch all active inventory circuits for this vendor to avoid N+1 queries
    mc_query = (
        "SELECT CIRCUIT_ID, A_LOCATION_ADDRESS, SNAPSHOT_DATE "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        "WHERE STATUS = 'Active' AND VENDOR = ?"
    )
    mc_params = [vendor_name]
    if target_snapshot is not None:
        mc_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
        mc_params.append(target_snapshot)
    all_inv_rows = session.sql(mc_query, params=mc_params).collect()

    # Build lookup by normalized location prefix (multiple circuits per location)
    inv_by_loc: dict[str, list[str]] = {}
    for inv_row in _latest_inventory_rows_by_circuit(all_inv_rows):
        inv_loc = (str(_row_get(inv_row, "A_LOCATION_ADDRESS") or "")).strip().lower()[:20]
        inv_by_loc.setdefault(inv_loc, []).append(str(_row_get(inv_row, "CIRCUIT_ID")))

    # For each contracted service, check if any billed circuit matches by location
    out: list[_DetectedAnomaly] = []
    for row in sof_rows:
        so_id = str(_row_get(row, "SO_ID"))
        seq = _row_get(row, "SERVICE_SEQUENCE")
        product = _row_get(row, "PRODUCT_TYPE") or ""
        mrc = _to_optional_decimal(_row_get(row, "MRC"))
        loc = _row_get(row, "RAW_ADDRESS") or ""
        bw = _row_get(row, "BANDWIDTH_MBPS")
        bw_str = f"{bw}Mbps" if bw else ""

        # Match by location prefix against prefetched inventory (symmetric check)
        loc_prefix = loc.strip().lower()[:20]
        matched_circuits: list[str] = []
        for inv_loc_key, inv_cids in inv_by_loc.items():
            if loc_prefix and (loc_prefix in inv_loc_key or inv_loc_key in loc_prefix):
                matched_circuits.extend(inv_cids)

        if any(cid in billed_circuits for cid in matched_circuits):
            continue  # This contracted service IS billed
        # If no inventory match or not billed, flag it
        out.append(
            _DetectedAnomaly(
                anomaly_type="MISSING_CONTRACTED_CHARGE",
                severity=_SEVERITY_MEDIUM,
                description=(
                    f"SO {so_id} seq {seq}: {product} {bw_str} ${mrc}/mo "
                    f"at {loc[:50]} -- not billed on this invoice"
                ),
                invoice_amount=Decimal("0"),
                expected_amount=mrc,
                delta_pct=None,
                detection_method=_DETECTION_RULE,
                so_id=so_id,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Cortex LLM Review
# ---------------------------------------------------------------------------


def _fetch_inventory_excerpt(session: Session, circuit_id: str | None, target_snapshot: Any = None) -> str:
    if not circuit_id:
        return ""
    fie_query = (
        "SELECT CIRCUIT_ID, MRC, SERVICE_SPEED_MBPS, SERVICE_TYPE, STATUS, AB_NUMBER "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY WHERE CIRCUIT_ID = ?"
    )
    fie_params: list[Any] = [circuit_id]
    if target_snapshot is not None:
        fie_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
        fie_params.append(target_snapshot)
    fie_query += " ORDER BY SNAPSHOT_DATE DESC LIMIT 1"
    rows = session.sql(fie_query, params=fie_params).collect()
    if not rows:
        return ""
    row = rows[0]
    return (
        f"Circuit {_row_get(row, 'CIRCUIT_ID')} MRC=${_row_get(row, 'MRC')} "
        f"speed={_row_get(row, 'SERVICE_SPEED_MBPS')}Mbps "
        f"type={_row_get(row, 'SERVICE_TYPE')} status={_row_get(row, 'STATUS')} "
        f"account={_row_get(row, 'AB_NUMBER')}"
    )


def _call_cortex_for_variance(
    session: Session,
    *,
    contract_excerpt: str,
    invoice_excerpt: str,
) -> dict[str, Any]:
    prompt = _LLM_PROMPT.replace("{contract_excerpt}", contract_excerpt).replace(
        "{invoice_excerpt}", invoice_excerpt
    )
    rows = session.sql(
        "SELECT SNOWFLAKE.CORTEX.COMPLETE(?, ?) AS RESPONSE",
        params=[_CORTEX_MODEL, prompt],
    ).collect()
    if not rows:
        return {"legitimate": False, "reasoning": "no cortex response", "severity": _SEVERITY_MEDIUM}
    raw = str(_row_get(rows[0], "RESPONSE")).strip()
    if raw.startswith("```"):
        raw = raw[3:]
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.rsplit("```", 1)[0]
    try:
        parsed = json.loads(raw.strip())
    except json.JSONDecodeError:
        return {
            "legitimate": False,
            "reasoning": f"unparseable cortex response: {raw[:200]}",
            "severity": _SEVERITY_MEDIUM,
        }
    if not isinstance(parsed, dict):
        return {
            "legitimate": False,
            "reasoning": f"cortex returned non-dict JSON: {str(parsed)[:200]}",
            "severity": _SEVERITY_MEDIUM,
        }
    return parsed


def _llm_review_price_variances(
    session: Session,
    price_variances: list[_DetectedAnomaly],
    charges_by_id: dict[str, _ChargeRow],
    target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for variance in price_variances:
        charge = charges_by_id.get(variance.source_charge_id or "")
        if charge is None:
            continue
        contract_excerpt = _fetch_inventory_excerpt(session, charge.circuit_id, target_snapshot=target_snapshot)
        invoice_excerpt = (
            f"circuit={charge.circuit_id} description={charge.description} "
            f"invoiced=${charge.invoiced_amount} vendor_mrc=${charge.contracted_amount} "
            f"delta_pct={charge.delta_pct}"
        )
        result = _call_cortex_for_variance(
            session,
            contract_excerpt=contract_excerpt,
            invoice_excerpt=invoice_excerpt,
        )
        severity = str(result.get("severity") or _SEVERITY_MEDIUM).lower()
        if severity not in {_SEVERITY_LOW, _SEVERITY_MEDIUM, _SEVERITY_HIGH, _SEVERITY_CRITICAL}:
            severity = _SEVERITY_MEDIUM
        out.append(
            _DetectedAnomaly(
                anomaly_type="PRICE_VARIANCE",
                severity=severity,
                description=(
                    f"LLM review of circuit {charge.circuit_id}: "
                    f"legitimate={result.get('legitimate')}; "
                    f"{str(result.get('reasoning') or '')[:280]}"
                ),
                invoice_amount=charge.invoiced_amount,
                expected_amount=charge.contracted_amount,
                delta_pct=charge.delta_pct,
                detection_method=_DETECTION_LLM,
                so_id=charge.so_id,
                cortex_reasoning=result,
                source_charge_id=charge.charge_id,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Invoice status computation
# ---------------------------------------------------------------------------


def _compute_invoice_status(
    by_severity: dict[str, int],
    invoice_total: Decimal,
    total_anomalies: int,
) -> str:
    if total_anomalies == 0:
        return _INVOICE_STATUS_PASS
    if by_severity.get(_SEVERITY_CRITICAL, 0) > 0:
        return _INVOICE_STATUS_FAIL
    if invoice_total > _INVOICE_APPROVAL_THRESHOLD:
        return _INVOICE_STATUS_FAIL
    return _INVOICE_STATUS_WARNING


def _update_invoice_anomaly_status(
    session: Session, invoice_id: str, status: str
) -> None:
    """Write anomaly_status back to LLM_INVOICE_EXTRACT."""
    session.sql(
        "UPDATE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
        "SET anomaly_status = ?, updated_at = CURRENT_TIMESTAMP() "
        "WHERE invoice_id = ?",
        params=[status, invoice_id],
    ).collect()


# ---------------------------------------------------------------------------
# Anomaly persistence
# ---------------------------------------------------------------------------


def _cortex_reasoning_json(reasoning: dict[str, Any] | None) -> str | None:
    if reasoning is None:
        return None
    return json.dumps(reasoning)


def _stable_anomaly_id(invoice_id: str, anomaly: _DetectedAnomaly) -> str:
    """Keep deterministic identity scoped to duplicate-circuit findings."""
    if anomaly.anomaly_type != "duplicate_circuit_on_invoice":
        return str(uuid.uuid4())
    identity = "\x1f".join(
        (
            invoice_id,
            anomaly.anomaly_type,
            anomaly.detection_method,
            str(anomaly.source_charge_id),
        )
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))


def _insert_anomaly_id(session: Session, invoice_id: str, anomaly: _DetectedAnomaly) -> str:
    candidate_id = _stable_anomaly_id(invoice_id, anomaly)
    if anomaly.anomaly_type != "duplicate_circuit_on_invoice":
        return candidate_id
    natural_key_match = session.sql(
        "SELECT anomaly_id FROM ANOMALIES WHERE invoice_id = ? "
        "AND anomaly_type = ? AND detection_method = ? "
        "AND charge_id IS NOT DISTINCT FROM ? LIMIT 1",
        params=[
            invoice_id,
            anomaly.anomaly_type,
            anomaly.detection_method,
            anomaly.source_charge_id,
        ],
    ).collect()
    if natural_key_match:
        return str(natural_key_match[0]["ANOMALY_ID"])
    existing = session.sql(
        "SELECT anomaly_id FROM ANOMALIES WHERE anomaly_id = ? LIMIT 1",
        params=[candidate_id],
    ).collect()
    return str(uuid.uuid4()) if existing else candidate_id


def _insert_anomaly(session: Session, invoice_id: str, anomaly: _DetectedAnomaly) -> None:
    anomaly_id = _insert_anomaly_id(session, invoice_id, anomaly)
    session.sql(
        "MERGE INTO ANOMALIES AS target "
        "USING (SELECT ? AS anomaly_id, ? AS invoice_id, ? AS so_id, ? AS contract_id, "
        "? AS charge_id, ? AS anomaly_type, ? AS severity, ? AS description, "
        "TRY_TO_DECIMAL(TO_VARCHAR(?), 12, 4) AS invoice_amount, "
        "TRY_TO_DECIMAL(TO_VARCHAR(?), 12, 4) AS expected_amount, "
        "TRY_TO_DECIMAL(TO_VARCHAR(?), 8, 4) AS delta_pct, "
        "? AS detection_method, TRY_PARSE_JSON(?) AS cortex_reasoning, ? AS status) AS source "
        "ON (source.anomaly_type = 'duplicate_circuit_on_invoice' "
        "AND target.invoice_id = source.invoice_id "
        "AND target.anomaly_type = source.anomaly_type "
        "AND target.detection_method = source.detection_method "
        "AND target.charge_id IS NOT DISTINCT FROM source.charge_id) "
        "OR (source.anomaly_type <> 'duplicate_circuit_on_invoice' "
        "AND target.anomaly_id = source.anomaly_id "
        "AND target.invoice_id = source.invoice_id "
        "AND target.anomaly_type = source.anomaly_type "
        "AND target.detection_method = source.detection_method "
        "AND target.charge_id IS NOT DISTINCT FROM source.charge_id) "
        "WHEN MATCHED THEN UPDATE SET "
        "target.so_id = source.so_id, target.contract_id = source.contract_id, "
        "target.charge_id = source.charge_id, target.anomaly_type = source.anomaly_type, "
        "target.severity = source.severity, target.description = source.description, "
        "target.invoice_amount = source.invoice_amount, target.expected_amount = source.expected_amount, "
        "target.delta_pct = source.delta_pct, target.detection_method = source.detection_method, "
        "target.cortex_reasoning = source.cortex_reasoning, target.updated_at = CURRENT_TIMESTAMP() "
        "WHEN NOT MATCHED THEN INSERT ("
        "anomaly_id, invoice_id, so_id, contract_id, charge_id, anomaly_type, severity, description, "
        "invoice_amount, expected_amount, delta_pct, detection_method, cortex_reasoning, status"
        ") VALUES (source.anomaly_id, source.invoice_id, source.so_id, source.contract_id, "
        "source.charge_id, source.anomaly_type, source.severity, source.description, "
        "source.invoice_amount, source.expected_amount, source.delta_pct, source.detection_method, "
        "source.cortex_reasoning, source.status)",
        params=[
            anomaly_id,
            invoice_id,
            anomaly.so_id,
            anomaly.contract_id,
            anomaly.source_charge_id,
            anomaly.anomaly_type,
            anomaly.severity,
            anomaly.description,
            str(anomaly.invoice_amount) if anomaly.invoice_amount is not None else None,
            str(anomaly.expected_amount) if anomaly.expected_amount is not None else None,
            str(anomaly.delta_pct) if anomaly.delta_pct is not None else None,
            anomaly.detection_method,
            _cortex_reasoning_json(anomaly.cortex_reasoning),
            _STATUS_OPEN,
        ],
    ).collect()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def handler(session: Session, invoice_id: str) -> str:
    started = time.perf_counter()
    _log("detect_anomalies.start", invoice_id=invoice_id, phase="begin")

    invoice = _ensure_invoice_exists(session, invoice_id)
    vendor_name = invoice.get("vendor_name")
    # Compute target snapshot from invoice_date for inventory filtering.
    # Falls back to billing_period_start when invoice_date is not available.
    invoice_date = invoice.get("invoice_date")
    snapshot_basis = invoice_date or invoice.get("period_start")
    target_snapshot = None
    if snapshot_basis:
        ts_rows = session.sql(
            "SELECT DATE_TRUNC('MONTH', TRY_TO_DATE(?)) AS TS",
            params=[str(snapshot_basis)],
        ).collect()
        if ts_rows:
            target_snapshot = _row_get(ts_rows[0], "TS")
    _log(
        "detect_anomalies.snapshot",
        invoice_id=invoice_id,
        invoice_date=invoice_date,
        snapshot_basis=snapshot_basis,
        target_snapshot=target_snapshot,
    )
    if not vendor_name:
        raise ValueError(
            f"invoice_id={invoice_id} has no vendor_name in LLM_INVOICE_EXTRACT; "
            "cannot run vendor-scoped anomaly rules"
        )

    charges = _fetch_charges(session, invoice_id)
    charges_by_id = {c.charge_id: c for c in charges}

    rule_anomalies: list[_DetectedAnomaly] = []

    # Rules 1-8: charge-level checks
    rule_anomalies.extend(_check_price_variance(charges))
    rule_anomalies.extend(_check_phantom_billing(charges))
    rule_anomalies.extend(_check_disconnected_billing(session, charges, target_snapshot=target_snapshot))
    rule_anomalies.extend(_check_missing_billing(
        session, invoice_id, charges, vendor_name,
        target_snapshot=target_snapshot,
    ))
    rule_anomalies.extend(_check_bandwidth_mismatch(charges))
    rule_anomalies.extend(_check_duplicate_circuit_on_invoice(charges))
    rule_anomalies.extend(_check_incorrect_mapping(
        session, charges, target_snapshot=target_snapshot,
    ))
    rule_anomalies.extend(_check_unknown_credit(charges))

    # Rules 9-10: contract-level checks (require SOF data)
    rule_anomalies.extend(_check_uncontracted_service(
        session, vendor_name, target_snapshot=target_snapshot,
    ))
    rule_anomalies.extend(_check_missing_contracted_charge(
        session, charges, vendor_name, target_snapshot=target_snapshot,
    ))

    # Rule 11: Cortex LLM review of price variances (capped at top 10 by magnitude)
    price_variances = [a for a in rule_anomalies if a.anomaly_type == "PRICE_VARIANCE"]
    price_variances.sort(key=lambda a: abs(a.delta_pct or Decimal("0")), reverse=True)
    llm_anomalies = _llm_review_price_variances(
        session, price_variances[:10], charges_by_id,
        target_snapshot=target_snapshot,
    )

    counters = _RunCounters()
    written = 0
    session.sql("BEGIN").collect()
    try:
        session.sql(
            "UPDATE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
            "SET updated_at = CURRENT_TIMESTAMP() WHERE invoice_id = ?",
            params=[invoice_id],
        ).collect()
        session.sql(
            "DELETE FROM ANOMALIES "
            "WHERE invoice_id = ? AND detection_method IN (?, ?) "
            "AND UPPER(COALESCE(anomaly_type, '')) NOT IN "
            "('DUPLICATE_CIRCUIT_ON_INVOICE', 'DUPLICATE_BILLING')",
            params=[invoice_id, _DETECTION_RULE, _DETECTION_LLM],
        ).collect()
        for anomaly in rule_anomalies + llm_anomalies:
            _insert_anomaly(session, invoice_id, anomaly)
            counters.record(anomaly)
            written += 1

        invoice_total = invoice.get("total_amount") or Decimal("0")
        invoice_status = _compute_invoice_status(counters.by_severity, invoice_total, written)
        _update_invoice_anomaly_status(session, invoice_id, invoice_status)
        session.sql("COMMIT").collect()
    except Exception:
        session.sql("ROLLBACK").collect()
        raise

    _log(
        "detect_anomalies.done",
        invoice_id=invoice_id,
        anomalies_written=written,
        by_type=counters.by_type,
        by_severity=counters.by_severity,
        invoice_status=invoice_status,
        duration_ms=int((time.perf_counter() - started) * 1000),
        phase="end",
    )

    return json.dumps(
        {
            "invoice_id": invoice_id,
            "anomalies_written": written,
            "by_type": counters.by_type,
            "by_severity": counters.by_severity,
            "invoice_status": invoice_status,
        }
    )
$$;
GRANT USAGE ON PROCEDURE sp_detect_anomalies(VARCHAR) TO ROLE {{ etl_role }};