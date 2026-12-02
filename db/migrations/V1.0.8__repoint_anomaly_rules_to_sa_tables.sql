-- =============================================================================
-- V1.0.8 -- Repoint anomaly detection rules 9 & 10 to SA_SERVICE_ORDER /
--           SA_ORDER_SERVICE / SA_LOCATION (same schema, already populated by
--           the bridge_sof pipeline) instead of SERVICE_ORDER_FORMS.SOF_* which
--           does not exist as a schema in this database.
--
-- Summary of changes:
--   1. CREATE OR REPLACE PROCEDURE sp_detect_anomalies
--      - _check_uncontracted_service now queries SA_ORDER_SERVICE + SA_LOCATION
--        joined to SA_SERVICE_ORDER (by provider = vendor_name)
--      - _check_missing_contracted_charge uses the same tables
--      - All other rules are unchanged
--
-- Idempotent: CREATE OR REPLACE.
-- =============================================================================

USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

CREATE OR REPLACE PROCEDURE sp_detect_anomalies(invoice_id VARCHAR)
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    COMMENT = 'Phase 1: 10 rule-based anomaly checks + Cortex LLM review. Reads from VENDOR_INVENTORY.SERVICE_INVENTORY, SA_SERVICE_ORDER, SA_ORDER_SERVICE, SA_LOCATION, SA_INVOICE_CHARGE, and INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT.'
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
    """Flag active inventory circuits that have no matching SA_ORDER_SERVICE record."""
    # Fetch all contracted service signatures (location prefix + MRC) from SA tables
    sof_rows = session.sql(
        "SELECT loc.RAW_ADDRESS, os.MRC, os.PRODUCT_TYPE "
        "FROM SA_ORDER_SERVICE os "
        "JOIN SA_SERVICE_ORDER so ON so.SO_ID = os.SO_ID "
        "JOIN SA_LOCATION loc ON loc.LOCATION_ID = os.LOCATION_A_ID "
        "WHERE so.PROVIDER = ? AND so.STATUS = 'active'",
        params=[vendor_name],
    ).collect()
    if not sof_rows:
        return []
    sigs: set[tuple[str, Decimal]] = set()
    for r in sof_rows:
        sigs.add(((str(_row_get(r, "RAW_ADDRESS") or "")).strip().lower()[:30], _to_decimal(_row_get(r, "MRC") or "0")))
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
    """Flag contracted services (SA_ORDER_SERVICE) that are not billed on this invoice."""
    billed = {c.circuit_id for c in charges if c.circuit_id}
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
    all_inv_rows = session.sql("SELECT CIRCUIT_ID, A_LOCATION_ADDRESS FROM VENDOR_INVENTORY.SERVICE_INVENTORY WHERE STATUS = 'Active' AND VENDOR = ?", params=[vendor_name]).collect()
    inv_by_loc: dict[str, list[str]] = {}
    for inv_row in all_inv_rows:
        inv_loc = (str(_row_get(inv_row, "A_LOCATION_ADDRESS") or "")).strip().lower()[:20]
        inv_by_loc.setdefault(inv_loc, []).append(str(_row_get(inv_row, "CIRCUIT_ID")))
    out: list[_DetectedAnomaly] = []
    for r in sof_rows:
        loc = _row_get(r, "RAW_ADDRESS") or ""
        loc_prefix = loc.strip().lower()[:20]
        matched_circuits: list[str] = []
        for inv_loc_key, inv_cids in inv_by_loc.items():
            if loc_prefix and (loc_prefix in inv_loc_key or inv_loc_key in loc_prefix):
                matched_circuits.extend(inv_cids)
                break
        if any(cid in billed for cid in matched_circuits):
            continue
        mrc = _to_optional_decimal(_row_get(r, "MRC"))
        bw = _row_get(r, "BANDWIDTH_MBPS")
        bw_str = f"{bw}Mbps" if bw else ""
        out.append(_DetectedAnomaly(anomaly_type="MISSING_CONTRACTED_CHARGE", severity=_SEVERITY_MEDIUM, description=f"SO {_row_get(r, 'SO_ID')} seq {_row_get(r, 'SERVICE_SEQUENCE')}: {_row_get(r, 'PRODUCT_TYPE') or ''} {bw_str} ${mrc}/mo at {loc[:50]} -- not billed on this invoice", invoice_amount=Decimal("0"), expected_amount=mrc, delta_pct=None, detection_method=_DETECTION_RULE, so_id=str(_row_get(r, "SO_ID"))))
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

SHOW PROCEDURES LIKE 'SP_DETECT_ANOMALIES' IN SCHEMA {{ schema }};
DESC PROCEDURE sp_detect_anomalies(VARCHAR);

