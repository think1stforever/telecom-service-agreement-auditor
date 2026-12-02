-- =============================================================================
-- V1.0.7 -- Phase 1 Anomaly Detection: Read from LLM_INVOICE_EXTRACT +
--           LLM_INVOICE_LINE, match against SERVICE_INVENTORY + SOF_CIRCUIT
--
-- Summary of changes:
--   1. ADD COLUMN anomaly_status to LLM_INVOICE_EXTRACT (for write-back).
--      (updated_at already exists in the base table DDL -- do NOT re-add it;
--       re-adding it caused an "ambiguous column name 'UPDATED_AT'" failure.)
--   2. (removed) SERVICE_ORDER_FORMS grants -- that schema does not exist in the
--      stage/prod database, and V1.0.8 repoints the anomaly rules off
--      SERVICE_ORDER_FORMS onto SA_* tables, so no grants are needed here.
--   3. CREATE OR REPLACE PROCEDURE sp_compare_invoice_to_contract
--      - Reads from LLM_INVOICE_EXTRACT + LLM_INVOICE_LINE (not INVOICES_REF)
--      - Matches against SERVICE_INVENTORY (not SA_SERVICE_INSTANCE)
--   4. CREATE OR REPLACE PROCEDURE sp_detect_anomalies
--      - 10 rule-based checks + Cortex LLM review
--      - New rules: DISCONNECTED_BILLING, INCORRECT_MAPPING, UNKNOWN_CREDIT,
--                   UNCONTRACTED_SERVICE, MISSING_CONTRACTED_CHARGE
--      - Reads from LLM_INVOICE_EXTRACT (not INVOICES_REF) for invoice header
--      - Reads from SERVICE_INVENTORY (not SA_SERVICE_INSTANCE) for inventory
--      - Reads from SOF_CIRCUIT + SOF_ORDER for contract comparisons
--
-- Idempotent: CREATE OR REPLACE + IF NOT EXISTS.
-- =============================================================================

USE DATABASE {{ database }};

-- ---------------------------------------------------------------------------
-- Step 1: Add anomaly_status column to LLM_INVOICE_EXTRACT
--
-- anomaly_status is NOT part of the base table DDL (db/schema/020), so it must
-- be added here for environments that only applied migrations up to V1.0.6.
-- Without it, sp_detect_anomalies' "UPDATE ... SET anomaly_status" would fail.
--
-- updated_at is intentionally NOT added: it already exists in the base table
-- DDL. Re-adding it caused an "ambiguous column name 'UPDATED_AT'" failure
-- during apply.
-- ---------------------------------------------------------------------------

ALTER TABLE IF EXISTS INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT
    ADD COLUMN IF NOT EXISTS anomaly_status VARCHAR;


-- ---------------------------------------------------------------------------
-- Step 2: (intentionally removed)
--
-- Earlier revisions granted the ETL role read access to SERVICE_ORDER_FORMS
-- (USAGE on the schema + SELECT on SOF_ORDER / SOF_CIRCUIT). That schema does
-- not exist in the stage/prod database, so those GRANT statements failed at
-- apply time with:
--   "Schema '<db>.SERVICE_ORDER_FORMS' does not exist or not authorized."
--
-- V1.0.8 repoints sp_detect_anomalies' rules 9 & 10 onto SA_SERVICE_ORDER /
-- SA_ORDER_SERVICE / SA_LOCATION (same schema, already granted), so the
-- SERVICE_ORDER_FORMS grants are no longer needed. Removed to unblock apply.
--
-- NOTE: The procedure bodies below (sp_detect_anomalies rules 9 & 10) still
-- reference SERVICE_ORDER_FORMS.SOF_CIRCUIT / SOF_ORDER at runtime. Those
-- rules will error if invoked BEFORE V1.0.8 applies (which does CREATE OR
-- REPLACE on sp_detect_anomalies, removing those references). Since
-- schemachange applies migrations sequentially, so in a successful
-- deployment V1.0.8 runs immediately after V1.0.7. Do NOT invoke
-- sp_detect_anomalies until V1.0.8 has been applied.
--
-- Checksum safety: schemachange tracks versioned (V-prefix) scripts by
-- version number. Once applied, V1.0.7 is recorded in SCHEMACHANGE_HISTORY
-- and will NOT be re-executed regardless of content changes. A checksum
-- mismatch against the previously-applied version produces only a warning in
-- the schemachange log -- it does not fail or re-run the script. Dev (where
-- the original V1.0.7 was already applied) is unaffected.
-- ---------------------------------------------------------------------------



-- ---------------------------------------------------------------------------
-- Step 3: Deploy sp_compare_invoice_to_contract
-- ---------------------------------------------------------------------------

USE SCHEMA {{ schema }};

CREATE OR REPLACE PROCEDURE sp_compare_invoice_to_contract(invoice_id VARCHAR)
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    COMMENT = 'Phase 1: Matches invoice line items (LLM_INVOICE_LINE) against vendor inventory (SERVICE_INVENTORY) and computes price deltas. Writes to SA_INVOICE_CHARGE.'
    EXECUTE AS CALLER
    AS $$
{% raw %}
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


def _fetch_invoice(session: Session, invoice_id: str) -> dict[str, Any]:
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
    return {
        "invoice_id": _row_get(row, "INVOICE_ID"),
        "invoice_extract_id": str(_row_get(row, "INVOICE_EXTRACT_ID")),
        "vendor_name": _row_get(row, "VENDOR_NAME"),
        "period_start": _row_get(row, "BILLING_PERIOD_START"),
        "period_end": _row_get(row, "BILLING_PERIOD_END"),
        "total_amount": _row_get(row, "TOTAL_AMOUNT"),
    }


def _fetch_line_items(session: Session, invoice_extract_id: str, period_start: Any, period_end: Any) -> list[_LineItem]:
    rows = session.sql(
        "SELECT line_seq, service_id, description, amount, service_category "
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE "
        "WHERE invoice_extract_id = ? ORDER BY line_seq",
        params=[invoice_extract_id],
    ).collect()
    items = []
    for r in rows:
        desc = _row_get(r, "DESCRIPTION")
        items.append(_LineItem(
            line_index=_row_get(r, "LINE_SEQ") or 0,
            circuit_id=_row_get(r, "SERVICE_ID"),
            description=desc,
            invoiced_amount=_to_decimal(_row_get(r, "AMOUNT")),
            charge_type="MRC",
            billing_period_start=str(period_start) if period_start else None,
            billing_period_end=str(period_end) if period_end else None,
            invoiced_bandwidth_mbps=_parse_bandwidth_from_description(desc),
            service_family=_row_get(r, "SERVICE_CATEGORY"),
        ))
    return items


def _match_by_circuit(session: Session, circuit_id: str) -> _InventoryMatch | None:
    rows = session.sql(
        "SELECT si.CIRCUIT_ID, si.MRC, si.SERVICE_SPEED_MBPS, si.SERVICE_TYPE, "
        "  si.SERVICE_CATEGORY, si.STATUS, si.AB_NUMBER, si.SERVICE_NUMBER "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si WHERE si.CIRCUIT_ID = ?",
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


def _match_by_description(session: Session, description: str | None, vendor_name: str | None = None) -> _InventoryMatch | None:
    if not description:
        return None
    query = (
        "SELECT si.CIRCUIT_ID, si.MRC, si.SERVICE_SPEED_MBPS, si.SERVICE_TYPE, "
        "  si.SERVICE_CATEGORY, si.STATUS, si.AB_NUMBER, si.SERVICE_NUMBER "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si "
        "WHERE si.STATUS = 'Active' AND (CONTAINS(LOWER(?), LOWER(si.SERVICE_TYPE)) "
        "  OR CONTAINS(LOWER(si.SERVICE_TYPE), LOWER(?))) "
    )
    params = [description, description]
    if vendor_name:
        query += "AND si.VENDOR = ? "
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


def _existing_charge_id(session: Session, invoice_id: str, line: _LineItem) -> str | None:
    rows = session.sql(
        "SELECT charge_id FROM SA_INVOICE_CHARGE "
        "WHERE invoice_id = ? AND COALESCE(circuit_id, '') = COALESCE(?, '') "
        "  AND COALESCE(description, '') = COALESCE(?, '') "
        "  AND COALESCE(charge_type, '') = COALESCE(?, '') "
        "  AND COALESCE(billing_period_start, TO_DATE('1900-01-01')) = COALESCE(TRY_TO_DATE(?), TO_DATE('1900-01-01'))",
        params=[invoice_id, line.circuit_id, line.description, line.charge_type, line.billing_period_start],
    ).collect()
    if rows:
        return str(_row_get(rows[0], "CHARGE_ID"))
    return None


def _insert_charge(session: Session, *, charge_id: str, invoice_id: str, line: _LineItem) -> None:
    session.sql(
        "INSERT INTO SA_INVOICE_CHARGE (charge_id, invoice_id, circuit_id, service_family, description,"
        "  billing_period_start, billing_period_end, charge_type, invoiced_amount, invoiced_bandwidth_mbps, match_status"
        ") SELECT ?, ?, ?, ?, ?, TRY_TO_DATE(?), TRY_TO_DATE(?), ?, TRY_TO_DECIMAL(?, 12, 4), ?, ?",
        params=[charge_id, invoice_id, line.circuit_id, line.service_family, line.description,
                line.billing_period_start, line.billing_period_end, line.charge_type,
                str(line.invoiced_amount), line.invoiced_bandwidth_mbps, _MATCH_UNMATCHED],
    ).collect()


def _update_charge_match(session: Session, *, charge_id: str, inventory: _InventoryMatch | None, line: _LineItem, delta_pct: Decimal | None, match_status: str) -> None:
    session.sql(
        "UPDATE SA_INVOICE_CHARGE SET so_id = ?, service_id = ?, contracted_amount = ?, "
        "  contracted_bandwidth_mbps = ?, product_type = COALESCE(?, product_type), "
        "  delta_pct = ?, match_status = ?, updated_at = CURRENT_TIMESTAMP() WHERE charge_id = ?",
        params=[
            inventory.ab_number if inventory else None,
            inventory.service_number if inventory else None,
            inventory.vendor_mrc if inventory else None,
            inventory.bandwidth_mbps if inventory else None,
            inventory.product_type if inventory else None,
            delta_pct if delta_pct is not None else None,
            match_status, charge_id],
    ).collect()


def _compute_delta_pct(invoiced: Decimal, contracted: Decimal) -> Decimal | None:
    if contracted == 0:
        return None
    return (invoiced - contracted) / contracted * Decimal("100")


def _process_line(session: Session, *, invoice_id: str, line: _LineItem, vendor_name: str | None = None) -> _ChargeOutcome:
    charge_id = _existing_charge_id(session, invoice_id, line)
    if charge_id is None:
        charge_id = str(uuid.uuid4())
        _insert_charge(session, charge_id=charge_id, invoice_id=invoice_id, line=line)
    inventory: _InventoryMatch | None = None
    if line.circuit_id:
        inventory = _match_by_circuit(session, line.circuit_id)
    if inventory is None and vendor_name:
        inventory = _match_by_description(session, line.description, vendor_name)
    if inventory is None:
        _update_charge_match(session, charge_id=charge_id, inventory=None, line=line, delta_pct=None, match_status=_MATCH_UNMATCHED)
        return _ChargeOutcome(charge_id=charge_id, match_status=_MATCH_UNMATCHED, so_id=None, service_id=None, contracted_amount=None, delta_pct=None, inventory_status=None, inventory_category=None)
    delta_pct = _compute_delta_pct(line.invoiced_amount, inventory.vendor_mrc)
    status = _MATCH_MATCHED
    if (line.invoiced_bandwidth_mbps is not None and inventory.bandwidth_mbps is not None and float(line.invoiced_bandwidth_mbps) != float(inventory.bandwidth_mbps)):
        status = _MATCH_PARTIAL
    _update_charge_match(session, charge_id=charge_id, inventory=inventory, line=line, delta_pct=delta_pct, match_status=status)
    return _ChargeOutcome(charge_id=charge_id, match_status=status, so_id=inventory.ab_number, service_id=inventory.service_number, contracted_amount=inventory.vendor_mrc, delta_pct=delta_pct, inventory_status=inventory.status, inventory_category=inventory.service_category)


def handler(session: Session, invoice_id: str) -> str:
    started = time.perf_counter()
    _log("compare_invoice.start", invoice_id=invoice_id, phase="begin")
    invoice = _fetch_invoice(session, invoice_id)
    vendor_name = invoice.get("vendor_name")
    lines = _fetch_line_items(session, invoice["invoice_extract_id"], invoice.get("period_start"), invoice.get("period_end"))
    matched_count = 0
    unmatched_count = 0
    partial_count = 0
    delta_sum = Decimal("0")
    delta_n = 0
    for line in lines:
        outcome = _process_line(session, invoice_id=invoice_id, line=line, vendor_name=vendor_name)
        if outcome.match_status == _MATCH_MATCHED:
            matched_count += 1
        elif outcome.match_status == _MATCH_PARTIAL:
            partial_count += 1
        else:
            unmatched_count += 1
        if outcome.delta_pct is not None:
            delta_sum += outcome.delta_pct
            delta_n += 1
    total_delta_pct = float(delta_sum / delta_n) if delta_n else 0.0
    _log("compare_invoice.done", invoice_id=invoice_id, charges_processed=len(lines), matched=matched_count, partial=partial_count, unmatched=unmatched_count, duration_ms=int((time.perf_counter() - started) * 1000), phase="end")
    return json.dumps({"invoice_id": invoice_id, "charges_processed": len(lines), "matched": matched_count, "partial": partial_count, "unmatched": unmatched_count, "total_delta_pct": total_delta_pct})
{% endraw %}
$$;

-- ---------------------------------------------------------------------------
-- Step 4: Deploy sp_detect_anomalies
-- ---------------------------------------------------------------------------

CREATE OR REPLACE PROCEDURE sp_detect_anomalies(invoice_id VARCHAR)
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    COMMENT = 'Phase 1: 10 rule-based anomaly checks + Cortex LLM review. Reads from SERVICE_INVENTORY + SOF_CIRCUIT + LLM_INVOICE_EXTRACT.'
    EXECUTE AS CALLER
    AS $$
{% raw %}
from __future__ import annotations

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

_PRICE_VARIANCE_THRESHOLD_PCT = Decimal("5")

_SEVERITY_LOW = "low"
_SEVERITY_MEDIUM = "medium"
_SEVERITY_HIGH = "high"
_SEVERITY_CRITICAL = "critical"

_STATUS_OPEN = "open"

_INVOICE_STATUS_PASS = "PASS"
_INVOICE_STATUS_WARNING = "WARNING"
_INVOICE_STATUS_FAIL = "FAIL"
_INVOICE_APPROVAL_THRESHOLD = Decimal("25000")

_CREDIT_KEYWORDS = frozenset(["usac", "e-rate", "rhc", "discount", "promo", "promotional", "adjustment", "rebate", "refund", "credit"])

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


def _to_decimal(value: Any) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    return Decimal(str(value))


def _to_optional_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _ensure_invoice_exists(session: Session, invoice_id: str) -> dict[str, Any]:
    rows = session.sql(
        "SELECT invoice_extract_id, invoice_id, vendor_name, total_amount, "
        "  billing_period_start, billing_period_end "
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT WHERE invoice_id = ?",
        params=[invoice_id],
    ).collect()
    if not rows:
        raise ValueError(f"invoice_id={invoice_id} not found in LLM_INVOICE_EXTRACT")
    row = rows[0]
    return {"invoice_id": _row_get(row, "INVOICE_ID"), "invoice_extract_id": str(_row_get(row, "INVOICE_EXTRACT_ID")), "vendor_name": _row_get(row, "VENDOR_NAME"), "total_amount": _to_decimal(_row_get(row, "TOTAL_AMOUNT")), "period_start": _row_get(row, "BILLING_PERIOD_START"), "period_end": _row_get(row, "BILLING_PERIOD_END")}


def _purge_existing_anomalies(session: Session, invoice_id: str) -> None:
    session.sql("DELETE FROM ANOMALIES WHERE invoice_id = ? AND detection_method IN (?, ?)", params=[invoice_id, _DETECTION_RULE, _DETECTION_LLM]).collect()


def _fetch_charges(session: Session, invoice_id: str) -> list[_ChargeRow]:
    rows = session.sql(
        "SELECT charge_id, invoice_id, so_id, service_id, circuit_id, description, "
        "  charge_type, invoiced_amount, contracted_amount, delta_pct, match_status, "
        "  invoiced_bandwidth_mbps, contracted_bandwidth_mbps, billing_period_start, billing_period_end "
        "FROM SA_INVOICE_CHARGE WHERE invoice_id = ?", params=[invoice_id]).collect()
    return [_ChargeRow(charge_id=str(_row_get(r, "CHARGE_ID")), invoice_id=str(_row_get(r, "INVOICE_ID")), so_id=_row_get(r, "SO_ID"), service_id=_row_get(r, "SERVICE_ID"), circuit_id=_row_get(r, "CIRCUIT_ID"), description=_row_get(r, "DESCRIPTION"), charge_type=_row_get(r, "CHARGE_TYPE"), invoiced_amount=_to_decimal(_row_get(r, "INVOICED_AMOUNT")), contracted_amount=_to_optional_decimal(_row_get(r, "CONTRACTED_AMOUNT")), delta_pct=_to_optional_decimal(_row_get(r, "DELTA_PCT")), match_status=_row_get(r, "MATCH_STATUS"), invoiced_bandwidth_mbps=_row_get(r, "INVOICED_BANDWIDTH_MBPS"), contracted_bandwidth_mbps=_row_get(r, "CONTRACTED_BANDWIDTH_MBPS"), billing_period_start=_row_get(r, "BILLING_PERIOD_START"), billing_period_end=_row_get(r, "BILLING_PERIOD_END")) for r in rows]


def _severity_for_price_variance(delta_pct: Decimal) -> str:
    magnitude = abs(delta_pct)
    if magnitude > Decimal("50"): return _SEVERITY_CRITICAL
    if magnitude > Decimal("20"): return _SEVERITY_HIGH
    if magnitude > Decimal("10"): return _SEVERITY_MEDIUM
    return _SEVERITY_LOW


def _check_price_variance(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for c in charges:
        if c.delta_pct is None or abs(c.delta_pct) <= _PRICE_VARIANCE_THRESHOLD_PCT:
            continue
        out.append(_DetectedAnomaly(anomaly_type="PRICE_VARIANCE", severity=_severity_for_price_variance(c.delta_pct), description=f"Circuit {c.circuit_id}: invoiced ${c.invoiced_amount} vs vendor-stated MRC ${c.contracted_amount} (delta {c.delta_pct:.1f}%)", invoice_amount=c.invoiced_amount, expected_amount=c.contracted_amount, delta_pct=c.delta_pct, detection_method=_DETECTION_RULE, so_id=c.so_id, source_charge_id=c.charge_id))
    return out


def _check_phantom_billing(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    return [_DetectedAnomaly(anomaly_type="PHANTOM_BILLING", severity=_SEVERITY_HIGH, description=f"Circuit {c.circuit_id or '(unknown)'}: billed ${c.invoiced_amount} but not found in vendor inventory", invoice_amount=c.invoiced_amount, expected_amount=None, delta_pct=None, detection_method=_DETECTION_RULE, so_id=None, source_charge_id=c.charge_id) for c in charges if (c.match_status or "").lower() == "unmatched"]


def _check_disconnected_billing(session: Session, charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    relevant = [str(c.circuit_id) for c in charges if c.circuit_id and (c.match_status or "").lower() != "unmatched"]
    if not relevant:
        return []
    placeholders = ", ".join(["?"] * len(relevant))
    rows = session.sql(f"SELECT CIRCUIT_ID, STATUS FROM VENDOR_INVENTORY.SERVICE_INVENTORY WHERE CIRCUIT_ID IN ({placeholders})", params=relevant).collect()
    cache: dict[str, str | None] = {}
    for r in rows:
        cache[str(_row_get(r, "CIRCUIT_ID"))] = _row_get(r, "STATUS")
    out: list[_DetectedAnomaly] = []
    for c in charges:
        if not c.circuit_id or (c.match_status or "").lower() == "unmatched":
            continue
        cid = str(c.circuit_id)
        status = cache.get(cid)
        if status is None or status == "Active":
            continue
        out.append(_DetectedAnomaly(anomaly_type="DISCONNECTED_BILLING", severity=_SEVERITY_HIGH, description=f"Circuit {cid}: billed ${c.invoiced_amount} but inventory shows status '{status}' (not Active)", invoice_amount=c.invoiced_amount, expected_amount=None, delta_pct=None, detection_method=_DETECTION_RULE, so_id=c.so_id, source_charge_id=c.charge_id))
    return out


def _check_missing_billing(session: Session, invoice_id: str, charges: list[_ChargeRow], vendor_name: str) -> list[_DetectedAnomaly]:
    billed = {c.circuit_id for c in charges if c.circuit_id}
    rows = session.sql("SELECT CIRCUIT_ID, MRC, SERVICE_SUMMARY FROM VENDOR_INVENTORY.SERVICE_INVENTORY WHERE STATUS = 'Active' AND VENDOR = ?", params=[vendor_name]).collect()
    out: list[_DetectedAnomaly] = []
    for r in rows:
        cid = str(_row_get(r, "CIRCUIT_ID"))
        if cid in billed:
            continue
        mrc = _to_optional_decimal(_row_get(r, "MRC"))
        out.append(_DetectedAnomaly(anomaly_type="MISSING_BILLING", severity=_SEVERITY_MEDIUM, description=f"Active circuit {cid} ({(_row_get(r, 'SERVICE_SUMMARY') or '')[:80]}) not billed on invoice {invoice_id}. Vendor MRC: ${mrc}", invoice_amount=Decimal("0"), expected_amount=mrc, delta_pct=None, detection_method=_DETECTION_RULE))
    return out


def _check_bandwidth_mismatch(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for c in charges:
        if c.invoiced_bandwidth_mbps is None or c.contracted_bandwidth_mbps is None:
            continue
        if float(c.invoiced_bandwidth_mbps) == float(c.contracted_bandwidth_mbps):
            continue
        out.append(_DetectedAnomaly(anomaly_type="BANDWIDTH_MISMATCH", severity=_SEVERITY_MEDIUM, description=f"Circuit {c.circuit_id}: invoice shows {c.invoiced_bandwidth_mbps}Mbps but inventory shows {c.contracted_bandwidth_mbps}Mbps", invoice_amount=c.invoiced_amount, expected_amount=c.contracted_amount, delta_pct=c.delta_pct, detection_method=_DETECTION_RULE, so_id=c.so_id, source_charge_id=c.charge_id))
    return out


def _check_duplicate_billing(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    buckets: dict[str, list[_ChargeRow]] = {}
    for c in charges:
        if c.circuit_id:
            buckets.setdefault(str(c.circuit_id), []).append(c)
    out: list[_DetectedAnomaly] = []
    for cid, group in buckets.items():
        if len(group) <= 1:
            continue
        amounts = [c.invoiced_amount for c in group]
        avg = sum(amounts) / len(amounts) if amounts else Decimal("0")
        if avg == 0:
            continue
        if not all(abs(a - avg) / abs(avg) < Decimal("0.01") for a in amounts):
            continue
        for c in group:
            out.append(_DetectedAnomaly(anomaly_type="DUPLICATE_BILLING", severity=_SEVERITY_CRITICAL, description=f"Circuit {cid} appears {len(group)} times with similar amount ${c.invoiced_amount}", invoice_amount=c.invoiced_amount, expected_amount=c.contracted_amount, delta_pct=c.delta_pct, detection_method=_DETECTION_RULE, so_id=c.so_id, source_charge_id=c.charge_id))
    return out


def _extract_category_from_description(description: str | None) -> str | None:
    if not description:
        return None
    d = description.lower()
    if any(k in d for k in ("dia", "dedicated internet", "internet access")):
        return "Internet"
    if any(k in d for k in ("evpl", "e-lan", "ethernet", "vpls")):
        return "Ethernet"
    if "dark fiber" in d:
        return "Dark Fiber"
    if "voice" in d or "pots" in d:
        return "Voice"
    return None


def _check_incorrect_mapping(session: Session, charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    cache: dict[str, str | None] = {}
    for c in charges:
        if not c.circuit_id or (c.match_status or "").lower() == "unmatched":
            continue
        inv_cat = _extract_category_from_description(c.description)
        if not inv_cat:
            continue
        cid = str(c.circuit_id)
        if cid not in cache:
            rows = session.sql("SELECT SERVICE_CATEGORY FROM VENDOR_INVENTORY.SERVICE_INVENTORY WHERE CIRCUIT_ID = ?", params=[cid]).collect()
            cache[cid] = str(_row_get(rows[0], "SERVICE_CATEGORY")) if rows else None
        ic = cache[cid]
        if not ic or inv_cat.lower() == ic.lower():
            continue
        out.append(_DetectedAnomaly(anomaly_type="INCORRECT_MAPPING", severity=_SEVERITY_MEDIUM, description=f"Circuit {cid}: invoice describes as '{inv_cat}' but inventory categorizes as '{ic}'", invoice_amount=c.invoiced_amount, expected_amount=c.contracted_amount, delta_pct=None, detection_method=_DETECTION_RULE, so_id=c.so_id, source_charge_id=c.charge_id))
    return out


def _check_unknown_credit(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for c in charges:
        if c.invoiced_amount >= 0:
            continue
        if any(kw in (c.description or "").lower() for kw in _CREDIT_KEYWORDS):
            continue
        out.append(_DetectedAnomaly(anomaly_type="UNKNOWN_CREDIT", severity=_SEVERITY_LOW, description=f"Credit of ${abs(c.invoiced_amount)} on circuit {c.circuit_id or '(unknown)'} -- source unclear: '{(c.description or '')[:100]}'", invoice_amount=c.invoiced_amount, expected_amount=None, delta_pct=None, detection_method=_DETECTION_RULE, source_charge_id=c.charge_id))
    return out


def _check_uncontracted_service(session: Session, vendor_name: str) -> list[_DetectedAnomaly]:
    sof_rows = session.sql("SELECT sc.LOC_A_ADDRESS, sc.MRC, sc.PRODUCT_TYPE FROM SERVICE_ORDER_FORMS.SOF_CIRCUIT sc JOIN SERVICE_ORDER_FORMS.SOF_ORDER so ON so.SO_NUMBER = sc.SO_NUMBER WHERE so.VENDOR = ?", params=[vendor_name]).collect()
    if not sof_rows:
        return []
    sigs: set[tuple[str, Decimal]] = set()
    for r in sof_rows:
        sigs.add(((str(_row_get(r, "LOC_A_ADDRESS") or "")).strip().lower()[:30], _to_decimal(_row_get(r, "MRC") or "0")))
    inv_rows = session.sql("SELECT CIRCUIT_ID, A_LOCATION_ADDRESS, MRC, SERVICE_SUMMARY FROM VENDOR_INVENTORY.SERVICE_INVENTORY WHERE STATUS = 'Active' AND VENDOR = ?", params=[vendor_name]).collect()
    out: list[_DetectedAnomaly] = []
    for r in inv_rows:
        loc = (str(_row_get(r, "A_LOCATION_ADDRESS") or "")).strip().lower()[:30]
        mrc = _to_decimal(_row_get(r, "MRC") or "0")
        if (loc, mrc) in sigs:
            continue
        out.append(_DetectedAnomaly(anomaly_type="UNCONTRACTED_SERVICE", severity=_SEVERITY_MEDIUM, description=f"Circuit {_row_get(r, 'CIRCUIT_ID')} ({(_row_get(r, 'SERVICE_SUMMARY') or '')[:60]}) is in vendor inventory but has no matching Service Order", invoice_amount=None, expected_amount=_to_optional_decimal(_row_get(r, "MRC")), delta_pct=None, detection_method=_DETECTION_RULE))
    return out


def _check_missing_contracted_charge(session: Session, charges: list[_ChargeRow], vendor_name: str) -> list[_DetectedAnomaly]:
    billed = {c.circuit_id for c in charges if c.circuit_id}
    sof_rows = session.sql("SELECT sc.CIRCUIT_SLOT, sc.SO_NUMBER, sc.PRODUCT_TYPE, sc.MRC, sc.LOC_A_ADDRESS, sc.BANDWIDTH_RAW FROM SERVICE_ORDER_FORMS.SOF_CIRCUIT sc JOIN SERVICE_ORDER_FORMS.SOF_ORDER so ON so.SO_NUMBER = sc.SO_NUMBER WHERE so.VENDOR = ? AND sc.MRC > 0", params=[vendor_name]).collect()
    # Prefetch all active inventory circuits for this vendor to avoid N+1 queries
    all_inv_rows = session.sql("SELECT CIRCUIT_ID, A_LOCATION_ADDRESS FROM VENDOR_INVENTORY.SERVICE_INVENTORY WHERE STATUS = 'Active' AND VENDOR = ?", params=[vendor_name]).collect()
    inv_by_loc: dict[str, list[str]] = {}
    for inv_row in all_inv_rows:
        inv_loc = (str(_row_get(inv_row, "A_LOCATION_ADDRESS") or "")).strip().lower()[:20]
        inv_by_loc.setdefault(inv_loc, []).append(str(_row_get(inv_row, "CIRCUIT_ID")))
    out: list[_DetectedAnomaly] = []
    for r in sof_rows:
        loc = _row_get(r, "LOC_A_ADDRESS") or ""
        loc_prefix = loc.strip().lower()[:20]
        matched_circuits: list[str] = []
        for inv_loc_key, inv_cids in inv_by_loc.items():
            if loc_prefix and (loc_prefix in inv_loc_key or inv_loc_key in loc_prefix):
                matched_circuits.extend(inv_cids)
                break
        if any(cid in billed for cid in matched_circuits):
            continue
        mrc = _to_optional_decimal(_row_get(r, "MRC"))
        out.append(_DetectedAnomaly(anomaly_type="MISSING_CONTRACTED_CHARGE", severity=_SEVERITY_MEDIUM, description=f"SO {_row_get(r, 'SO_NUMBER')} slot {_row_get(r, 'CIRCUIT_SLOT')}: {_row_get(r, 'PRODUCT_TYPE') or ''} {_row_get(r, 'BANDWIDTH_RAW') or ''} ${mrc}/mo at {loc[:50]} -- not billed on this invoice", invoice_amount=Decimal("0"), expected_amount=mrc, delta_pct=None, detection_method=_DETECTION_RULE, so_id=str(_row_get(r, "SO_NUMBER"))))
    return out


def _fetch_inventory_excerpt(session: Session, circuit_id: str | None) -> str:
    if not circuit_id:
        return ""
    rows = session.sql("SELECT CIRCUIT_ID, MRC, SERVICE_SPEED_MBPS, SERVICE_TYPE, STATUS, AB_NUMBER FROM VENDOR_INVENTORY.SERVICE_INVENTORY WHERE CIRCUIT_ID = ?", params=[circuit_id]).collect()
    if not rows:
        return ""
    r = rows[0]
    return f"Circuit {_row_get(r, 'CIRCUIT_ID')} MRC=${_row_get(r, 'MRC')} speed={_row_get(r, 'SERVICE_SPEED_MBPS')}Mbps type={_row_get(r, 'SERVICE_TYPE')} status={_row_get(r, 'STATUS')} account={_row_get(r, 'AB_NUMBER')}"


def _call_cortex_for_variance(session: Session, *, contract_excerpt: str, invoice_excerpt: str) -> dict[str, Any]:
    prompt = _LLM_PROMPT.replace("{contract_excerpt}", contract_excerpt).replace("{invoice_excerpt}", invoice_excerpt)
    rows = session.sql("SELECT SNOWFLAKE.CORTEX.COMPLETE(?, ?) AS RESPONSE", params=[_CORTEX_MODEL, prompt]).collect()
    if not rows:
        return {"legitimate": False, "reasoning": "no cortex response", "severity": _SEVERITY_MEDIUM}
    raw = str(_row_get(rows[0], "RESPONSE")).strip()
    if raw.startswith("```"):
        raw = raw[3:]
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.rsplit("```", 1)[0]
    try:
        return json.loads(raw.strip())
    except json.JSONDecodeError:
        return {"legitimate": False, "reasoning": f"unparseable cortex response: {raw[:200]}", "severity": _SEVERITY_MEDIUM}


def _llm_review_price_variances(session: Session, price_variances: list[_DetectedAnomaly], charges_by_id: dict[str, _ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for v in price_variances:
        charge = charges_by_id.get(v.source_charge_id or "")
        if charge is None:
            continue
        excerpt = _fetch_inventory_excerpt(session, charge.circuit_id)
        inv_ex = f"circuit={charge.circuit_id} description={charge.description} invoiced=${charge.invoiced_amount} vendor_mrc=${charge.contracted_amount} delta_pct={charge.delta_pct}"
        result = _call_cortex_for_variance(session, contract_excerpt=excerpt, invoice_excerpt=inv_ex)
        sev = str(result.get("severity") or _SEVERITY_MEDIUM).lower()
        if sev not in {_SEVERITY_LOW, _SEVERITY_MEDIUM, _SEVERITY_HIGH, _SEVERITY_CRITICAL}:
            sev = _SEVERITY_MEDIUM
        out.append(_DetectedAnomaly(anomaly_type="PRICE_VARIANCE", severity=sev, description=f"LLM review of circuit {charge.circuit_id}: legitimate={result.get('legitimate')}; {str(result.get('reasoning') or '')[:280]}", invoice_amount=charge.invoiced_amount, expected_amount=charge.contracted_amount, delta_pct=charge.delta_pct, detection_method=_DETECTION_LLM, so_id=charge.so_id, cortex_reasoning=result, source_charge_id=charge.charge_id))
    return out


def _compute_invoice_status(by_severity: dict[str, int], invoice_total: Decimal, total_anomalies: int) -> str:
    if total_anomalies == 0:
        return _INVOICE_STATUS_PASS
    if by_severity.get(_SEVERITY_CRITICAL, 0) > 0:
        return _INVOICE_STATUS_FAIL
    if invoice_total > _INVOICE_APPROVAL_THRESHOLD:
        return _INVOICE_STATUS_FAIL
    return _INVOICE_STATUS_WARNING


def _update_invoice_anomaly_status(session: Session, invoice_id: str, status: str) -> None:
    session.sql("UPDATE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT SET anomaly_status = ?, updated_at = CURRENT_TIMESTAMP() WHERE invoice_id = ?", params=[status, invoice_id]).collect()


def _cortex_reasoning_json(reasoning: dict[str, Any] | None) -> str | None:
    if reasoning is None:
        return None
    return json.dumps(reasoning)


def _insert_anomaly(session: Session, invoice_id: str, anomaly: _DetectedAnomaly) -> None:
    session.sql(
        "INSERT INTO ANOMALIES (anomaly_id, invoice_id, so_id, contract_id, charge_id, anomaly_type, severity, description, invoice_amount, expected_amount, delta_pct, detection_method, cortex_reasoning, status"
        ") SELECT ?, ?, ?, ?, ?, ?, ?, ?, TRY_TO_DECIMAL(TO_VARCHAR(?), 12, 4), TRY_TO_DECIMAL(TO_VARCHAR(?), 12, 4), TRY_TO_DECIMAL(TO_VARCHAR(?), 8, 4), ?, TRY_PARSE_JSON(?), ?",
        params=[str(uuid.uuid4()), invoice_id, anomaly.so_id, anomaly.contract_id, anomaly.source_charge_id, anomaly.anomaly_type, anomaly.severity, anomaly.description, str(anomaly.invoice_amount) if anomaly.invoice_amount is not None else None, str(anomaly.expected_amount) if anomaly.expected_amount is not None else None, str(anomaly.delta_pct) if anomaly.delta_pct is not None else None, anomaly.detection_method, _cortex_reasoning_json(anomaly.cortex_reasoning), _STATUS_OPEN]).collect()


def handler(session: Session, invoice_id: str) -> str:
    started = time.perf_counter()
    _log("detect_anomalies.start", invoice_id=invoice_id, phase="begin")
    invoice = _ensure_invoice_exists(session, invoice_id)
    vendor_name = invoice.get("vendor_name")
    if not vendor_name:
        raise ValueError(f"invoice_id={invoice_id} has no vendor_name in LLM_INVOICE_EXTRACT; cannot run vendor-scoped anomaly rules")
    _purge_existing_anomalies(session, invoice_id)
    charges = _fetch_charges(session, invoice_id)
    charges_by_id = {c.charge_id: c for c in charges}
    rule_anomalies: list[_DetectedAnomaly] = []
    rule_anomalies.extend(_check_price_variance(charges))
    rule_anomalies.extend(_check_phantom_billing(charges))
    rule_anomalies.extend(_check_disconnected_billing(session, charges))
    rule_anomalies.extend(_check_missing_billing(session, invoice_id, charges, vendor_name))
    rule_anomalies.extend(_check_bandwidth_mismatch(charges))
    rule_anomalies.extend(_check_duplicate_billing(charges))
    rule_anomalies.extend(_check_incorrect_mapping(session, charges))
    rule_anomalies.extend(_check_unknown_credit(charges))
    rule_anomalies.extend(_check_uncontracted_service(session, vendor_name))
    rule_anomalies.extend(_check_missing_contracted_charge(session, charges, vendor_name))
    price_variances = [a for a in rule_anomalies if a.anomaly_type == "PRICE_VARIANCE"]
    price_variances.sort(key=lambda a: abs(a.delta_pct or Decimal("0")), reverse=True)
    llm_anomalies = _llm_review_price_variances(session, price_variances[:10], charges_by_id)
    counters = _RunCounters()
    written = 0
    for anomaly in rule_anomalies + llm_anomalies:
        _insert_anomaly(session, invoice_id, anomaly)
        counters.record(anomaly)
        written += 1
    invoice_total = invoice.get("total_amount") or Decimal("0")
    invoice_status = _compute_invoice_status(counters.by_severity, invoice_total, written)
    _update_invoice_anomaly_status(session, invoice_id, invoice_status)
    _log("detect_anomalies.done", invoice_id=invoice_id, anomalies_written=written, by_type=counters.by_type, by_severity=counters.by_severity, invoice_status=invoice_status, duration_ms=int((time.perf_counter() - started) * 1000), phase="end")
    return json.dumps({"invoice_id": invoice_id, "anomalies_written": written, "by_type": counters.by_type, "by_severity": counters.by_severity, "invoice_status": invoice_status})
{% endraw %}
$$;

-- ---------------------------------------------------------------------------
-- Verification
-- ---------------------------------------------------------------------------

SHOW PROCEDURES LIKE 'SP_COMPARE_INVOICE_TO_CONTRACT' IN SCHEMA {{ schema }};
DESC PROCEDURE sp_compare_invoice_to_contract(VARCHAR);

