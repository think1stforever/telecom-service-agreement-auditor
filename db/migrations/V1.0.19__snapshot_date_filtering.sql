-- =============================================================================
-- V1.0.19 -- Add snapshot_date filtering to inventory queries
--
-- Problem: SERVICE_INVENTORY can hold multiple snapshots per circuit (e.g.,
-- Jan + Feb). Without filtering by snapshot_date, queries return all snapshots
-- and match nondeterministically. This causes false positives in anomaly
-- detection (e.g., matching against a future snapshot where a circuit shows
-- Active before the invoice billing period).
--
-- Fix: Compute target_snapshot = DATE_TRUNC('MONTH', snapshot_basis) where
-- snapshot_basis = invoice_date or billing_period_start. Filters all
-- SERVICE_INVENTORY queries to only the matching snapshot. Falls back to
-- unfiltered behavior only when both invoice_date and billing_period_start
-- are NULL or unparsable.
-- =============================================================================

USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

CREATE OR REPLACE PROCEDURE sp_compare_invoice_to_contract(invoice_id VARCHAR)
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    COMMENT = 'Phase 1: Matches LLM invoice line items against SERVICE_INVENTORY; excludes taxes/fees/surcharges from matching.'
    EXECUTE AS CALLER
    AS $$
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from snowflake.snowpark import Session

_LOG = logging.getLogger("sa.sp_compare_invoice_to_contract")

_MATCH_MATCHED = "matched"
_MATCH_UNMATCHED = "unmatched"
_MATCH_PARTIAL = "partial"
_MATCH_EXCLUDED = "excluded"

# Line items with these service_category values (case-insensitive) are not
# circuits and should not be matched against vendor inventory.
_NON_SERVICE_CATEGORIES = frozenset({
    "tax", "fee", "surcharge", "credit", "adjustment",
    "regulatory", "government", "late fee", "late payment",
})

# Keywords in description that indicate a non-service line (case-insensitive)
_NON_SERVICE_DESCRIPTION_KEYWORDS = frozenset({
    "tax", "taxes", "surcharge", "surcharges", "regulatory",
    "late payment", "late fee", "cost recovery fee",
    "universal service", "federal universal",
    "credit", "adjustment",
})


def _is_non_service_line(line: "_LineItem") -> bool:
    """Return True if this line item is a tax/fee/surcharge/credit -- not a circuit."""
    if line.circuit_id is not None and line.circuit_id != "":
        return False

    # Check service_family (case-insensitive)
    if line.service_family:
        category_lower = line.service_family.lower()
        if category_lower in _NON_SERVICE_CATEGORIES:
            return True
        for keyword in _NON_SERVICE_CATEGORIES:
            if keyword in category_lower or category_lower in keyword:
                return True

    # Check description as fallback (case-insensitive)
    if line.description:
        desc_lower = line.description.lower()
        for keyword in _NON_SERVICE_DESCRIPTION_KEYWORDS:
            if keyword in desc_lower:
                return True

    return False


@dataclass(frozen=True)
class _LineItem:
    line_index: int
    circuit_id: str | None
    description: str | None
    invoiced_amount: Decimal
    charge_type: str | None
    billing_period_start: str | None
    billing_period_end: str | None
    invoiced_bandwidth_mbps: float | None
    service_family: str | None


@dataclass(frozen=True)
class _InventoryMatch:
    """Result from matching against VENDOR_INVENTORY.SERVICE_INVENTORY."""

    circuit_id: str
    vendor_mrc: Decimal
    bandwidth_mbps: float | None
    product_type: str | None
    service_category: str | None
    status: str | None
    ab_number: str | None
    service_number: str | None


@dataclass(frozen=True)
class _ChargeOutcome:
    charge_id: str
    match_status: str
    so_id: str | None
    service_id: str | None
    contracted_amount: Decimal | None
    delta_pct: Decimal | None
    inventory_status: str | None
    inventory_category: str | None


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


def _to_decimal(value: Any) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    return Decimal(str(value))


def _parse_bandwidth_from_description(description: str | None) -> float | None:
    """Extract bandwidth in Mbps from description text like '1Gbps DIA' or '100Mbps'."""
    if not description:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*(Gbps|Gig|G|Mbps|M)\b", description, re.IGNORECASE)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).upper()
    if unit in ("GBPS", "GIG", "G"):
        return value * 1000
    return value


# ---------------------------------------------------------------------------
# Data source: INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT + LLM_INVOICE_LINE
# ---------------------------------------------------------------------------


def _fetch_invoice(session: Session, invoice_id: str) -> dict[str, Any]:
    """Fetch invoice header from LLM_INVOICE_EXTRACT."""
    rows = session.sql(
        "SELECT invoice_extract_id, invoice_id, vendor_name, "
        "  billing_period_start, billing_period_end, total_amount, invoice_date "
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
        "WHERE invoice_id = ?",
        params=[invoice_id],
    ).collect()
    if not rows:
        raise ValueError(f"invoice_id={invoice_id} not found in LLM_INVOICE_EXTRACT")
    row = rows[0]
    extract_id = _row_get(row, "INVOICE_EXTRACT_ID")
    if not extract_id:
        raise ValueError(f"invoice_id={invoice_id} has NULL invoice_extract_id in LLM_INVOICE_EXTRACT")
    return {
        "invoice_id": _row_get(row, "INVOICE_ID"),
        "invoice_extract_id": str(extract_id),
        "vendor_name": _row_get(row, "VENDOR_NAME"),
        "period_start": _row_get(row, "BILLING_PERIOD_START"),
        "period_end": _row_get(row, "BILLING_PERIOD_END"),
        "total_amount": _row_get(row, "TOTAL_AMOUNT"),
        "invoice_date": _row_get(row, "INVOICE_DATE"),
    }


def _fetch_line_items(
    session: Session, invoice_extract_id: str, period_start: Any, period_end: Any
) -> list[_LineItem]:
    """Fetch line items from LLM_INVOICE_LINE for the given invoice.

    Per-line billing_period_start/end are preferred when available;
    the invoice-header dates are used as fallback (COALESCE).
    """
    rows = session.sql(
        "SELECT line_seq, service_id, description, amount, "
        "  service_category, billing_period_start, billing_period_end "
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE "
        "WHERE invoice_extract_id = ? "
        "ORDER BY line_seq",
        params=[invoice_extract_id],
    ).collect()
    if not rows:
        raise ValueError(
            f"invoice_extract_id={invoice_extract_id} has no LLM_INVOICE_LINE rows"
        )
    items = []
    for r in rows:
        desc = _row_get(r, "DESCRIPTION")
        # Prefer per-line billing period; fall back to header-level dates
        line_period_start = _row_get(r, "BILLING_PERIOD_START")
        line_period_end = _row_get(r, "BILLING_PERIOD_END")
        effective_start = line_period_start if line_period_start else period_start
        effective_end = line_period_end if line_period_end else period_end
        items.append(
            _LineItem(
                line_index=_row_get(r, "LINE_SEQ") or 0,
                circuit_id=_row_get(r, "SERVICE_ID"),
                description=desc,
                invoiced_amount=_to_decimal(_row_get(r, "AMOUNT")),
                charge_type="MRC",
                billing_period_start=str(effective_start) if effective_start else None,
                billing_period_end=str(effective_end) if effective_end else None,
                invoiced_bandwidth_mbps=_parse_bandwidth_from_description(desc),
                service_family=_row_get(r, "SERVICE_CATEGORY"),
            )
        )
    return items


# ---------------------------------------------------------------------------
# Matching: VENDOR_INVENTORY.SERVICE_INVENTORY
# ---------------------------------------------------------------------------


def _match_by_circuit(session: Session, circuit_id: str, target_snapshot: Any = None) -> _InventoryMatch | None:
    """Look up a circuit in vendor inventory. Returns vendor-stated MRC and metadata."""
    query = (
        "SELECT "
        "  si.CIRCUIT_ID, "
        "  si.MRC, "
        "  si.SERVICE_SPEED_MBPS, "
        "  si.SERVICE_TYPE, "
        "  si.SERVICE_CATEGORY, "
        "  si.STATUS, "
        "  si.AB_NUMBER, "
        "  si.SERVICE_NUMBER "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si "
        "WHERE si.CIRCUIT_ID = ?"
    )
    params: list[Any] = [circuit_id]
    if target_snapshot is not None:
        query += " AND DATE_TRUNC('MONTH', si.SNAPSHOT_DATE) = DATE_TRUNC('MONTH', ?::DATE)"
        params.append(target_snapshot)
    query += " ORDER BY si.SNAPSHOT_DATE DESC LIMIT 1"
    rows = session.sql(query, params=params).collect()
    if not rows:
        return None
    row = rows[0]
    return _InventoryMatch(
        circuit_id=str(_row_get(row, "CIRCUIT_ID")),
        vendor_mrc=_to_decimal(_row_get(row, "MRC")),
        bandwidth_mbps=_row_get(row, "SERVICE_SPEED_MBPS"),
        product_type=_row_get(row, "SERVICE_TYPE"),
        service_category=_row_get(row, "SERVICE_CATEGORY"),
        status=_row_get(row, "STATUS"),
        ab_number=_row_get(row, "AB_NUMBER"),
        service_number=_row_get(row, "SERVICE_NUMBER"),
    )


def _match_by_description(
    session: Session, description: str | None, vendor_name: str | None = None,
    target_snapshot: Any = None,
) -> _InventoryMatch | None:
    """Fallback: fuzzy match against SERVICE_INVENTORY by service type (vendor-scoped)."""
    if not description:
        return None
    query = (
        "SELECT "
        "  si.CIRCUIT_ID, "
        "  si.MRC, "
        "  si.SERVICE_SPEED_MBPS, "
        "  si.SERVICE_TYPE, "
        "  si.SERVICE_CATEGORY, "
        "  si.STATUS, "
        "  si.AB_NUMBER, "
        "  si.SERVICE_NUMBER "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si "
        "WHERE si.STATUS = 'Active' "
        "  AND (CONTAINS(LOWER(?), LOWER(si.SERVICE_TYPE)) "
        "       OR CONTAINS(LOWER(si.SERVICE_TYPE), LOWER(?))) "
    )
    params = [description, description]
    if vendor_name:
        query += "  AND si.VENDOR = ? "
        params.append(vendor_name)
    if target_snapshot is not None:
        query += "  AND DATE_TRUNC('MONTH', si.SNAPSHOT_DATE) = DATE_TRUNC('MONTH', ?::DATE) "
        params.append(target_snapshot)
    query += "ORDER BY si.SNAPSHOT_DATE DESC LIMIT 1"
    rows = session.sql(query, params=params).collect()
    if not rows:
        return None
    row = rows[0]
    return _InventoryMatch(
        circuit_id=str(_row_get(row, "CIRCUIT_ID")),
        vendor_mrc=_to_decimal(_row_get(row, "MRC")),
        bandwidth_mbps=_row_get(row, "SERVICE_SPEED_MBPS"),
        product_type=_row_get(row, "SERVICE_TYPE"),
        service_category=_row_get(row, "SERVICE_CATEGORY"),
        status=_row_get(row, "STATUS"),
        ab_number=_row_get(row, "AB_NUMBER"),
        service_number=_row_get(row, "SERVICE_NUMBER"),
    )


# ---------------------------------------------------------------------------
# SA_INVOICE_CHARGE persistence
# ---------------------------------------------------------------------------


def _existing_charge_id(session: Session, invoice_id: str, line: _LineItem) -> str | None:
    rows = session.sql(
        "SELECT charge_id FROM SA_INVOICE_CHARGE "
        "WHERE invoice_id = ? "
        "  AND COALESCE(line_index, -1) = COALESCE(?, -1)",
        params=[
            invoice_id,
            line.line_index,
        ],
    ).collect()
    if rows:
        return str(_row_get(rows[0], "CHARGE_ID"))
    return None


def _insert_charge(
    session: Session,
    *,
    charge_id: str,
    invoice_id: str,
    line: _LineItem,
    match_status: str = _MATCH_UNMATCHED,
) -> None:
    session.sql(
        "INSERT INTO SA_INVOICE_CHARGE ("
        "  charge_id, invoice_id, line_index, circuit_id, service_family, description,"
        "  billing_period_start, billing_period_end, charge_type,"
        "  invoiced_amount, invoiced_bandwidth_mbps, match_status"
        ") SELECT ?, ?, ?, ?, ?, ?, TRY_TO_DATE(?), TRY_TO_DATE(?), ?, TRY_TO_DECIMAL(?), TRY_TO_DECIMAL(?), ?",
        params=[
            charge_id,
            invoice_id,
            line.line_index,
            line.circuit_id,
            line.service_family,
            line.description,
            line.billing_period_start,
            line.billing_period_end,
            line.charge_type,
            str(line.invoiced_amount),
            str(line.invoiced_bandwidth_mbps) if line.invoiced_bandwidth_mbps is not None else "",
            match_status,
        ],
    ).collect()


def _update_charge_match(
    session: Session,
    *,
    charge_id: str,
    inventory: _InventoryMatch | None,
    line: _LineItem,
    delta_pct: Decimal | None,
    match_status: str,
) -> None:
    session.sql(
        "UPDATE SA_INVOICE_CHARGE SET "
        "  so_id = ?, service_id = ?, "
        "  contracted_amount = TRY_TO_DECIMAL(?), contracted_bandwidth_mbps = TRY_TO_DECIMAL(?), "
        "  product_type = COALESCE(?, product_type), "
        "  delta_pct = TRY_TO_DECIMAL(?), match_status = ?, "
        "  updated_at = CURRENT_TIMESTAMP() "
        "WHERE charge_id = ?",
        params=[
            inventory.ab_number if inventory else None,
            inventory.service_number if inventory else None,
            str(inventory.vendor_mrc) if inventory and inventory.vendor_mrc is not None else "",
            str(inventory.bandwidth_mbps) if inventory and inventory.bandwidth_mbps is not None else "",
            inventory.product_type if inventory else None,
            str(delta_pct) if delta_pct is not None else "",
            match_status,
            charge_id,
        ],
    ).collect()


def _compute_delta_pct(invoiced: Decimal, contracted: Decimal) -> Decimal | None:
    if contracted == 0:
        return None
    return (invoiced - contracted) / contracted * Decimal("100")


# ---------------------------------------------------------------------------
# Line processing orchestration
# ---------------------------------------------------------------------------


def _process_line(
    session: Session,
    *,
    invoice_id: str,
    line: _LineItem,
    vendor_name: str | None = None,
    target_snapshot: Any = None,
) -> _ChargeOutcome:
    # Skip non-service lines (taxes, fees, surcharges, credits)
    if _is_non_service_line(line):
        charge_id = _existing_charge_id(session, invoice_id, line)
        if charge_id is None:
            charge_id = str(uuid.uuid4())
            _insert_charge(
                session,
                charge_id=charge_id,
                invoice_id=invoice_id,
                line=line,
                match_status=_MATCH_EXCLUDED,
            )
        else:
            _update_charge_match(
                session,
                charge_id=charge_id,
                inventory=None,
                line=line,
                delta_pct=None,
                match_status=_MATCH_EXCLUDED,
            )
        return _ChargeOutcome(
            charge_id=charge_id,
            match_status=_MATCH_EXCLUDED,
            so_id=None,
            service_id=None,
            contracted_amount=None,
            delta_pct=None,
            inventory_status=None,
            inventory_category=None,
        )

    charge_id = _existing_charge_id(session, invoice_id, line)
    if charge_id is None:
        charge_id = str(uuid.uuid4())
        _insert_charge(session, charge_id=charge_id, invoice_id=invoice_id, line=line)

    # Match against vendor inventory
    inventory: _InventoryMatch | None = None
    if line.circuit_id:
        inventory = _match_by_circuit(session, line.circuit_id, target_snapshot=target_snapshot)
    if inventory is None and vendor_name:
        # Only attempt description fallback when vendor_name is known (vendor-scoped)
        inventory = _match_by_description(session, line.description, vendor_name, target_snapshot=target_snapshot)

    if inventory is None:
        _update_charge_match(
            session,
            charge_id=charge_id,
            inventory=None,
            line=line,
            delta_pct=None,
            match_status=_MATCH_UNMATCHED,
        )
        return _ChargeOutcome(
            charge_id=charge_id,
            match_status=_MATCH_UNMATCHED,
            so_id=None,
            service_id=None,
            contracted_amount=None,
            delta_pct=None,
            inventory_status=None,
            inventory_category=None,
        )

    # Compute price delta (invoice vs vendor-stated MRC)
    delta_pct = _compute_delta_pct(line.invoiced_amount, inventory.vendor_mrc)

    # Determine match status
    status = _MATCH_MATCHED
    if (
        line.invoiced_bandwidth_mbps is not None
        and inventory.bandwidth_mbps is not None
        and float(line.invoiced_bandwidth_mbps) != float(inventory.bandwidth_mbps)
    ):
        status = _MATCH_PARTIAL

    _update_charge_match(
        session,
        charge_id=charge_id,
        inventory=inventory,
        line=line,
        delta_pct=delta_pct,
        match_status=status,
    )

    return _ChargeOutcome(
        charge_id=charge_id,
        match_status=status,
        so_id=inventory.ab_number,
        service_id=inventory.service_number,
        contracted_amount=inventory.vendor_mrc,
        delta_pct=delta_pct,
        inventory_status=inventory.status,
        inventory_category=inventory.service_category,
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def handler(session: Session, invoice_id: str) -> str:
    started = time.perf_counter()
    _log("compare_invoice.start", invoice_id=invoice_id, phase="begin")

    invoice = _fetch_invoice(session, invoice_id)
    lines = _fetch_line_items(
        session,
        invoice["invoice_extract_id"],
        invoice.get("period_start"),
        invoice.get("period_end"),
    )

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
    _log("compare_invoice.snapshot", invoice_id=invoice_id, invoice_date=invoice_date, snapshot_basis=snapshot_basis, target_snapshot=target_snapshot)

    matched_count = 0
    unmatched_count = 0
    partial_count = 0
    excluded_count = 0
    delta_sum = Decimal("0")
    delta_n = 0

    for line in lines:
        outcome = _process_line(session, invoice_id=invoice_id, line=line, vendor_name=vendor_name, target_snapshot=target_snapshot)
        if outcome.match_status == _MATCH_MATCHED:
            matched_count += 1
        elif outcome.match_status == _MATCH_PARTIAL:
            partial_count += 1
        elif outcome.match_status == _MATCH_EXCLUDED:
            excluded_count += 1
        else:
            unmatched_count += 1
        if outcome.delta_pct is not None:
            delta_sum += outcome.delta_pct
            delta_n += 1

    total_delta_pct = float(delta_sum / delta_n) if delta_n else 0.0

    _log(
        "compare_invoice.done",
        invoice_id=invoice_id,
        charges_processed=len(lines),
        matched=matched_count,
        partial=partial_count,
        unmatched=unmatched_count,
        excluded=excluded_count,
        duration_ms=int((time.perf_counter() - started) * 1000),
        phase="end",
    )

    return json.dumps(
        {
            "invoice_id": invoice_id,
            "charges_processed": len(lines),
            "matched": matched_count,
            "partial": partial_count,
            "unmatched": unmatched_count,
            "excluded": excluded_count,
            "total_delta_pct": total_delta_pct,
        }
    )
$$;

CREATE OR REPLACE PROCEDURE sp_detect_anomalies(invoice_id VARCHAR)
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    COMMENT = 'Phase 1: 10 rule-based anomaly checks + Cortex LLM review. Price variance threshold = 0% (exact match required).'
    EXECUTE AS CALLER
AS
$$from __future__ import annotations

import json
import logging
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


def _purge_existing_anomalies(session: Session, invoice_id: str) -> None:
    session.sql(
        "DELETE FROM ANOMALIES WHERE invoice_id = ? AND detection_method IN (?, ?)",
        params=[invoice_id, _DETECTION_RULE, _DETECTION_LLM],
    ).collect()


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
    snapshot_filter = " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', ?::DATE)" if target_snapshot is not None else ""
    qualify_clause = " QUALIFY ROW_NUMBER() OVER (PARTITION BY CIRCUIT_ID ORDER BY SNAPSHOT_DATE DESC) = 1"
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
        query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', ?::DATE)"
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
# Rule 6: DUPLICATE_BILLING
# ---------------------------------------------------------------------------


def _check_duplicate_billing(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    """Flag duplicate charges for the same circuit_id with similar amounts."""
    buckets: dict[str, list[_ChargeRow]] = {}
    for charge in charges:
        if not charge.circuit_id:
            continue
        buckets.setdefault(str(charge.circuit_id), []).append(charge)

    out: list[_DetectedAnomaly] = []
    for circuit_id, group in buckets.items():
        if len(group) <= 1:
            continue
        # Check if amounts are suspiciously similar (within 1%)
        amounts = [c.invoiced_amount for c in group]
        avg_amount = sum(amounts) / len(amounts) if amounts else Decimal("0")
        if avg_amount == 0:
            continue
        similar = all(abs(a - avg_amount) / abs(avg_amount) < Decimal("0.01") for a in amounts)
        if not similar:
            continue  # Different amounts = likely MRC + NRC + tax (expected)
        for charge in group:
            out.append(
                _DetectedAnomaly(
                    anomaly_type="DUPLICATE_BILLING",
                    severity=_SEVERITY_CRITICAL,
                    description=(
                        f"Circuit {circuit_id} appears {len(group)} times "
                        f"with similar amount ${charge.invoiced_amount}"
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
                ic_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', ?::DATE)"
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
        uc_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', ?::DATE)"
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
        mc_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', ?::DATE)"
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
        fie_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', ?::DATE)"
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


def _insert_anomaly(session: Session, invoice_id: str, anomaly: _DetectedAnomaly) -> None:
    anomaly_id = str(uuid.uuid4())
    session.sql(
        "INSERT INTO ANOMALIES ("
        "  anomaly_id, invoice_id, so_id, contract_id, charge_id, anomaly_type, severity, description,"
        "  invoice_amount, expected_amount, delta_pct, detection_method, cortex_reasoning, status"
        ") SELECT ?, ?, ?, ?, ?, ?, ?, ?, "
        "  TRY_TO_DECIMAL(TO_VARCHAR(?), 12, 4), TRY_TO_DECIMAL(TO_VARCHAR(?), 12, 4), "
        "  TRY_TO_DECIMAL(TO_VARCHAR(?), 8, 4), "
        "  ?, TRY_PARSE_JSON(?), ?",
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
    _log("detect_anomalies.snapshot", invoice_id=invoice_id, invoice_date=invoice_date, snapshot_basis=snapshot_basis, target_snapshot=target_snapshot)
    if not vendor_name:
        raise ValueError(
            f"invoice_id={invoice_id} has no vendor_name in LLM_INVOICE_EXTRACT; "
            "cannot run vendor-scoped anomaly rules"
        )
    _purge_existing_anomalies(session, invoice_id)

    charges = _fetch_charges(session, invoice_id)
    charges_by_id = {c.charge_id: c for c in charges}

    rule_anomalies: list[_DetectedAnomaly] = []

    # Rules 1-8: charge-level checks
    rule_anomalies.extend(_check_price_variance(charges))
    rule_anomalies.extend(_check_phantom_billing(charges))
    rule_anomalies.extend(_check_disconnected_billing(session, charges, target_snapshot=target_snapshot))
    rule_anomalies.extend(_check_missing_billing(session, invoice_id, charges, vendor_name, target_snapshot=target_snapshot))
    rule_anomalies.extend(_check_bandwidth_mismatch(charges))
    rule_anomalies.extend(_check_duplicate_billing(charges))
    rule_anomalies.extend(_check_incorrect_mapping(session, charges, target_snapshot=target_snapshot))
    rule_anomalies.extend(_check_unknown_credit(charges))

    # Rules 9-10: contract-level checks (require SOF data)
    rule_anomalies.extend(_check_uncontracted_service(session, vendor_name, target_snapshot=target_snapshot))
    rule_anomalies.extend(_check_missing_contracted_charge(session, charges, vendor_name, target_snapshot=target_snapshot))

    # Rule 11: Cortex LLM review of price variances (capped at top 10 by magnitude)
    price_variances = [a for a in rule_anomalies if a.anomaly_type == "PRICE_VARIANCE"]
    price_variances.sort(key=lambda a: abs(a.delta_pct or Decimal("0")), reverse=True)
    llm_anomalies = _llm_review_price_variances(session, price_variances[:10], charges_by_id, target_snapshot=target_snapshot)

    counters = _RunCounters()
    written = 0
    for anomaly in rule_anomalies + llm_anomalies:
        _insert_anomaly(session, invoice_id, anomaly)
        counters.record(anomaly)
        written += 1

    invoice_total = invoice.get("total_amount") or Decimal("0")
    invoice_status = _compute_invoice_status(counters.by_severity, invoice_total, written)
    _update_invoice_anomaly_status(session, invoice_id, invoice_status)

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
