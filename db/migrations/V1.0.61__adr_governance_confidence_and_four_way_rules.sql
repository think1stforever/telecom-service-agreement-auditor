-- =============================================================================
-- V1.0.61 -- ADR governance, confidence scoring, telemetry, and rule config
--
-- Additive forward-only migration implementing:
--   - SA_RULE_CONFIG + idempotent MERGE threshold seed rows (ADR-003)
--   - DATA_QUALITY_EXCEPTION governance exception queue (ADR-001 / Gap C2)
--   - SA_TELEMETRY_OBSERVATION 4th OBSERVED pillar (ADR-005)
--   - Governance, confidence, geolocation, and LLM prompt audit columns on
--     SA_DOCUMENT, SA_ORDER_SERVICE, SA_LOCATION, SA_INVOICE_CHARGE,
--     SA_SERVICE_INSTANCE, and ANOMALIES
--   - Least-privilege SELECT, INSERT, UPDATE grants to {{ etl_role }}
--
-- Variables (injected by schemachange --vars):
--   {{ ddl_role }}   TELECOM_AUDIT_DEV_ADMIN_ROLE | TELECOM_AUDIT_STAGE_ADMIN_ROLE | TELECOM_AUDIT_PROD_ADMIN_ROLE
--   {{ database }}   TELECOM_AUDIT_DB_DEV | TELECOM_AUDIT_DB_STAGE | TELECOM_AUDIT_DB_PROD
--   {{ schema }}     SERVICE_AGREEMENTS
--   {{ etl_role }}   TELECOM_AUDIT_DEV_ETL_ROLE | TELECOM_AUDIT_STAGE_ETL_ROLE | TELECOM_AUDIT_PROD_ETL_ROLE
--
-- =============================================================================

USE ROLE {{ ddl_role }};
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

-- -----------------------------------------------------------------------------
-- 1. SA_RULE_CONFIG -- configurable rule & confidence thresholds (ADR-003)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS SA_RULE_CONFIG (
    config_key    VARCHAR(128)   NOT NULL PRIMARY KEY,
    config_value  VARCHAR(256)   NOT NULL,
    value_type    VARCHAR(32)    NOT NULL,
    description   VARCHAR(1000),
    updated_at    TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_by    VARCHAR        DEFAULT CURRENT_USER()
);

MERGE INTO SA_RULE_CONFIG AS target
USING (
    SELECT 'price_variance_low_pct' AS config_key, '5.0' AS config_value, 'decimal' AS value_type,
           'Minimum positive overbilling percentage delta for low price variance severity' AS description
    UNION ALL
    SELECT 'price_variance_medium_pct', '15.0', 'decimal',
           'Percentage delta threshold for medium overbilling price variance severity'
    UNION ALL
    SELECT 'price_variance_high_pct', '30.0', 'decimal',
           'Percentage delta threshold for high overbilling price variance severity'
    UNION ALL
    SELECT 'price_variance_critical_pct', '50.0', 'decimal',
           'Percentage delta threshold for critical overbilling price variance severity'
    UNION ALL
    SELECT 'underbilling_severity', 'low', 'string',
           'Default anomaly severity assigned to negative (underbilling) price variances'
    UNION ALL
    SELECT 'extraction_review_threshold', '0.95', 'float',
           'Minimum extraction confidence score required before routing to needs_review'
    UNION ALL
    SELECT 'match_auto_approve_threshold', '0.95', 'float',
           'Minimum match confidence score required for automatic approval'
    UNION ALL
    SELECT 'idle_circuit_days', '30', 'integer',
           'Observation window in days used to evaluate idle circuit utilization'
    UNION ALL
    SELECT 'idle_circuit_max_utilization_pct', '1.0', 'decimal',
           'Maximum average utilization percentage threshold to flag a billed circuit as idle'
    UNION ALL
    SELECT 'sla_min_qoe_score', '6.0', 'decimal',
           'Minimum acceptable mean QoE score before flagging an SLA mismatch'
    UNION ALL
    SELECT 'invoice_approval_threshold_usd', '25000.0', 'decimal',
           'Invoice dollar threshold above which flagged invoices require FAIL status'
) AS source
ON target.config_key = source.config_key
WHEN NOT MATCHED THEN INSERT (
    config_key, config_value, value_type, description
) VALUES (
    source.config_key, source.config_value, source.value_type, source.description
);

-- -----------------------------------------------------------------------------
-- 2. DATA_QUALITY_EXCEPTION -- structured quarantine & review log (ADR-001)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS DATA_QUALITY_EXCEPTION (
    exception_id      VARCHAR        NOT NULL PRIMARY KEY DEFAULT UUID_STRING(),
    source_table      VARCHAR(128)   NOT NULL,
    source_record_id  VARCHAR(256)   NOT NULL,
    rule_code         VARCHAR(64)    NOT NULL,
    severity          VARCHAR(16)    NOT NULL,
    field_name        VARCHAR(128),
    message           VARCHAR(2000)  NOT NULL,
    status            VARCHAR(32)    NOT NULL DEFAULT 'open',
    owner             VARCHAR(128),
    created_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    resolved_at       TIMESTAMP_TZ,
    updated_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- -----------------------------------------------------------------------------
-- 3. SA_TELEMETRY_OBSERVATION -- 4th OBSERVED pillar (ADR-005)
--    Designed to ingest circuit health & utilization summaries from the
--    companion healthcare-network-qoe repository.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS SA_TELEMETRY_OBSERVATION (
    observation_id         VARCHAR        NOT NULL PRIMARY KEY DEFAULT UUID_STRING(),
    circuit_id             VARCHAR(256)   NOT NULL,
    normalized_circuit_id  VARCHAR(256)   NOT NULL,
    site_code              VARCHAR(64),
    window_start           TIMESTAMP_TZ   NOT NULL,
    window_end             TIMESTAMP_TZ   NOT NULL,
    avg_utilization_pct    NUMBER(6,2),
    active_days_30d        INTEGER,
    mean_qoe_score         NUMBER(5,2),
    availability_pct       NUMBER(6,3),
    last_seen_at           TIMESTAMP_TZ,
    source_system          VARCHAR(64)    DEFAULT 'healthcare_network_qoe',
    ingested_at            TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at             TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- -----------------------------------------------------------------------------
-- 4. Governance & Confidence Columns on Existing Base Tables
-- -----------------------------------------------------------------------------
ALTER TABLE SA_DOCUMENT ADD COLUMN IF NOT EXISTS document_hash VARCHAR(64);
ALTER TABLE SA_DOCUMENT ADD COLUMN IF NOT EXISTS extraction_confidence FLOAT;

ALTER TABLE SA_ORDER_SERVICE ADD COLUMN IF NOT EXISTS extraction_confidence FLOAT;

ALTER TABLE SA_LOCATION ADD COLUMN IF NOT EXISTS normalized_address_key VARCHAR(512);
ALTER TABLE SA_LOCATION ADD COLUMN IF NOT EXISTS latitude FLOAT;
ALTER TABLE SA_LOCATION ADD COLUMN IF NOT EXISTS longitude FLOAT;

ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS match_confidence FLOAT;
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS raw_record VARIANT;

ALTER TABLE SA_SERVICE_INSTANCE ADD COLUMN IF NOT EXISTS match_confidence FLOAT;

ALTER TABLE ANOMALIES ADD COLUMN IF NOT EXISTS prompt_version VARCHAR(32);
ALTER TABLE ANOMALIES ADD COLUMN IF NOT EXISTS prompt_hash VARCHAR(64);
ALTER TABLE ANOMALIES ADD COLUMN IF NOT EXISTS model_id VARCHAR(64);
ALTER TABLE ANOMALIES ADD COLUMN IF NOT EXISTS billing_direction VARCHAR(16);

-- -----------------------------------------------------------------------------
-- 5. Least-Privilege Runtime Grants
-- -----------------------------------------------------------------------------
GRANT SELECT, INSERT, UPDATE ON TABLE SA_RULE_CONFIG TO ROLE {{ etl_role }};
GRANT SELECT, INSERT, UPDATE ON TABLE DATA_QUALITY_EXCEPTION TO ROLE {{ etl_role }};
GRANT SELECT, INSERT, UPDATE ON TABLE SA_TELEMETRY_OBSERVATION TO ROLE {{ etl_role }};

-- -----------------------------------------------------------------------------
-- 6. Forward-only redeployment of sp_detect_anomalies (ADR-004 prompt metadata)
-- -----------------------------------------------------------------------------
CREATE OR REPLACE PROCEDURE sp_detect_anomalies(invoice_id VARCHAR)
    RETURNS VARCHAR
    LANGUAGE PYTHON
    RUNTIME_VERSION = '3.11'
    PACKAGES = ('snowflake-snowpark-python')
    HANDLER = 'handler'
    EXECUTE AS CALLER
AS
$$from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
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
_PROMPT_VERSION = "v2.0.0"
_PROMPT_HASH = hashlib.sha256(_LLM_PROMPT.encode("utf-8")).hexdigest()[:16]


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
    ship_to_location: str | None = None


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
    circuit_id: str | None = None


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
        key = _normalize_circuit_id(str(circuit_id))
        if key is None:
            continue
        current = latest.get(key)
        row_snapshot = _row_get_optional(row, "SNAPSHOT_DATE")
        current_snapshot = _row_get_optional(current, "SNAPSHOT_DATE") if current else None
        if current is None or _snapshot_is_newer(row_snapshot, current_snapshot):
            latest[key] = row
    return list(latest.values())


def _load_vendor_mrcs_by_circuit_month(
    session: "Session",
    charges: "list[_ChargeRow]",
    vendor_name: str | None = None,
) -> "tuple[dict[tuple[str, str | None], Decimal], set[tuple[str, str | None]]]":
    canonical_ids: set[str] = set()
    for c in charges:
        if not c.circuit_id:
            continue
        cid = _normalize_circuit_id(c.circuit_id)
        if cid is not None:
            canonical_ids.add(cid)
    if not canonical_ids:
        return {}, set()
    id_list = sorted(canonical_ids)
    placeholders = ", ".join(["?"] * len(id_list))
    params: list[Any] = list(id_list)
    vendor_filter = ""
    if vendor_name:
        vendor_filter = " AND VENDOR = ?"
        params.append(vendor_name)
    rows = session.sql(
        f"SELECT CIRCUIT_ID, MRC, SNAPSHOT_DATE FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        f"WHERE REGEXP_REPLACE(UPPER(CIRCUIT_ID), '[^0-9A-Z]', '') IN ({placeholders})"
        f"{vendor_filter} "
        f"QUALIFY ROW_NUMBER() OVER "
        f"(PARTITION BY REGEXP_REPLACE(UPPER(CIRCUIT_ID), '[^0-9A-Z]', '') "
        f", DATE_TRUNC('MONTH', SNAPSHOT_DATE) "
        f"ORDER BY SNAPSHOT_DATE DESC, LOAD_TIMESTAMP DESC, CIRCUIT_ID ASC) = 1",
        params=params,
    ).collect()
    by_circuit_month: dict[tuple[str, str | None], Decimal] = {}
    invalid_circuit_months: set[tuple[str, str | None]] = set()
    latest_by_circuit: dict[str, tuple[date | None, Decimal]] = {}
    for row in rows:
        cid_raw = _row_get_optional(row, "CIRCUIT_ID")
        if cid_raw is None:
            continue
        cid = _normalize_circuit_id(str(cid_raw))
        if cid is None:
            continue
        snapshot_value = _row_get_optional(row, "SNAPSHOT_DATE")
        month_key = _snapshot_month_key(snapshot_value)
        mrc = _to_optional_decimal(_row_get_optional(row, "MRC"))
        if mrc is None or mrc == 0:
            invalid_circuit_months.add((cid, month_key))
            continue
        by_circuit_month[(cid, month_key)] = mrc
        parsed = _parse_period_date(snapshot_value)
        previous = latest_by_circuit.get(cid)
        if previous is None or _snapshot_is_newer(parsed, previous[0]):
            latest_by_circuit[cid] = (parsed, mrc)
    for cid, (_, mrc) in latest_by_circuit.items():
        by_circuit_month.setdefault((cid, None), mrc)
    return by_circuit_month, invalid_circuit_months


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


_DIRECTIONAL_CANONICAL: dict[str, str] = {
    "N": "N", "NORTH": "N", "S": "S", "SOUTH": "S",
    "E": "E", "EAST": "E", "W": "W", "WEST": "W",
    "NE": "NE", "NORTHEAST": "NE", "NW": "NW", "NORTHWEST": "NW",
    "SE": "SE", "SOUTHEAST": "SE", "SW": "SW", "SOUTHWEST": "SW",
}


_NON_CITY_UNIT_NUMBER = r"\d+$"
_NON_CITY_FLOOR = r"(\d+(st|nd|rd|th)\s+)?floor\b.*"
_NON_CITY_SUITE = r"ste\s+\d+|suite\s+\d+"
_NON_CITY_LOWER_LEVEL_FLOOR = r"ll\d+\s+floor"
_NON_CITY_STATE_AND_ZIP = r"[a-z]{2}\s+\d{5}"
_NON_CITY_BARE_STATE = r"[a-z]{2}$"
_NON_CITY_FIELD = re.compile(
    "^(" + "|".join((
        _NON_CITY_UNIT_NUMBER,
        _NON_CITY_FLOOR,
        _NON_CITY_SUITE,
        _NON_CITY_LOWER_LEVEL_FLOOR,
        _NON_CITY_STATE_AND_ZIP,
        _NON_CITY_BARE_STATE,
    )) + ")",
    re.IGNORECASE,
)

_STATE_OR_STATE_ZIP_FIELD = re.compile(
    "^(" + _NON_CITY_STATE_AND_ZIP + "|" + _NON_CITY_BARE_STATE + ")",
    re.IGNORECASE,
)

_ZIP_AFTER_STATE = re.compile(r"\b[A-Za-z]{2}[,\s]+(\d{5})(?:-\d{4})?\b")
_ZIP_TOKEN = re.compile(r"\b(\d{5})(?:-\d{4})?\b")


def _extract_zipcode(raw: str) -> str:
    raw = raw.strip()
    state_anchored = _ZIP_AFTER_STATE.findall(raw)
    if state_anchored:
        return state_anchored[-1]
    for match in reversed(list(_ZIP_TOKEN.finditer(raw))):
        if match.start(1) > 0:
            return match.group(1)
    return ""


def _parse_address_components(raw: str) -> tuple[str, str, str, set[str], str]:
    if not raw:
        return ("", "", "", set(), "")

    tokens = re.sub(r"[,./;:()]+", " ", raw).upper().split()

    house_number = tokens[0] if tokens and tokens[0].isdigit() else ""

    directionals = {
        _DIRECTIONAL_CANONICAL[token]
        for token in tokens
        if token in _DIRECTIONAL_CANONICAL
    }

    zipcode = _extract_zipcode(raw)

    comma_fields = [segment.strip().lower() for segment in raw.split(",")]
    city = ""

    state_idx = next(
        (
            idx
            for idx, segment in enumerate(comma_fields)
            if segment and _STATE_OR_STATE_ZIP_FIELD.match(segment)
        ),
        None,
    )
    if state_idx is not None:
        for segment in reversed(comma_fields[1:state_idx]):
            if segment and not _NON_CITY_FIELD.match(segment):
                city = segment
                break

    if not city:
        for candidate in comma_fields[2:]:
            if candidate and not _NON_CITY_FIELD.match(candidate):
                city = candidate
                break
        if not city and len(comma_fields) >= 2:
            second_field = comma_fields[1]
            if second_field and not _NON_CITY_FIELD.match(second_field):
                city = second_field
    if city:
        city = re.sub(r"\s+[a-z]{2}\s+\d{5}.*$", "", city, flags=re.IGNORECASE).strip()

    first_field_tokens = re.sub(r"[,./;:()\-]+", " ", comma_fields[0]).upper().split() if comma_fields else []
    street_tokens = [
        t for t in first_field_tokens
        if t != house_number and t not in _DIRECTIONAL_CANONICAL
    ]
    street = "".join(street_tokens)

    return (house_number, city, zipcode, directionals, street)


def _parsed_components_match(
    parsed_a: tuple[str, str, str, set[str], str],
    parsed_b: tuple[str, str, str, set[str], str],
) -> bool:
    house_a, city_a, zip_a, dirs_a, street_a = parsed_a
    house_b, city_b, zip_b, dirs_b, street_b = parsed_b

    if not house_a or not house_b:
        return False
    if house_a != house_b:
        return False
    if not city_a or not city_b:
        return False
    if city_a != city_b:
        return False
    if zip_a and zip_b and zip_a != zip_b:
        return False
    if dirs_a and dirs_b and dirs_a != dirs_b:
        return False
    if street_a and street_b:
        if street_a not in street_b and street_b not in street_a:
            long_route = bool(re.search(r"HIGHWAY|INTERSTATE|ROUTE|HWY", street_a + street_b))
            short_route = bool(
                re.match(r"^(?:CA|US|SR|RT)\d+\w*$", street_a)
                or re.match(r"^(?:CA|US|SR|RT)\d+\w*$", street_b)
            )
            if long_route or short_route:
                nums_a = set(re.findall(r"\d+", street_a))
                nums_b = set(re.findall(r"\d+", street_b))
                if not (nums_a and nums_b and nums_a & nums_b):
                    return False
            else:
                return False
    return True


def _addresses_match_fallback(addr_a: str, addr_b: str) -> bool:
    if not addr_a or not addr_b:
        return False

    return _parsed_components_match(
        _parse_address_components(addr_a),
        _parse_address_components(addr_b),
    )


def _city_present_in_commaless(city: str, raw: str) -> bool:
    if not city or not raw:
        return False
    normalized_city = re.sub(r"[,./;:()]+", " ", city).upper()
    normalized_city = re.sub(r"\s+", " ", normalized_city).strip()
    normalized_raw = re.sub(r"[,./;:()]+", " ", raw).upper()
    normalized_raw = re.sub(r"\s+", " ", normalized_raw).strip()
    return f" {normalized_city} " in f" {normalized_raw} "


def _addresses_match_commaless(addr_a: str, addr_b: str) -> bool:
    if not addr_a or not addr_b:
        return False

    house_a, city_a, zip_a, dirs_a, street_a = _parse_address_components(addr_a)
    house_b, city_b, zip_b, dirs_b, street_b = _parse_address_components(addr_b)

    if city_a and city_b:
        return False

    if city_a and not city_b:
        if not _city_present_in_commaless(city_a, addr_b):
            return False
    elif city_b and not city_a:
        if not _city_present_in_commaless(city_b, addr_a):
            return False
    elif not (zip_a and zip_b and zip_a == zip_b):
        return False

    shared_city = city_a or city_b or "commaless"
    return _parsed_components_match(
        (house_a, shared_city, zip_a, dirs_a, street_a),
        (house_b, shared_city, zip_b, dirs_b, street_b),
    )


def _addresses_match_zip_anchored(addr_a: str, addr_b: str) -> bool:
    if not addr_a or not addr_b:
        return False

    house_a, _, zip_a, dirs_a, street_a = _parse_address_components(addr_a)
    house_b, _, zip_b, dirs_b, street_b = _parse_address_components(addr_b)

    if not (zip_a and zip_b and zip_a == zip_b):
        return False

    shared_city = "zipanchor"
    return _parsed_components_match(
        (house_a, shared_city, zip_a, dirs_a, street_a),
        (house_b, shared_city, zip_b, dirs_b, street_b),
    )


def _is_billable_charge(charge: _ChargeRow) -> bool:
    if charge.invoiced_amount <= 0:
        return False
    if (charge.match_status or "").strip().casefold() == "excluded":
        return False
    charge_type = (charge.charge_type or "").strip().casefold()
    return charge_type not in {"adjustment", "credit", "reversal", "nrc"}


def _is_reviewable_charge(charge: _ChargeRow) -> bool:
    if (charge.match_status or "").strip().casefold() == "excluded":
        return False
    if charge.invoiced_amount <= 0:
        return False
    charge_type = (charge.charge_type or "").strip().casefold()
    return charge_type not in {"adjustment", "credit", "reversal", "nrc"}


def _format_invoice_amount(amount: Decimal) -> str:
    text = format(amount, "f")
    if "." not in text:
        return f"${text}.00"
    integer, fraction = text.split(".", 1)
    fraction = fraction.rstrip("0")
    return f"${integer}.{fraction.ljust(2, '0')}"


def _format_billing_period_date(value: Any) -> str:
    if value is None or value == "":
        return "unknown"
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _ensure_invoice_exists(session: Session, invoice_id: str) -> dict[str, Any]:
    """Verify invoice exists in LLM_INVOICE_EXTRACT and return header data."""
    rows = session.sql(
        "SELECT invoice_extract_id, invoice_id, vendor_name, total_amount, "
        "  billing_period_start, billing_period_end, invoice_date "
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT WHERE invoice_id = ? "
        "ORDER BY COALESCE(updated_at, ingested_at) DESC, invoice_extract_id DESC LIMIT 1",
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
        "  billing_period_start, billing_period_end, ship_to_location "
        "FROM SA_INVOICE_CHARGE WHERE invoice_id = ? "
        "ORDER BY billing_period_start NULLS LAST, billing_period_end NULLS LAST, "
        "  service_id NULLS LAST, circuit_id NULLS LAST, charge_id",
        params=[invoice_id],
    ).collect()
    charges: list[_ChargeRow] = []
    for row in rows:
        circuit_id = _normalize_circuit_id(_row_get(row, "CIRCUIT_ID"))
        charges.append(
            _ChargeRow(
                charge_id=str(_row_get(row, "CHARGE_ID")),
                invoice_id=str(_row_get(row, "INVOICE_ID")),
                so_id=_row_get(row, "SO_ID"),
                service_id=_row_get(row, "SERVICE_ID"),
                circuit_id=circuit_id,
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
                ship_to_location=_row_get_optional(row, "SHIP_TO_LOCATION"),
            )
        )
    return _net_reversal_credits(charges)


def _charge_service_month_key(charge: _ChargeRow) -> tuple[str, int, int] | None:
    if not charge.circuit_id:
        return None
    charge_type = (charge.charge_type or "").strip().casefold()
    if charge_type and charge_type not in {"mrc", "adjustment", "credit", "reversal"}:
        return None
    start = _parse_period_date(charge.billing_period_start)
    end = _parse_period_date(charge.billing_period_end)
    if not start or not end or start > end:
        return None
    circuit_id = _normalize_circuit_id(charge.circuit_id)
    return (circuit_id, start.year, start.month) if circuit_id else None


def _net_reversal_credits(charges: list[_ChargeRow]) -> list[_ChargeRow]:
    credits: dict[tuple[str, int, int], Decimal] = {}
    for charge in charges:
        if charge.invoiced_amount >= 0:
            continue
        key = _charge_service_month_key(charge)
        if key:
            credits[key] = credits.get(key, Decimal("0")) + abs(charge.invoiced_amount)

    if not credits:
        return charges

    netted: list[_ChargeRow] = []
    for charge in charges:
        key = _charge_service_month_key(charge)
        remaining_credit = credits.get(key, Decimal("0")) if key else Decimal("0")
        if key and charge.invoiced_amount > 0 and remaining_credit > 0:
            applied = min(charge.invoiced_amount, remaining_credit)
            amount = charge.invoiced_amount - applied
            credits[key] = remaining_credit - applied
            delta_pct = charge.delta_pct
            if charge.contracted_amount not in (None, Decimal("0")):
                delta_pct = (
                    (amount - charge.contracted_amount)
                    / charge.contracted_amount
                    * Decimal("100")
                )
            charge = replace(
                charge,
                invoiced_amount=amount,
                delta_pct=delta_pct,
            )
        netted.append(charge)
    return netted


def _severity_for_price_variance(delta_pct: Decimal) -> str:
    magnitude = abs(delta_pct)
    if magnitude > Decimal("50"):
        return _SEVERITY_CRITICAL
    if magnitude > Decimal("20"):
        return _SEVERITY_HIGH
    if magnitude > Decimal("10"):
        return _SEVERITY_MEDIUM
    return _SEVERITY_LOW


_PRODUCT_FAMILY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("MPLS", ("MPLS", "IP-VPN", "IPVPN")),
    ("ETHERNET", ("EVPL", "METRO-E", "METRO E", "ETHERNET", "E-LINE", "ELINE")),
    ("INTERNET", ("DEDICATED INTERNET", "INTERNET ACCESS", "DIA", "INTERNET", "BROADBAND")),
    ("VOICE", ("SIP", "PRI", "POTS", "VOICE")),
    ("WIRELESS", ("LTE", "5G", "WIRELESS")),
)


def _infer_product_family(text: str | None) -> str | None:
    """Map a free-text service description or product type to a canonical product family."""
    if text is None:
        return None
    normalized = str(text).strip().upper()
    if not normalized:
        return None
    for family, keywords in _PRODUCT_FAMILY_KEYWORDS:
        if any(keyword in normalized for keyword in keywords):
            return family
    return None


def _check_price_variance_sof(
    session: Session,
    charges: list[_ChargeRow],
    vendor_name: str,
    target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Flag invoice charges whose amount is not a member of the SOF MRC set at
    the same ship-to location. A line qualifies for comparison when it carries
    a recognized product family and/or a non-null bandwidth; lines with neither
    signal (typical for fees, taxes, surcharges) are skipped.

    Candidate SOF rows are gathered at the ship-to location:
      - Family known -> filter SOF candidates by family.
      - Family unknown but bandwidth known -> candidates span every family at
        that location (bandwidth alone still identifies a real service).

    Bandwidth narrowing is applied whenever the line has a non-null bandwidth,
    independent of whether family is known: candidates whose SOF bandwidth
    equals line_bw are preferred. When bandwidth narrowing would produce an
    empty subset (mis-parsed or unusual bandwidth), the check falls back to
    the un-narrowed candidate set so a bandwidth quirk cannot cause a false
    flag."""
    billable = [c for c in charges if _is_billable_charge(c) and c.ship_to_location]
    if not billable:
        return []
    sof_rows = session.sql(
        "SELECT loc.RAW_ADDRESS, os.MRC, os.PRODUCT_TYPE, os.BANDWIDTH_MBPS "
        "FROM SA_ORDER_SERVICE os "
        "JOIN SA_SERVICE_ORDER so ON so.SO_ID = os.SO_ID "
        "JOIN SA_LOCATION loc ON loc.LOCATION_ID = os.LOCATION_A_ID "
        "WHERE so.PROVIDER = ? AND so.STATUS = 'active'",
        params=[vendor_name],
    ).collect()
    if not sof_rows:
        return []
    sof_records: list[tuple[str, str | None, Decimal, Decimal | None]] = []
    for row in sof_rows:
        addr = str(_row_get_optional(row, "RAW_ADDRESS") or "")
        mrc = _to_optional_decimal(_row_get_optional(row, "MRC"))
        if mrc is None or mrc == 0:
            continue
        family = _infer_product_family(_row_get_optional(row, "PRODUCT_TYPE"))
        bandwidth = _to_optional_decimal(_row_get_optional(row, "BANDWIDTH_MBPS"))
        sof_records.append((addr, family, mrc, bandwidth))
    if not sof_records:
        return []

    vendor_mrcs, _ = _load_vendor_mrcs_by_circuit_month(
        session, billable, vendor_name=vendor_name
    )

    out: list[_DetectedAnomaly] = []
    for charge in billable:
        ship_to = str(charge.ship_to_location or "").strip()
        if not ship_to:
            continue
        invoice_family = _infer_product_family(charge.description)
        line_bw = _to_optional_decimal(charge.invoiced_bandwidth_mbps)
        if invoice_family is None and line_bw is None:
            continue
        candidates: list[tuple[Decimal, Decimal | None]] = []
        for sof_addr, sof_family, sof_mrc, sof_bw in sof_records:
            if invoice_family is not None and sof_family != invoice_family:
                continue
            if not sof_addr:
                continue
            if sof_addr.strip() != ship_to and not _addresses_match_fallback(sof_addr, ship_to):
                continue
            candidates.append((sof_mrc, sof_bw))
        if not candidates:
            continue
        if line_bw is not None:
            narrowed = [mrc for (mrc, bw) in candidates if bw is not None and bw == line_bw]
            candidate_mrcs = set(narrowed) if narrowed else {mrc for (mrc, _) in candidates}
        else:
            candidate_mrcs = {mrc for (mrc, _) in candidates}
        if charge.invoiced_amount in candidate_mrcs:
            continue
        nearest_mrc = min(candidate_mrcs, key=lambda m: abs(charge.invoiced_amount - m))
        expected_mrc = nearest_mrc
        vendor_mrc: Decimal | None = None
        canonical_charge_id = _normalize_circuit_id(charge.circuit_id)
        invoice_month = _snapshot_month_key(target_snapshot)
        if canonical_charge_id is not None and invoice_month is not None:
            vendor_mrc = vendor_mrcs.get((canonical_charge_id, invoice_month))
        if (
            len(candidate_mrcs) > 1
            and vendor_mrc is not None
            and vendor_mrc in candidate_mrcs
        ):
            expected_mrc = vendor_mrc
        delta_pct = (charge.invoiced_amount - expected_mrc) / expected_mrc * Decimal("100")
        sorted_mrcs = sorted(candidate_mrcs)
        mrcs_str = ", ".join(f"${m}" for m in sorted_mrcs)
        family_tag = invoice_family if invoice_family else "unknown family"
        bw_tag = f", {line_bw}Mbps" if line_bw is not None else ""
        out.append(
            _DetectedAnomaly(
                anomaly_type="PRICE_VARIANCE_SOF",
                severity=_severity_for_price_variance(delta_pct),
                description=(
                    f"Circuit {charge.circuit_id or '(unknown)'}: SOF price variance at {ship_to}: "
                    f"invoiced ${charge.invoiced_amount} not in SOF MRCs [{mrcs_str}] "
                    f"({family_tag}{bw_tag}, expected ${expected_mrc}, delta {delta_pct:.1f}%)"
                ),
                invoice_amount=charge.invoiced_amount,
                expected_amount=expected_mrc,
                delta_pct=delta_pct,
                detection_method=_DETECTION_RULE,
                so_id=charge.so_id,
                source_charge_id=charge.charge_id,
                circuit_id=charge.circuit_id,
            )
        )
    return out


def _check_price_variance(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for charge in charges:
        if not _is_billable_charge(charge):
            continue
        if charge.contracted_amount is None or charge.contracted_amount == 0:
            continue
        if charge.invoiced_amount == charge.contracted_amount:
            continue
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
                circuit_id=charge.circuit_id,
            )
        )
    return out


def _check_phantom_billing(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for charge in charges:
        if not _is_billable_charge(charge):
            continue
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


def _check_disconnected_billing(
    session: Session, charges: list[_ChargeRow], target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Flag charges where the circuit exists in inventory but is not Active."""
    relevant_circuits = [
        _normalize_circuit_id(str(c.circuit_id)) for c in charges
        if c.circuit_id and _is_billable_charge(c) and (c.match_status or "").lower() != "unmatched"
    ]
    relevant_circuits = [circuit for circuit in relevant_circuits if circuit is not None]
    if not relevant_circuits:
        return []

    status_cache: dict[tuple[str, str | None], str | None] = {}
    placeholders = ", ".join(["?"] * len(relevant_circuits))
    qualify_clause = (
        " QUALIFY ROW_NUMBER() OVER "
        "(PARTITION BY REGEXP_REPLACE(UPPER(CIRCUIT_ID), '[^0-9A-Z]', '') "
        ", DATE_TRUNC('MONTH', SNAPSHOT_DATE) ORDER BY SNAPSHOT_DATE DESC) = 1"
    )
    query_params = relevant_circuits
    rows = session.sql(
        f"SELECT CIRCUIT_ID, STATUS, SNAPSHOT_DATE FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        f"WHERE REGEXP_REPLACE(UPPER(CIRCUIT_ID), '[^0-9A-Z]', '') IN "
        f"({placeholders}){qualify_clause}",
        params=query_params,
    ).collect()
    for row in rows:
        cid = _normalize_circuit_id(str(_row_get(row, "CIRCUIT_ID")))
        if cid is None:
            continue
        status_cache[(cid, _snapshot_month_key(_row_get(row, "SNAPSHOT_DATE")))] = _row_get(
            row, "STATUS"
        )

    out: list[_DetectedAnomaly] = []
    for charge in charges:
        if not charge.circuit_id or not _is_billable_charge(charge):
            continue
        if (charge.match_status or "").lower() == "unmatched":
            continue
        circuit = _normalize_circuit_id(charge.circuit_id)
        if circuit is None:
            continue
        month_key = _snapshot_month_key(target_snapshot)
        status = status_cache.get((circuit, month_key)) if month_key is not None else None
        status_text = str(status or "").strip()
        if not status_text or status_text.casefold() == "active":
            continue
        out.append(
            _DetectedAnomaly(
                anomaly_type="DISCONNECTED_BILLING",
                severity=_SEVERITY_HIGH,
                description=(
                    f"Circuit {circuit}: billed ${charge.invoiced_amount} but "
                    f"inventory shows status '{status_text}' (not Active)"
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


def _check_missing_billing(
    session: Session, invoice_id: str, charges: list[_ChargeRow], vendor_name: str,
    target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Find active circuits in SERVICE_INVENTORY for this vendor not billed on invoice."""
    billed_circuits = {
        circuit
        for c in charges
        if c.circuit_id
        and _is_billable_charge(c)
        for circuit in [_normalize_circuit_id(c.circuit_id)]
        if circuit is not None
    }
    query = (
        "SELECT CIRCUIT_ID, MRC, SERVICE_SUMMARY, SERVICE_SPEED_MBPS, STATUS, SNAPSHOT_DATE "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        "WHERE VENDOR = ?"
    )
    params = [vendor_name]
    if target_snapshot is not None:
        query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
        params.append(target_snapshot)
    rows_raw = session.sql(query, params=params).collect()
    out: list[_DetectedAnomaly] = []
    for row in _latest_inventory_rows_by_circuit(rows_raw):
        if str(_row_get(row, "STATUS") or "").strip().casefold() != "active":
            continue
        circuit = _normalize_circuit_id(str(_row_get(row, "CIRCUIT_ID")))
        if circuit is None:
            continue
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


def _check_bandwidth_mismatch(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    out: list[_DetectedAnomaly] = []
    for charge in charges:
        if not _is_billable_charge(charge):
            continue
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


def _snapshot_month_key(value: Any) -> str | None:
    parsed = _parse_period_date(value)
    return parsed.replace(day=1).isoformat() if parsed else None


def _billing_periods_overlap(left: _ChargeRow, right: _ChargeRow) -> bool:
    left_start = _parse_period_date(left.billing_period_start)
    left_end = _parse_period_date(left.billing_period_end)
    right_start = _parse_period_date(right.billing_period_start)
    right_end = _parse_period_date(right.billing_period_end)
    if not left_start or not left_end or not right_start or not right_end:
        return True
    if left_start > left_end or right_start > right_end:
        return True
    return left_start <= right_end and right_start <= left_end


def _check_duplicate_circuit_on_invoice(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    """Flag repeated circuits only when billing periods overlap or are ambiguous."""
    buckets: dict[str, list[_ChargeRow]] = {}
    for charge in charges:
        if not _is_billable_charge(charge):
            continue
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
            if not any(_billing_periods_overlap(charge, prior) for prior in group[: occurrence - 1]):
                continue
            out.append(
                _DetectedAnomaly(
                    anomaly_type="duplicate_circuit_on_invoice",
                    severity=_SEVERITY_CRITICAL,
                    description=(
                        f"circuit_id={circuit_id}; total_occurrences={total_occurrences}; "
                        f"occurrence={occurrence}; charge_amounts=[{amount_details}]; "
                        f"billing_period_start={_format_billing_period_date(charge.billing_period_start)}; "
                        f"billing_period_end={_format_billing_period_date(charge.billing_period_end)}"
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
    category_cache: dict[tuple[str, str | None], str | None] = {}
    for charge in charges:
        if (
            not charge.circuit_id
            or not _is_billable_charge(charge)
            or (charge.match_status or "").lower() == "unmatched"
        ):
            continue
        invoice_category = _extract_category_from_description(charge.description)
        if not invoice_category:
            continue
        circuit = _normalize_circuit_id(charge.circuit_id)
        if circuit is None:
            continue
        cache_key = (circuit, _snapshot_month_key(target_snapshot))
        if cache_key not in category_cache:
            ic_query = (
                "SELECT SERVICE_CATEGORY, STATUS FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
                "WHERE REGEXP_REPLACE(UPPER(CIRCUIT_ID), '[^0-9A-Z]', '') = ?"
            )
            ic_params: list[Any] = [circuit]
            if target_snapshot is not None:
                ic_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
                ic_params.append(target_snapshot)
            ic_query += " ORDER BY SNAPSHOT_DATE DESC LIMIT 1"
            ic_rows = session.sql(ic_query, params=ic_params).collect()
            if not ic_rows:
                category_cache[cache_key] = None
            elif str(_row_get(ic_rows[0], "STATUS") or "").strip().casefold() != "active":
                category_cache[cache_key] = None
            else:
                category_cache[cache_key] = str(_row_get(ic_rows[0], "SERVICE_CATEGORY"))
        inventory_category = category_cache[cache_key]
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


def _check_unknown_credit(charges: list[_ChargeRow]) -> list[_DetectedAnomaly]:
    """Flag credit lines (negative amounts) that don't have a known credit source."""
    out: list[_DetectedAnomaly] = []
    for charge in charges:
        if charge.invoiced_amount >= 0:
            continue
        desc_lower = (charge.description or "").lower()
        if any(kw in desc_lower for kw in _CREDIT_KEYWORDS):
            continue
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


def _check_uncontracted_service(
    session: Session, vendor_name: str, target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Flag circuits in vendor inventory that have no matching SA_ORDER_SERVICE entry by location+MRC."""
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

    sof_signatures: set[tuple[str, Decimal]] = set()
    sof_parsed_by_mrc: list[tuple[tuple[str, str, str, set[str], str], Decimal]] = []
    sof_raw_by_mrc: list[tuple[str, Decimal]] = []
    for row in sof_rows:
        raw = str(_row_get(row, "RAW_ADDRESS") or "")
        loc = raw.strip().lower()[:30]
        mrc = _to_decimal(_row_get(row, "MRC") or "0")
        sof_signatures.add((loc, mrc))
        sof_parsed_by_mrc.append((_parse_address_components(raw), mrc))
        sof_raw_by_mrc.append((raw, mrc))

    uc_query = (
        "SELECT CIRCUIT_ID, A_LOCATION_ADDRESS, MRC, SERVICE_SUMMARY, STATUS, SNAPSHOT_DATE "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        "WHERE VENDOR = ?"
    )
    uc_params = [vendor_name]
    if target_snapshot is not None:
        uc_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
        uc_params.append(target_snapshot)
    inv_rows = session.sql(uc_query, params=uc_params).collect()

    out: list[_DetectedAnomaly] = []
    for row in _latest_inventory_rows_by_circuit(inv_rows):
        if str(_row_get(row, "STATUS") or "").strip().casefold() != "active":
            continue
        loc = (str(_row_get(row, "A_LOCATION_ADDRESS") or "")).strip().lower()[:30]
        mrc = _to_decimal(_row_get(row, "MRC") or "0")
        if (loc, mrc) in sof_signatures:
            continue
        inv_raw = str(_row_get(row, "A_LOCATION_ADDRESS") or "")
        inv_parsed = _parse_address_components(inv_raw)
        if any(
            mrc == sof_mrc and _parsed_components_match(inv_parsed, sof_components)
            for sof_components, sof_mrc in sof_parsed_by_mrc
        ):
            continue
        if any(
            mrc == sof_mrc and _addresses_match_commaless(inv_raw, sof_raw)
            for sof_raw, sof_mrc in sof_raw_by_mrc
        ):
            continue
        if any(
            mrc == sof_mrc and _addresses_match_zip_anchored(inv_raw, sof_raw)
            for sof_raw, sof_mrc in sof_raw_by_mrc
        ):
            continue
        circuit_id = _normalize_circuit_id(str(_row_get(row, "CIRCUIT_ID")))
        if circuit_id is None:
            continue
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


def _check_missing_contracted_charge(
    session: Session, charges: list[_ChargeRow], vendor_name: str,
    target_snapshot: Any = None,
) -> list[_DetectedAnomaly]:
    """Flag SA_ORDER_SERVICE entries with MRC > 0 that are not billed on this invoice."""
    billed_circuits = {
        circuit
        for c in charges
        if c.circuit_id
        and _is_billable_charge(c)
        for circuit in [_normalize_circuit_id(c.circuit_id)]
        if circuit is not None
    }

    sof_rows = session.sql(
        "SELECT os.SERVICE_SEQUENCE, so.SO_ID, os.PRODUCT_TYPE, os.MRC, "
        "  loc.RAW_ADDRESS, os.BANDWIDTH_MBPS "
        "FROM SA_ORDER_SERVICE os "
        "JOIN SA_SERVICE_ORDER so ON so.SO_ID = os.SO_ID "
        "JOIN SA_LOCATION loc ON loc.LOCATION_ID = os.LOCATION_A_ID "
        "WHERE so.PROVIDER = ? AND so.STATUS = 'active' AND os.MRC > 0",
        params=[vendor_name],
    ).collect()

    mc_query = (
        "SELECT CIRCUIT_ID, A_LOCATION_ADDRESS, STATUS, SNAPSHOT_DATE "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        "WHERE VENDOR = ?"
    )
    mc_params = [vendor_name]
    if target_snapshot is not None:
        mc_query += " AND DATE_TRUNC('MONTH', SNAPSHOT_DATE) = DATE_TRUNC('MONTH', TRY_TO_DATE(?))"
        mc_params.append(target_snapshot)
    all_inv_rows = session.sql(mc_query, params=mc_params).collect()

    inv_by_loc: dict[str, list[str]] = {}
    inv_raw_by_addr: dict[str, list[str]] = {}
    for inv_row in _latest_inventory_rows_by_circuit(all_inv_rows):
        if str(_row_get(inv_row, "STATUS") or "").strip().casefold() != "active":
            continue
        inv_addr_raw = str(_row_get(inv_row, "A_LOCATION_ADDRESS") or "")
        inv_loc = inv_addr_raw.strip().lower()[:20]
        circuit_id = _normalize_circuit_id(str(_row_get(inv_row, "CIRCUIT_ID")))
        if circuit_id is not None:
            inv_by_loc.setdefault(inv_loc, []).append(circuit_id)
            inv_raw_by_addr.setdefault(inv_addr_raw, []).append(circuit_id)

    inv_parsed_by_addr: dict[str, tuple[str, str, str, set[str], str]] = {
        addr: _parse_address_components(addr) for addr in inv_raw_by_addr
    }

    out: list[_DetectedAnomaly] = []
    for row in sof_rows:
        so_id = str(_row_get(row, "SO_ID"))
        seq = _row_get(row, "SERVICE_SEQUENCE")
        product = _row_get(row, "PRODUCT_TYPE") or ""
        mrc = _to_optional_decimal(_row_get(row, "MRC"))
        loc = _row_get(row, "RAW_ADDRESS") or ""
        bw = _row_get(row, "BANDWIDTH_MBPS")
        bw_str = f"{bw}Mbps" if bw else ""

        loc_prefix = loc.strip().lower()[:20]
        matched_circuits: list[str] = []
        for inv_loc_key, inv_cids in inv_by_loc.items():
            if loc_prefix and (loc_prefix in inv_loc_key or inv_loc_key in loc_prefix):
                matched_circuits.extend(inv_cids)

        if not matched_circuits:
            loc_parsed = _parse_address_components(loc)
            for inv_addr, inv_cids in inv_raw_by_addr.items():
                if _parsed_components_match(loc_parsed, inv_parsed_by_addr[inv_addr]):
                    matched_circuits.extend(inv_cids)

        if not matched_circuits:
            for inv_addr, inv_cids in inv_raw_by_addr.items():
                if _addresses_match_commaless(loc, inv_addr):
                    matched_circuits.extend(inv_cids)

        if not matched_circuits:
            for inv_addr, inv_cids in inv_raw_by_addr.items():
                if _addresses_match_zip_anchored(loc, inv_addr):
                    matched_circuits.extend(inv_cids)

        if any(cid in billed_circuits for cid in matched_circuits):
            continue
        if matched_circuits:
            reconciliation = "in inventory but not billed on this invoice"
        else:
            reconciliation = "no inventory match after address normalization"
        out.append(
            _DetectedAnomaly(
                anomaly_type="MISSING_CONTRACTED_CHARGE",
                severity=_SEVERITY_MEDIUM,
                description=(
                    f"SO {so_id} seq {seq}: {product} {bw_str} ${mrc}/mo "
                    f"at {loc[:50]} -- {reconciliation}"
                ),
                invoice_amount=Decimal("0"),
                expected_amount=mrc,
                delta_pct=None,
                detection_method=_DETECTION_RULE,
                so_id=so_id,
            )
        )
    return out


def _fetch_inventory_excerpt(session: Session, circuit_id: str | None, target_snapshot: Any = None) -> str:
    if not circuit_id:
        return ""
    canonical_circuit_id = _normalize_circuit_id(circuit_id)
    if canonical_circuit_id is None:
        return ""
    fie_query = (
        "SELECT CIRCUIT_ID, MRC, SERVICE_SPEED_MBPS, SERVICE_TYPE, STATUS, AB_NUMBER "
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY "
        "WHERE REGEXP_REPLACE(UPPER(CIRCUIT_ID), '[^0-9A-Z]', '') = ?"
    )
    fie_params: list[Any] = [canonical_circuit_id]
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


def _with_prompt_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        **payload,
        "prompt_version": _PROMPT_VERSION,
        "prompt_hash": _PROMPT_HASH,
        "model_id": _CORTEX_MODEL,
    }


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
        return _with_prompt_metadata({
            "legitimate": False,
            "reasoning": "no cortex response",
            "severity": _SEVERITY_MEDIUM,
        })
    raw = str(_row_get(rows[0], "RESPONSE")).strip()
    if raw.startswith("```"):
        raw = raw[3:]
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.rsplit("```", 1)[0]
    try:
        parsed = json.loads(raw.strip())
    except json.JSONDecodeError:
        return _with_prompt_metadata({
            "legitimate": False,
            "reasoning": f"unparseable cortex response: {raw[:200]}",
            "severity": _SEVERITY_MEDIUM,
        })
    if not isinstance(parsed, dict):
        return _with_prompt_metadata({
            "legitimate": False,
            "reasoning": f"cortex returned non-dict JSON: {str(parsed)[:200]}",
            "severity": _SEVERITY_MEDIUM,
        })
    return _with_prompt_metadata(parsed)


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
        contract_excerpt = _fetch_inventory_excerpt(
            session,
            charge.circuit_id,
            target_snapshot=target_snapshot,
        )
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
                circuit_id=charge.circuit_id,
            )
        )
    return out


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


def _money_string(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _summary_key(anomaly: _DetectedAnomaly) -> tuple[str, str | None, str | None, str]:
    if anomaly.source_charge_id:
        return ("source_charge", anomaly.source_charge_id, None, "")
    return (
        anomaly.anomaly_type,
        anomaly.source_charge_id,
        anomaly.so_id,
        anomaly.description,
    )


def _unique_review_cases(anomalies: list[_DetectedAnomaly]) -> list[_DetectedAnomaly]:
    seen: set[tuple[str, str | None, str | None, str]] = set()
    unique: list[_DetectedAnomaly] = []
    for anomaly in anomalies:
        key = _summary_key(anomaly)
        if key in seen:
            continue
        seen.add(key)
        unique.append(anomaly)
    return unique


_PRICE_VARIANCE_TYPES = frozenset({"PRICE_VARIANCE", "PRICE_VARIANCE_SOF"})


def _financial_exposure(anomaly: _DetectedAnomaly) -> tuple[Decimal, Decimal]:
    """Return (overcharge, underbilling) exposure without double-counting direction."""
    zero = Decimal("0")
    if anomaly.anomaly_type in _PRICE_VARIANCE_TYPES:
        if anomaly.invoice_amount is None or anomaly.expected_amount is None:
            return zero, zero
        delta = anomaly.invoice_amount - anomaly.expected_amount
        return max(delta, zero), max(-delta, zero)
    if anomaly.anomaly_type in {
        "PHANTOM_BILLING",
        "DISCONNECTED_BILLING",
        "duplicate_circuit_on_invoice",
    }:
        return max(anomaly.invoice_amount or zero, zero), zero
    if anomaly.anomaly_type in {"MISSING_BILLING", "MISSING_CONTRACTED_CHARGE"}:
        return zero, max(anomaly.expected_amount or zero, zero)
    return zero, zero


def _financial_impact(anomaly: _DetectedAnomaly) -> Decimal:
    """Return only positive overcharge exposure for compatibility with older callers."""
    return _financial_exposure(anomaly)[0]


def _price_variance_dedup_circuits(anomalies: list[_DetectedAnomaly]) -> set[str]:
    """Circuits flagged by both price-variance rules.

    A circuit that trips PRICE_VARIANCE (vendor MRC) and PRICE_VARIANCE_SOF
    (SOF MRC) is the same invoiced dollars measured against two references, so
    its exposure must be collapsed into one case rather than summed twice.
    """
    types_by_circuit: dict[str, set[str]] = {}
    for anomaly in anomalies:
        if anomaly.anomaly_type not in _PRICE_VARIANCE_TYPES:
            continue
        canonical_circuit = _normalize_circuit_id(anomaly.circuit_id)
        if canonical_circuit is None:
            continue
        types_by_circuit.setdefault(canonical_circuit, set()).add(anomaly.anomaly_type)
    return {
        circuit
        for circuit, types in types_by_circuit.items()
        if _PRICE_VARIANCE_TYPES <= types
    }


def _exposure_key(
    anomaly: _DetectedAnomaly, dedup_circuits: set[str]
) -> tuple[str, str | None, str | None, str]:
    if anomaly.anomaly_type in _PRICE_VARIANCE_TYPES:
        canonical_circuit = _normalize_circuit_id(anomaly.circuit_id)
        if canonical_circuit in dedup_circuits:
            return ("price_variance_circuit", canonical_circuit, None, "")
    return _summary_key(anomaly)


def _review_case_exposures(
    anomalies: list[_DetectedAnomaly],
) -> dict[tuple[str, str | None, str | None, str], tuple[Decimal, Decimal]]:
    dedup_circuits = _price_variance_dedup_circuits(anomalies)
    exposures: dict[tuple[str, str | None, str | None, str], tuple[Decimal, Decimal]] = {}
    for anomaly in anomalies:
        key = _exposure_key(anomaly, dedup_circuits)
        overcharge, underbilling = _financial_exposure(anomaly)
        previous_overcharge, previous_underbilling = exposures.get(key, (Decimal("0"), Decimal("0")))
        exposures[key] = (
            max(previous_overcharge, overcharge),
            max(previous_underbilling, underbilling),
        )
    return exposures


def _build_finance_summary(
    invoice_id: str,
    invoice_total: Decimal,
    charges: list[_ChargeRow],
    anomalies: list[_DetectedAnomaly],
) -> dict[str, Any]:
    case_exposures = _review_case_exposures(anomalies)
    impact = sum((exposure[0] for exposure in case_exposures.values()), Decimal("0"))
    underbilling = sum((exposure[1] for exposure in case_exposures.values()), Decimal("0"))
    line_count = sum(1 for charge in charges if _is_reviewable_charge(charge))
    case_count = len(case_exposures)
    reduction_count = max(line_count - case_count, 0)
    reduction_percent = (
        (Decimal(reduction_count) * Decimal("100") / Decimal(line_count)).quantize(Decimal("0.01"))
        if line_count
        else Decimal("0.00")
    )
    charge_word = "charge" if line_count == 1 else "charges"
    exception_word = "exception" if case_count == 1 else "exceptions"
    attention_verb = "requires" if case_count == 1 else "require"
    return {
        "invoice_id": invoice_id,
        "currency": "USD",
        "invoice_total": _money_string(invoice_total),
        "line_items_analyzed": line_count,
        "anomalies_detected": case_count,
        "potential_financial_impact": _money_string(impact),
        "potential_underbilling": _money_string(underbilling),
        "review_population_before": line_count,
        "review_population_after": case_count,
        "review_population_reduction_count": reduction_count,
        "review_population_reduction_percent": str(reduction_percent),
        "review_population_reduction_statement": (
            f"Instead of asking Finance to review {line_count} {charge_word}, "
            f"we've reduced the review population to {case_count} {exception_word} "
            f"that actually {attention_verb} attention."
        ),
    }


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
        "? AS detection_method, TRY_PARSE_JSON(?) AS cortex_reasoning, ? AS status, "
        "? AS circuit_id) AS source "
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
        "target.charge_id = source.charge_id, target.circuit_id = source.circuit_id, "
        "target.anomaly_type = source.anomaly_type, "
        "target.severity = source.severity, target.description = source.description, "
        "target.invoice_amount = source.invoice_amount, target.expected_amount = source.expected_amount, "
        "target.delta_pct = source.delta_pct, target.detection_method = source.detection_method, "
        "target.cortex_reasoning = source.cortex_reasoning, target.updated_at = CURRENT_TIMESTAMP() "
        "WHEN NOT MATCHED THEN INSERT ("
        "anomaly_id, invoice_id, so_id, contract_id, charge_id, anomaly_type, severity, description, "
        "invoice_amount, expected_amount, delta_pct, detection_method, cortex_reasoning, status, circuit_id"
        ") VALUES (source.anomaly_id, source.invoice_id, source.so_id, source.contract_id, "
        "source.charge_id, source.anomaly_type, source.severity, source.description, "
        "source.invoice_amount, source.expected_amount, source.delta_pct, source.detection_method, "
        "source.cortex_reasoning, source.status, source.circuit_id)",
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
            anomaly.circuit_id,
        ],
    ).collect()


def handler(session: Session, invoice_id: str) -> str:
    started = time.perf_counter()
    _log("detect_anomalies.start", invoice_id=invoice_id, phase="begin")

    invoice = _ensure_invoice_exists(session, invoice_id)
    vendor_name = invoice.get("vendor_name")
    invoice_date = invoice.get("invoice_date")
    target_snapshot = None
    if invoice_date:
        ts_rows = session.sql(
            "SELECT DATE_TRUNC('MONTH', TRY_TO_DATE(?)) AS TS",
            params=[str(invoice_date)],
        ).collect()
        if ts_rows:
            target_snapshot = _row_get(ts_rows[0], "TS")
    snapshot_rules_enabled = target_snapshot is not None
    _log(
        "detect_anomalies.snapshot",
        invoice_id=invoice_id,
        invoice_date=invoice_date,
        target_snapshot=target_snapshot,
        snapshot_rules_enabled=snapshot_rules_enabled,
    )
    if not vendor_name:
        raise ValueError(
            f"invoice_id={invoice_id} has no vendor_name in LLM_INVOICE_EXTRACT; "
            "cannot run vendor-scoped anomaly rules"
        )

    charges = _fetch_charges(session, invoice_id)
    charges_by_id = {c.charge_id: c for c in charges}

    rule_anomalies: list[_DetectedAnomaly] = []

    rule_anomalies.extend(_check_price_variance(charges))
    rule_anomalies.extend(_check_phantom_billing(charges))
    rule_anomalies.extend(_check_bandwidth_mismatch(charges))
    rule_anomalies.extend(_check_duplicate_circuit_on_invoice(charges))
    rule_anomalies.extend(_check_unknown_credit(charges))

    if snapshot_rules_enabled:
        rule_anomalies.extend(_check_price_variance_sof(
            session, charges, vendor_name, target_snapshot=target_snapshot,
        ))
        rule_anomalies.extend(_check_disconnected_billing(
            session, charges, target_snapshot=target_snapshot,
        ))
        rule_anomalies.extend(_check_missing_billing(
            session, invoice_id, charges, vendor_name,
            target_snapshot=target_snapshot,
        ))
        rule_anomalies.extend(_check_incorrect_mapping(
            session, charges, target_snapshot=target_snapshot,
        ))
        rule_anomalies.extend(_check_uncontracted_service(
            session, vendor_name, target_snapshot=target_snapshot,
        ))
        rule_anomalies.extend(_check_missing_contracted_charge(
            session, charges, vendor_name, target_snapshot=target_snapshot,
        ))
    else:
        _log(
            "detect_anomalies.snapshot_rules_skipped",
            invoice_id=invoice_id,
            reason="invoice_date_missing",
        )

    if snapshot_rules_enabled:
        price_variances = [a for a in rule_anomalies if a.anomaly_type == "PRICE_VARIANCE"]
        price_variances.sort(key=lambda a: abs(a.delta_pct or Decimal("0")), reverse=True)
        llm_anomalies = _llm_review_price_variances(
            session, price_variances[:10], charges_by_id,
            target_snapshot=target_snapshot,
        )
    else:
        llm_anomalies = []
        _log(
            "detect_anomalies.llm_review_skipped",
            invoice_id=invoice_id,
            reason="invoice_date_missing",
        )
    all_anomalies = rule_anomalies + llm_anomalies

    counters = _RunCounters()
    written = 0
    invoice_total = invoice.get("total_amount") or Decimal("0")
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
    for anomaly in all_anomalies:
        _insert_anomaly(session, invoice_id, anomaly)
        counters.record(anomaly)
        written += 1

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
            "finance_summary": _build_finance_summary(
                invoice_id,
                invoice_total,
                charges,
                all_anomalies,
            ),
        }
    )
$$;
GRANT USAGE ON PROCEDURE sp_detect_anomalies(VARCHAR) TO ROLE {{ etl_role }};
