import json
import uuid
from typing import Optional

from src.shared import log_error, log_info


def _upsert_location(cursor, location: Optional[dict]) -> Optional[str]:
    if not location:
        return None

    raw_address = (location.get("raw_address") or "").strip()
    if not raw_address:
        return None

    location_id = str(uuid.uuid4())

    cursor.execute(
        """
        MERGE INTO SA_LOCATION t
        USING (SELECT %s AS raw_address) s ON t.raw_address = s.raw_address
        WHEN NOT MATCHED THEN INSERT
            (location_id, raw_address, street, city, state, zip, floor, building_name)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            raw_address,
            location_id, raw_address,
            location.get("street"), location.get("city"),
            location.get("state"), location.get("zip"),
            location.get("floor"), location.get("building_name"),
        ),
    )

    cursor.execute(
        "SELECT location_id FROM SA_LOCATION WHERE raw_address = %s",
        (raw_address,),
    )
    row = cursor.fetchone()
    return row[0] if row else location_id


def _reconciles(a: float, b: float) -> bool:
    return abs(a - b) <= 0.01


def write_service_order(cursor, payload: dict) -> int:
    so_id = payload.get("so_id")
    if not so_id:
        raise ValueError("missing so_id")
    if not payload.get("provider"):
        raise ValueError("missing required field: provider")
    if not payload.get("customer"):
        raise ValueError("missing required field: customer")

    ethernet_mrc = float(payload.get("ethernet_mrc") or 0)
    internet_mrc = float(payload.get("internet_mrc") or 0)
    total_mrc = float(payload.get("total_mrc") or 0)
    ethernet_nrc = float(payload.get("ethernet_nrc") or 0)
    internet_nrc = float(payload.get("internet_nrc") or 0)
    total_nrc = float(payload.get("total_nrc") or 0)

    mrc_ok = _reconciles(ethernet_mrc + internet_mrc, total_mrc)
    nrc_ok = _reconciles(ethernet_nrc + internet_nrc, total_nrc)
    raw_services = payload.get("services")
    if raw_services and not isinstance(raw_services, list):
        raise ValueError("services must be a list")
    services = raw_services or []
    if not mrc_ok and services:
        service_mrc = sum(float(svc.get("mrc") or 0) for svc in services)
        mrc_ok = _reconciles(service_mrc, total_mrc)
    if not nrc_ok and services:
        service_nrc = sum(float(svc.get("nrc") or 0) for svc in services)
        nrc_ok = _reconciles(service_nrc, total_nrc)

    all_zero = (total_mrc == 0 and total_nrc == 0)
    if all_zero and not services:
        validation_passed = False
    elif all_zero and services:
        service_mrc = sum(float(svc.get("mrc") or 0) for svc in services)
        service_nrc = sum(float(svc.get("nrc") or 0) for svc in services)
        validation_passed = (service_mrc == 0 and service_nrc == 0)
    else:
        validation_passed = mrc_ok and nrc_ok

    raw_json = json.dumps(payload)
    cursor.execute(
        """
        MERGE INTO SA_SERVICE_ORDER t
        USING (SELECT %s AS so_id, PARSE_JSON(%s) AS raw_ext) s
        ON t.so_id = s.so_id
        WHEN MATCHED THEN UPDATE SET
            document_id = %s, contract_id = %s, provider = %s, customer = %s,
            order_type = %s, effective_date = %s, term_months = %s,
            ethernet_mrc = %s, ethernet_nrc = %s,
            internet_mrc = %s, internet_nrc = %s,
            total_mrc = %s, total_nrc = %s,
            currency = %s, status = %s, validation_passed = %s,
            raw_extraction = s.raw_ext, updated_at = CURRENT_TIMESTAMP()
        WHEN NOT MATCHED THEN INSERT
            (so_id, document_id, contract_id, provider, customer, order_type,
             effective_date, term_months, ethernet_mrc, ethernet_nrc,
             internet_mrc, internet_nrc, total_mrc, total_nrc,
             currency, status, validation_passed, raw_extraction)
        VALUES (s.so_id, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, s.raw_ext)
        """,
        (
            so_id, raw_json,
            payload.get("document_id"), payload.get("contract_id"),
            payload.get("provider"), payload.get("customer"),
            payload.get("order_type", "New"), payload.get("effective_date"),
            payload.get("term_months"),
            ethernet_mrc, ethernet_nrc, internet_mrc, internet_nrc,
            total_mrc, total_nrc,
            payload.get("currency", "USD"), payload.get("status", "active"),
            validation_passed,
            payload.get("document_id"), payload.get("contract_id"),
            payload.get("provider"), payload.get("customer"),
            payload.get("order_type", "New"), payload.get("effective_date"),
            payload.get("term_months"),
            ethernet_mrc, ethernet_nrc, internet_mrc, internet_nrc,
            total_mrc, total_nrc,
            payload.get("currency", "USD"), payload.get("status", "active"),
            validation_passed,
        ),
    )

    cursor.execute("DELETE FROM SA_ORDER_SERVICE WHERE so_id = %s", (so_id,))

    services_created = 0
    for idx, svc in enumerate(services):
        location_a_id = _upsert_location(cursor, svc.get("location_a"))
        if location_a_id is None:
            log_error(
                "write_service_order_missing_location_a",
                so_id=so_id,
                service_sequence=idx + 1,
            )
            continue
        location_z_id = _upsert_location(cursor, svc.get("location_z"))

        service_id = str(uuid.uuid4())
        cursor.execute(
            """
            INSERT INTO SA_ORDER_SERVICE
                (service_id, so_id, service_sequence, service_family,
                 product_type, bandwidth_mbps, mrc, nrc, service_level,
                 install_lead_time_days, handoff_a, handoff_z, ip_block,
                 source_page, confidence_scores, location_a_id, location_z_id)
            SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, PARSE_JSON(%s), %s, %s
            """,
            (
                service_id, so_id, idx + 1,
                svc.get("service_family"), svc.get("product_type"),
                svc.get("bandwidth_mbps"), svc.get("mrc"), svc.get("nrc"),
                svc.get("service_level"), svc.get("install_lead_time_days"),
                svc.get("handoff_a"), svc.get("handoff_z"),
                svc.get("ip_block"), svc.get("source_page"),
                json.dumps(
                    svc.get("confidence_scores")
                    if svc.get("confidence_scores") is not None
                    else {}
                ),
                location_a_id, location_z_id,
            ),
        )
        services_created += 1

    log_info(
        "service_order_written",
        so_id=so_id,
        document_id=payload.get("document_id"),
        services_created=services_created,
        validation_passed=validation_passed,
    )

    return services_created
