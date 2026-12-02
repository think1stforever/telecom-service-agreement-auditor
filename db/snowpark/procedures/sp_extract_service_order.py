from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from snowflake.snowpark import Session

_LOG = logging.getLogger("sa.sp_extract_service_order")

_PRICE_TOLERANCE = Decimal("0.01")

_CORTEX_MODEL = "snowflake-arctic"

_CORTEX_PROMPT = """You are extracting structured data from a telecom service order form.
Return ONLY valid JSON matching this exact schema - no prose, no markdown fences.
{
  "so_number": string,
  "provider": string,
  "customer": string,
  "order_type": string,
  "effective_date": "YYYY-MM-DD",
  "term_months": integer,
  "ethernet_mrc": number_or_null,
  "ethernet_nrc": number_or_null,
  "internet_mrc": number_or_null,
  "internet_nrc": number_or_null,
  "total_mrc": number,
  "total_nrc": number,
  "services": [{
    "service_sequence": integer,
    "service_family": "Ethernet"|"Internet",
    "product_type": string,
    "bandwidth_mbps": number,
    "mrc": number,
    "nrc": number,
    "service_level": string,
    "install_lead_time_days": integer_or_null,
    "location_a": {"raw_address": string},
    "location_z": {"raw_address": string_or_null},
    "handoff_a": string_or_null,
    "handoff_z": string_or_null,
    "ip_block": string_or_null,
    "source_page": integer,
    "confidence": {
      "so_number": 0.0-1.0,
      "mrc": 0.0-1.0,
      "nrc": 0.0-1.0,
      "bandwidth_mbps": 0.0-1.0,
      "service_level": 0.0-1.0,
      "location_a": 0.0-1.0,
      "location_z": 0.0-1.0
    }
  }]
}
Document text:
{raw_text}
"""


@dataclass(frozen=True)
class _ServicePayload:
    service_sequence: int
    service_family: str
    product_type: str | None
    bandwidth_mbps: float | None
    mrc: Decimal
    mrc_present: bool
    nrc: Decimal
    service_level: str | None
    install_lead_time_days: int | None
    handoff_a: str | None
    handoff_z: str | None
    ip_block: str | None
    source_page: int | None
    location_a_raw: str | None
    location_z_raw: str | None
    confidence: dict[str, float]


@dataclass(frozen=True)
class _ExtractionResult:
    so_id: str
    services_extracted: int
    validation_passed: bool
    validation_errors: list[str]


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


def _coerce_raw_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("text", json.dumps(value, default=str)))
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and "text" in parsed:
                    return str(parsed["text"])
            except json.JSONDecodeError:
                return value
        return value
    return str(value)


def _fetch_document(session: Session, document_id: str) -> dict[str, Any]:
    rows = session.sql(
        "SELECT document_id, provider, customer, raw_text "
        "FROM SA_DOCUMENT WHERE document_id = ?",
        params=[document_id],
    ).collect()
    if not rows:
        raise ValueError(f"document_id={document_id} not found in SA_DOCUMENT")
    row = rows[0]
    return {
        "document_id": _row_get(row, "DOCUMENT_ID"),
        "provider": _row_get(row, "PROVIDER"),
        "customer": _row_get(row, "CUSTOMER"),
        "raw_text": _coerce_raw_text(_row_get(row, "RAW_TEXT")),
    }


def _call_cortex(session: Session, raw_text: str) -> str:
    prompt = _CORTEX_PROMPT.replace("{raw_text}", raw_text)
    rows = session.sql(
        "SELECT SNOWFLAKE.CORTEX.COMPLETE(?, ?) AS RESPONSE",
        params=[_CORTEX_MODEL, prompt],
    ).collect()
    if not rows:
        raise RuntimeError("SNOWFLAKE.CORTEX.COMPLETE returned no rows")
    return str(_row_get(rows[0], "RESPONSE"))


def _parse_cortex_response(response: str) -> dict[str, Any]:
    cleaned = response.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned[3:]
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.rsplit("```", 1)[0]
    return json.loads(cleaned.strip())


def _build_service(raw: dict[str, Any]) -> _ServicePayload:
    location_a = raw.get("location_a") or {}
    location_z = raw.get("location_z") or {}
    raw_mrc = raw.get("mrc")
    return _ServicePayload(
        service_sequence=int(raw.get("service_sequence") or 0),
        service_family=str(raw.get("service_family") or ""),
        product_type=raw.get("product_type"),
        bandwidth_mbps=raw.get("bandwidth_mbps"),
        mrc=_to_decimal(raw_mrc),
        mrc_present=raw_mrc is not None and raw_mrc != "",
        nrc=_to_decimal(raw.get("nrc")),
        service_level=raw.get("service_level"),
        install_lead_time_days=raw.get("install_lead_time_days"),
        handoff_a=raw.get("handoff_a"),
        handoff_z=raw.get("handoff_z"),
        ip_block=raw.get("ip_block"),
        source_page=raw.get("source_page"),
        location_a_raw=location_a.get("raw_address") if isinstance(location_a, dict) else None,
        location_z_raw=location_z.get("raw_address") if isinstance(location_z, dict) else None,
        confidence=raw.get("confidence") or {},
    )


def _sum_for_family(services: list[_ServicePayload], family: str, attr: str) -> Decimal:
    return sum(
        (getattr(s, attr) for s in services if s.service_family.lower() == family),
        Decimal("0"),
    )


def _validate(extraction: dict[str, Any], services: list[_ServicePayload]) -> list[str]:
    errors: list[str] = []

    total_mrc = _to_decimal(extraction.get("total_mrc"))
    total_nrc = _to_decimal(extraction.get("total_nrc"))
    ethernet_mrc = _to_decimal(extraction.get("ethernet_mrc"))
    ethernet_nrc = _to_decimal(extraction.get("ethernet_nrc"))
    internet_mrc = _to_decimal(extraction.get("internet_mrc"))
    internet_nrc = _to_decimal(extraction.get("internet_nrc"))

    sum_mrc = sum((s.mrc for s in services), Decimal("0"))
    sum_nrc = sum((s.nrc for s in services), Decimal("0"))
    sum_eth_mrc = _sum_for_family(services, "ethernet", "mrc")
    sum_eth_nrc = _sum_for_family(services, "ethernet", "nrc")
    sum_int_mrc = _sum_for_family(services, "internet", "mrc")
    sum_int_nrc = _sum_for_family(services, "internet", "nrc")

    if abs(sum_mrc - total_mrc) > _PRICE_TOLERANCE:
        errors.append(f"total_mrc mismatch: sum(services.mrc)={sum_mrc} declared={total_mrc}")
    if abs(sum_nrc - total_nrc) > _PRICE_TOLERANCE:
        errors.append(f"total_nrc mismatch: sum(services.nrc)={sum_nrc} declared={total_nrc}")
    if abs(sum_eth_mrc - ethernet_mrc) > _PRICE_TOLERANCE:
        errors.append(f"ethernet_mrc mismatch: sum={sum_eth_mrc} declared={ethernet_mrc}")
    if abs(sum_eth_nrc - ethernet_nrc) > _PRICE_TOLERANCE:
        errors.append(f"ethernet_nrc mismatch: sum={sum_eth_nrc} declared={ethernet_nrc}")
    if abs(sum_int_mrc - internet_mrc) > _PRICE_TOLERANCE:
        errors.append(f"internet_mrc mismatch: sum={sum_int_mrc} declared={internet_mrc}")
    if abs(sum_int_nrc - internet_nrc) > _PRICE_TOLERANCE:
        errors.append(f"internet_nrc mismatch: sum={sum_int_nrc} declared={internet_nrc}")

    provider = extraction.get("provider")
    so_number = extraction.get("so_number")
    if not provider:
        errors.append("missing provider on parent SO")
    if not so_number:
        errors.append("missing so_number on parent SO")

    for idx, service in enumerate(services):
        prefix = f"service[{idx}]"
        if not service.product_type:
            errors.append(f"{prefix} missing product_type")
        if service.bandwidth_mbps in (None, 0):
            errors.append(f"{prefix} missing bandwidth_mbps")
        if not service.mrc_present:
            errors.append(f"{prefix} missing mrc")
        if not service.location_a_raw:
            errors.append(f"{prefix} missing location_a")
        if service.service_family.lower() == "ethernet" and not service.location_z_raw:
            errors.append(f"{prefix} ethernet service missing location_z")

    return errors


def _merge_location(session: Session, raw_address: str | None) -> str | None:
    if not raw_address:
        return None
    existing = session.sql(
        "SELECT location_id FROM SA_LOCATION WHERE raw_address = ?",
        params=[raw_address],
    ).collect()
    if existing:
        return str(_row_get(existing[0], "LOCATION_ID"))
    location_id = str(uuid.uuid4())
    session.sql(
        "INSERT INTO SA_LOCATION (location_id, raw_address) VALUES (?, ?)",
        params=[location_id, raw_address],
    ).collect()
    return location_id


def _insert_service_order(
    session: Session,
    *,
    so_id: str,
    document_id: str,
    extraction: dict[str, Any],
    validation_passed: bool,
) -> None:
    session.sql(
        "MERGE INTO SA_SERVICE_ORDER t "
        "USING (SELECT ? AS so_id) s ON t.so_id = s.so_id "
        "WHEN MATCHED THEN UPDATE SET "
        "  document_id = ?, provider = ?, customer = ?, order_type = ?, "
        "  effective_date = TRY_TO_DATE(?), term_months = ?, "
        "  ethernet_mrc = ?, ethernet_nrc = ?, internet_mrc = ?, internet_nrc = ?, "
        "  total_mrc = ?, total_nrc = ?, validation_passed = ?, "
        "  raw_extraction = PARSE_JSON(?), updated_at = CURRENT_TIMESTAMP() "
        "WHEN NOT MATCHED THEN INSERT ("
        "  so_id, document_id, provider, customer, order_type, effective_date, term_months, "
        "  ethernet_mrc, ethernet_nrc, internet_mrc, internet_nrc, total_mrc, total_nrc, "
        "  validation_passed, raw_extraction, created_at, updated_at"
        ") VALUES ("
        "  ?, ?, ?, ?, ?, TRY_TO_DATE(?), ?, ?, ?, ?, ?, ?, ?, ?, PARSE_JSON(?), "
        "  CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP())",
        params=[
            so_id,
            document_id,
            extraction.get("provider"),
            extraction.get("customer"),
            extraction.get("order_type"),
            extraction.get("effective_date"),
            extraction.get("term_months"),
            float(_to_decimal(extraction.get("ethernet_mrc"))),
            float(_to_decimal(extraction.get("ethernet_nrc"))),
            float(_to_decimal(extraction.get("internet_mrc"))),
            float(_to_decimal(extraction.get("internet_nrc"))),
            float(_to_decimal(extraction.get("total_mrc"))),
            float(_to_decimal(extraction.get("total_nrc"))),
            validation_passed,
            json.dumps(extraction, default=str),
            so_id,
            document_id,
            extraction.get("provider"),
            extraction.get("customer"),
            extraction.get("order_type"),
            extraction.get("effective_date"),
            extraction.get("term_months"),
            float(_to_decimal(extraction.get("ethernet_mrc"))),
            float(_to_decimal(extraction.get("ethernet_nrc"))),
            float(_to_decimal(extraction.get("internet_mrc"))),
            float(_to_decimal(extraction.get("internet_nrc"))),
            float(_to_decimal(extraction.get("total_mrc"))),
            float(_to_decimal(extraction.get("total_nrc"))),
            validation_passed,
            json.dumps(extraction, default=str),
        ],
    ).collect()


def _insert_order_service(
    session: Session,
    *,
    so_id: str,
    service: _ServicePayload,
    location_a_id: str | None,
    location_z_id: str | None,
) -> None:
    service_id = str(uuid.uuid4())
    session.sql(
        "INSERT INTO SA_ORDER_SERVICE ("
        "  service_id, so_id, service_sequence, service_family, product_type, bandwidth_mbps,"
        "  mrc, nrc, service_level, install_lead_time_days, handoff_a, handoff_z, ip_block,"
        "  source_page, confidence_scores, location_a_id, location_z_id"
        ") SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, PARSE_JSON(?), ?, ?",
        params=[
            service_id,
            so_id,
            service.service_sequence,
            service.service_family,
            service.product_type,
            service.bandwidth_mbps,
            float(service.mrc),
            float(service.nrc),
            service.service_level,
            service.install_lead_time_days,
            service.handoff_a,
            service.handoff_z,
            service.ip_block,
            service.source_page,
            json.dumps(service.confidence, default=str),
            location_a_id,
            location_z_id,
        ],
    ).collect()


def _update_document_status(
    session: Session,
    *,
    document_id: str,
    status: str,
    validation_errors: list[str],
) -> None:
    session.sql(
        "UPDATE SA_DOCUMENT SET extraction_status = ?, "
        "validation_errors = PARSE_JSON(?), extracted_at = CURRENT_TIMESTAMP() "
        "WHERE document_id = ?",
        params=[status, json.dumps(validation_errors), document_id],
    ).collect()


def handler(session: Session, document_id: str) -> str:
    started = time.perf_counter()
    _log("extract_service_order.start", document_id=document_id, phase="begin")

    document = _fetch_document(session, document_id)
    response = _call_cortex(session, document["raw_text"])
    extraction = _parse_cortex_response(response)

    if not extraction.get("provider") and document.get("provider"):
        extraction["provider"] = document["provider"]
    if not extraction.get("customer") and document.get("customer"):
        extraction["customer"] = document["customer"]

    raw_services = extraction.get("services") or []
    services = [_build_service(svc) for svc in raw_services]

    errors = _validate(extraction, services)
    validation_passed = not errors

    so_number = extraction.get("so_number") or f"UNKNOWN-{uuid.uuid4()}"
    so_id = str(so_number)

    _insert_service_order(
        session,
        so_id=so_id,
        document_id=document_id,
        extraction=extraction,
        validation_passed=validation_passed,
    )

    services_extracted = 0
    if validation_passed:
        session.sql(
            "DELETE FROM SA_ORDER_SERVICE WHERE so_id = ?",
            params=[so_id],
        ).collect()
        for service in services:
            location_a_id = _merge_location(session, service.location_a_raw)
            location_z_id = _merge_location(session, service.location_z_raw)
            _insert_order_service(
                session,
                so_id=so_id,
                service=service,
                location_a_id=location_a_id,
                location_z_id=location_z_id,
            )
            services_extracted += 1
        _update_document_status(
            session, document_id=document_id, status="validated", validation_errors=[]
        )
    else:
        _update_document_status(
            session, document_id=document_id, status="failed", validation_errors=errors
        )

    result = _ExtractionResult(
        so_id=so_id,
        services_extracted=services_extracted,
        validation_passed=validation_passed,
        validation_errors=errors,
    )

    _log(
        "extract_service_order.done",
        document_id=document_id,
        so_id=so_id,
        validation_passed=validation_passed,
        services_extracted=services_extracted,
        duration_ms=int((time.perf_counter() - started) * 1000),
        phase="end",
    )

    return json.dumps(
        {
            "so_id": result.so_id,
            "services_extracted": result.services_extracted,
            "validation_passed": result.validation_passed,
            "validation_errors": result.validation_errors,
        }
    )
