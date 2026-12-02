-- =============================================================================
-- V1.0.40 -- Prorated invoice comparison and atomic charge identity
--
-- Forward-only redeployment of sp_compare_invoice_to_contract.  It preserves
-- service-period-aware proration, four-decimal currency bindings, and the
-- invoice_id + line_index atomic MERGE used to make charge writes replay-safe.
-- =============================================================================
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

CREATE OR REPLACE PROCEDURE sp_compare_invoice_to_contract(invoice_id VARCHAR)
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    COMMENT = 'Phase 1: service-period-aware invoice comparison with atomic charge upserts.'
    EXECUTE AS CALLER
    AS
$$from __future__ import annotations

import json
import logging
import re
import time
import uuid
from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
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
    """Return True if this line should not be matched against monthly inventory."""
    if (line.charge_type or "").casefold() in {"adjustment", "credit", "reversal", "nrc"}:
        return True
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


def _normalize_circuit_id(circuit_id: str | None) -> str | None:
    if circuit_id is None:
        return None
    normalized = re.sub(r"[^0-9A-Za-z]", "", str(circuit_id)).upper()
    return normalized or None


def _latest_inventory_rows_by_circuit(rows: list[Any]) -> list[Any]:
    latest: dict[str, Any] = {}
    for row in rows:
        circuit_id = _normalize_circuit_id(_row_get(row, "CIRCUIT_ID"))
        if circuit_id is None:
            continue
        current = latest.get(circuit_id)
        row_snapshot = _parse_period_date(_row_get(row, "SNAPSHOT_DATE"))
        current_snapshot = (
            _parse_period_date(_row_get(current, "SNAPSHOT_DATE"))
            if current is not None
            else None
        )
        if current is None or (
            row_snapshot is not None
            and (current_snapshot is None or row_snapshot >= current_snapshot)
        ):
            latest[circuit_id] = row
    return list(latest.values())


def _line_charge_type(description: str | None, service_family: str | None, amount: Decimal) -> str:
    if amount < 0:
        return "adjustment"
    category = (service_family or "").casefold()
    desc = (description or "").casefold()
    if "nrc" in category or re.search(r"\bnrc\b", desc):
        return "NRC"
    if any(keyword in category for keyword in ("adjustment", "credit", "reversal")):
        return "adjustment"
    if any(keyword in desc for keyword in ("adjustment", "credit", "reversal")):
        return "adjustment"
    return "MRC"


def _parse_period_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _next_month_start(day: date) -> date:
    if day.month == 12:
        return date(day.year + 1, 1, 1)
    return date(day.year, day.month + 1, 1)


def _expected_contracted_amount(line: "_LineItem", monthly_mrc: Decimal) -> Decimal:
    start = _parse_period_date(line.billing_period_start)
    end = _parse_period_date(line.billing_period_end)
    if not start or not end or end < start:
        return monthly_mrc

    current_month = date(start.year, start.month, 1)
    total = Decimal("0")
    while current_month <= end:
        days_in_month = monthrange(current_month.year, current_month.month)[1]
        month_end = date(current_month.year, current_month.month, days_in_month)
        segment_start = max(start, current_month)
        segment_end = min(end, month_end)
        if segment_start <= segment_end:
            covered_days = (segment_end - segment_start).days + 1
            total += monthly_mrc * Decimal(covered_days) / Decimal(days_in_month)
        current_month = _next_month_start(current_month)

    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _line_target_snapshot(line: "_LineItem", fallback: Any = None) -> Any:
    start = _parse_period_date(line.billing_period_start)
    end = _parse_period_date(line.billing_period_end)
    if start and end:
        if start > end:
            return None
        return start.replace(day=1).isoformat()
    return fallback


def _service_month_key(line: "_LineItem") -> tuple[str, int, int] | None:
    if (line.charge_type or "").casefold() != "mrc" or not line.circuit_id:
        return None
    start = _parse_period_date(line.billing_period_start)
    end = _parse_period_date(line.billing_period_end)
    if not start or not end or start > end:
        return None
    return line.circuit_id, start.year, start.month


def _net_reversal_credits(lines: list[_LineItem]) -> list[_LineItem]:
    credits: dict[tuple[str, int, int], Decimal] = {}
    for line in lines:
        if line.invoiced_amount >= 0 or not line.circuit_id:
            continue
        charge_type = (line.charge_type or "").casefold()
        if charge_type == "nrc":
            continue
        start = _parse_period_date(line.billing_period_start)
        end = _parse_period_date(line.billing_period_end)
        if not start or not end or start > end:
            continue
        key = (line.circuit_id, start.year, start.month)
        credits[key] = credits.get(key, Decimal("0")) + abs(line.invoiced_amount)

    if not credits:
        return lines

    netted: list[_LineItem] = []
    for line in lines:
        key = _service_month_key(line)
        remaining_credit = credits.get(key, Decimal("0")) if key else Decimal("0")
        if key and line.invoiced_amount > 0 and remaining_credit > 0:
            applied = min(line.invoiced_amount, remaining_credit)
            credits[key] = remaining_credit - applied
            line = replace(line, invoiced_amount=line.invoiced_amount - applied)
        netted.append(line)
    return netted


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
        "WHERE invoice_id = ? "
        "ORDER BY COALESCE(updated_at, ingested_at) DESC, invoice_extract_id DESC LIMIT 1",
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
        "ORDER BY line_seq NULLS LAST, source_table_index NULLS LAST, "
        "  source_row_index NULLS LAST, service_id NULLS LAST, "
        "  billing_period_start NULLS LAST, billing_period_end NULLS LAST, "
        "  description NULLS LAST, amount NULLS LAST, line_id",
        params=[invoice_extract_id],
    ).collect()
    if not rows:
        raise ValueError(
            f"invoice_extract_id={invoice_extract_id} has no LLM_INVOICE_LINE rows"
        )
    items = []
    for position, r in enumerate(rows, start=1):
        desc = _row_get(r, "DESCRIPTION")
        service_family = _row_get(r, "SERVICE_CATEGORY")
        invoiced_amount = _to_decimal(_row_get(r, "AMOUNT"))
        # Prefer per-line billing period; fall back to header-level dates
        line_period_start = _row_get(r, "BILLING_PERIOD_START")
        line_period_end = _row_get(r, "BILLING_PERIOD_END")
        effective_start = line_period_start if line_period_start else period_start
        effective_end = line_period_end if line_period_end else period_end
        items.append(
            _LineItem(
                line_index=_row_get(r, "LINE_SEQ") or position,
                circuit_id=_normalize_circuit_id(_row_get(r, "SERVICE_ID")),
                description=desc,
                invoiced_amount=invoiced_amount,
                charge_type=_line_charge_type(desc, service_family, invoiced_amount),
                billing_period_start=str(effective_start) if effective_start else None,
                billing_period_end=str(effective_end) if effective_end else None,
                invoiced_bandwidth_mbps=_parse_bandwidth_from_description(desc),
                service_family=service_family,
            )
        )
    return items


# ---------------------------------------------------------------------------
# Matching: VENDOR_INVENTORY.SERVICE_INVENTORY
# ---------------------------------------------------------------------------


def _match_by_circuit(session: Session, circuit_id: str, target_snapshot: Any = None) -> _InventoryMatch | None:
    """Look up a circuit in vendor inventory. Returns vendor-stated MRC and metadata."""
    canonical_circuit_id = _normalize_circuit_id(circuit_id)
    if canonical_circuit_id is None:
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
        "WHERE REGEXP_REPLACE(UPPER(si.CIRCUIT_ID), '[^0-9A-Z]', '') = ?"
    )
    params: list[Any] = [canonical_circuit_id]
    if target_snapshot is not None:
        query += " AND DATE_TRUNC('MONTH', si.SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
        params.append(target_snapshot)
    query += " ORDER BY si.SNAPSHOT_DATE DESC LIMIT 1"
    rows = session.sql(query, params=params).collect()
    if not rows:
        return None
    row = rows[0]
    return _InventoryMatch(
        circuit_id=_normalize_circuit_id(_row_get(row, "CIRCUIT_ID")) or canonical_circuit_id,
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
        "WHERE (CONTAINS(LOWER(?), LOWER(si.SERVICE_TYPE)) "
        "       OR CONTAINS(LOWER(si.SERVICE_TYPE), LOWER(?))) "
    )
    params = [description, description]
    if vendor_name:
        query += "  AND si.VENDOR = ? "
        params.append(vendor_name)
    if target_snapshot is not None:
        query += "  AND DATE_TRUNC('MONTH', si.SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?)) "
        params.append(target_snapshot)
    query += (
        " QUALIFY ROW_NUMBER() OVER "
        "(PARTITION BY REGEXP_REPLACE(UPPER(si.CIRCUIT_ID), '[^0-9A-Z]', '') "
        "ORDER BY si.SNAPSHOT_DATE DESC) = 1 "
        "ORDER BY si.SNAPSHOT_DATE DESC"
    )
    rows = session.sql(query, params=params).collect()
    if not rows:
        return None
    active_rows = [
        row for row in _latest_inventory_rows_by_circuit(rows)
        if str(_row_get(row, "STATUS") or "").strip().casefold() == "active"
    ]
    if not active_rows:
        return None
    row = active_rows[0]
    return _InventoryMatch(
        circuit_id=_normalize_circuit_id(_row_get(row, "CIRCUIT_ID")) or "",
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


def _stable_charge_id(invoice_id: str, line_index: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"sa-invoice-charge:{invoice_id}:{line_index}"))


def _merge_charge(
    session: Session,
    *,
    charge_id: str,
    invoice_id: str,
    line: _LineItem,
    inventory: _InventoryMatch | None,
    contracted_amount: Decimal | None,
    delta_pct: Decimal | None,
    match_status: str = _MATCH_UNMATCHED,
) -> None:
    session.sql(
        "MERGE INTO SA_INVOICE_CHARGE AS target "
        "USING (SELECT ? AS charge_id, ? AS invoice_id, ? AS line_index, "
        "? AS circuit_id, ? AS service_family, ? AS description, "
        "TRY_TO_DATE(?) AS billing_period_start, TRY_TO_DATE(?) AS billing_period_end, "
        "? AS charge_type, TRY_TO_DECIMAL(?, 12, 4) AS invoiced_amount, "
        "TRY_TO_DECIMAL(?) AS invoiced_bandwidth_mbps, ? AS so_id, ? AS service_id, "
        "TRY_TO_DECIMAL(?, 12, 4) AS contracted_amount, "
        "TRY_TO_DECIMAL(?) AS contracted_bandwidth_mbps, ? AS product_type, "
        "TRY_TO_DECIMAL(?, 8, 4) AS delta_pct, ? AS match_status) AS source "
        "ON target.invoice_id = source.invoice_id "
        "AND target.line_index IS NOT DISTINCT FROM source.line_index "
        "WHEN MATCHED THEN UPDATE SET "
        "target.circuit_id = source.circuit_id, "
        "target.service_family = source.service_family, "
        "target.description = source.description, "
        "target.billing_period_start = source.billing_period_start, "
        "target.billing_period_end = source.billing_period_end, "
        "target.charge_type = source.charge_type, "
        "target.invoiced_amount = source.invoiced_amount, "
        "target.invoiced_bandwidth_mbps = source.invoiced_bandwidth_mbps, "
        "target.so_id = source.so_id, target.service_id = source.service_id, "
        "target.contracted_amount = source.contracted_amount, "
        "target.contracted_bandwidth_mbps = source.contracted_bandwidth_mbps, "
        "target.product_type = COALESCE(source.product_type, target.product_type), "
        "target.delta_pct = source.delta_pct, target.match_status = source.match_status, "
        "target.updated_at = CURRENT_TIMESTAMP() "
        "WHEN NOT MATCHED THEN INSERT ("
        "charge_id, invoice_id, line_index, circuit_id, service_family, description, "
        "billing_period_start, billing_period_end, charge_type, invoiced_amount, "
        "invoiced_bandwidth_mbps, so_id, service_id, contracted_amount, "
        "contracted_bandwidth_mbps, product_type, delta_pct, match_status"
        ") VALUES (source.charge_id, source.invoice_id, source.line_index, "
        "source.circuit_id, source.service_family, source.description, "
        "source.billing_period_start, source.billing_period_end, source.charge_type, "
        "source.invoiced_amount, source.invoiced_bandwidth_mbps, source.so_id, "
        "source.service_id, source.contracted_amount, source.contracted_bandwidth_mbps, "
        "source.product_type, source.delta_pct, source.match_status)",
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
            inventory.ab_number if inventory else None,
            inventory.service_number if inventory else None,
            str(contracted_amount) if contracted_amount is not None else "",
            str(inventory.bandwidth_mbps) if inventory and inventory.bandwidth_mbps is not None else "",
            inventory.product_type if inventory else None,
            str(delta_pct) if delta_pct is not None else "",
            match_status,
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
    charge_id = _stable_charge_id(invoice_id, line.line_index)

    # Skip non-service lines (taxes, fees, surcharges, credits).
    if _is_non_service_line(line):
        _merge_charge(
            session,
            charge_id=charge_id,
            invoice_id=invoice_id,
            line=line,
            inventory=None,
            contracted_amount=None,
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

    if _line_target_snapshot(line, target_snapshot) is None:
        _merge_charge(
            session,
            charge_id=charge_id,
            invoice_id=invoice_id,
            line=line,
            inventory=None,
            contracted_amount=None,
            delta_pct=None,
            match_status=_MATCH_PARTIAL,
        )
        return _ChargeOutcome(
            charge_id=charge_id,
            match_status=_MATCH_PARTIAL,
            so_id=None,
            service_id=None,
            contracted_amount=None,
            delta_pct=None,
            inventory_status=None,
            inventory_category=None,
        )

    if line.invoiced_amount <= 0 and (line.charge_type or "").casefold() == "mrc":
        _merge_charge(
            session,
            charge_id=charge_id,
            invoice_id=invoice_id,
            line=line,
            inventory=None,
            contracted_amount=None,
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

    # Match against vendor inventory
    inventory: _InventoryMatch | None = None
    if line.circuit_id:
        inventory = _match_by_circuit(session, line.circuit_id, target_snapshot=target_snapshot)
    if inventory is None and vendor_name:
        # Only attempt description fallback when vendor_name is known (vendor-scoped)
        inventory = _match_by_description(session, line.description, vendor_name, target_snapshot=target_snapshot)

    if inventory is None:
        _merge_charge(
            session,
            charge_id=charge_id,
            invoice_id=invoice_id,
            inventory=None,
            line=line,
            contracted_amount=None,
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

    expected_amount = _expected_contracted_amount(line, inventory.vendor_mrc)
    delta_pct = _compute_delta_pct(line.invoiced_amount, expected_amount)

    # Determine match status
    status = _MATCH_MATCHED
    if (
        line.invoiced_bandwidth_mbps is not None
        and inventory.bandwidth_mbps is not None
        and float(line.invoiced_bandwidth_mbps) != float(inventory.bandwidth_mbps)
    ):
        status = _MATCH_PARTIAL

    _merge_charge(
        session,
        charge_id=charge_id,
        invoice_id=invoice_id,
        inventory=inventory,
        line=line,
        contracted_amount=expected_amount,
        delta_pct=delta_pct,
        match_status=status,
    )

    return _ChargeOutcome(
        charge_id=charge_id,
        match_status=status,
        so_id=inventory.ab_number,
        service_id=inventory.service_number,
        contracted_amount=expected_amount,
        delta_pct=delta_pct,
        inventory_status=inventory.status,
        inventory_category=inventory.service_category,
    )


def _reconcile_obsolete_charges(
    session: Session,
    invoice_id: str,
    lines: list[_LineItem],
) -> None:
    line_indices = sorted({line.line_index for line in lines})
    if not line_indices:
        return
    placeholders = ", ".join(["?"] * len(line_indices))
    session.sql(
        "UPDATE ANOMALIES AS a SET "
        "STATUS = CASE WHEN LOWER(COALESCE(a.STATUS, '')) IN ('open', 'pending') "
        "THEN 'resolved' ELSE a.STATUS END, "
        "CHARGE_ID = NULL, UPDATED_AT = CURRENT_TIMESTAMP() "
        "WHERE a.INVOICE_ID = ? "
        "AND a.CHARGE_ID IN ("
        "SELECT c.CHARGE_ID FROM SA_INVOICE_CHARGE AS c "
        "WHERE c.INVOICE_ID = ? "
        f"AND COALESCE(c.LINE_INDEX, -1) NOT IN ({placeholders}))",
        params=[invoice_id, invoice_id, *line_indices],
    ).collect()
    session.sql(
        "DELETE FROM SA_INVOICE_CHARGE "
        "WHERE invoice_id = ? "
        f"AND COALESCE(line_index, -1) NOT IN ({placeholders})",
        params=[invoice_id, *line_indices],
    ).collect()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def handler(session: Session, invoice_id: str) -> str:
    started = time.perf_counter()
    _log("compare_invoice.start", invoice_id=invoice_id, phase="begin")

    invoice = _fetch_invoice(session, invoice_id)
    lines = _net_reversal_credits(
        _fetch_line_items(
            session,
            invoice["invoice_extract_id"],
            invoice.get("period_start"),
            invoice.get("period_end"),
        )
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
    _log(
        "compare_invoice.snapshot",
        invoice_id=invoice_id,
        invoice_date=invoice_date,
        snapshot_basis=snapshot_basis,
        target_snapshot=target_snapshot,
    )

    matched_count = 0
    unmatched_count = 0
    partial_count = 0
    excluded_count = 0
    delta_sum = Decimal("0")
    delta_n = 0

    for line in lines:
        outcome = _process_line(
            session, invoice_id=invoice_id, line=line,
            vendor_name=vendor_name,
            target_snapshot=_line_target_snapshot(line, target_snapshot),
        )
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

    _reconcile_obsolete_charges(session, invoice_id, lines)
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
GRANT USAGE ON PROCEDURE sp_compare_invoice_to_contract(VARCHAR) TO ROLE {{ etl_role }};