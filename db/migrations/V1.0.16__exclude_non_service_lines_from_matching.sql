-- =============================================================================
-- V1.0.16 -- Exclude non-service lines (taxes, fees, surcharges) from matching
--
-- Problem: Lines like "Other Taxes", "Regulatory Cost Recovery Fee",
-- "Universal Surcharge", and "Late Payment Charge" have no circuit_id and
-- were being marked as "unmatched" -- triggering PHANTOM_BILLING anomalies.
-- These are not circuits and should not participate in inventory matching.
--
-- Fix: Add _is_non_service_line() check that skips matching for lines with
-- NULL circuit_id and a service_category matching known non-service keywords
-- (tax, fee, surcharge, credit, adjustment, regulatory, government).
-- These lines get match_status = 'excluded' instead of 'unmatched'.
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
        "  billing_period_start, billing_period_end, total_amount "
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


def _match_by_circuit(session: Session, circuit_id: str) -> _InventoryMatch | None:
    """Look up a circuit in vendor inventory. Returns vendor-stated MRC and metadata."""
    rows = session.sql(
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
        "WHERE si.CIRCUIT_ID = ?",
        params=[circuit_id],
    ).collect()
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
    session: Session, description: str | None, vendor_name: str | None = None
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
    query += "LIMIT 1"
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
        inventory = _match_by_circuit(session, line.circuit_id)
    if inventory is None and vendor_name:
        # Only attempt description fallback when vendor_name is known (vendor-scoped)
        inventory = _match_by_description(session, line.description, vendor_name)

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

    matched_count = 0
    unmatched_count = 0
    partial_count = 0
    excluded_count = 0
    delta_sum = Decimal("0")
    delta_n = 0

    for line in lines:
        outcome = _process_line(session, invoice_id=invoice_id, line=line, vendor_name=vendor_name)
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
