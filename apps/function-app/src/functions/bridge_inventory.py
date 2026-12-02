import json
import os
from decimal import Decimal
from typing import List

import azure.functions as func
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from src.shared import (
    cosmos_container,
    detach_trace_context,
    download_blob_bytes,
    get_snowflake_connection,
    log_error,
    log_info,
    move_blob,
    resume_trace_context,
    send_event_with_tags,
    send_to_dlq,
    start_consumer_span,
)
from src.shared.payload_validation import validate_payload
from src.functions.inventory import (
    build_merge_statement,
    derive_snapshot_date,
    merge_params,
    normalize_rows,
    parse_inventory_rows,
)


def _json_safe(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


bp = func.Blueprint()

_TAG = "IngestInventory"
_ALLOWED_BLOB_SUFFIX = ".blob.core.windows.net"
_DEFAULT_CONTAINER = "sa-inventory"

_SCHEMA = json.loads(
    (
        __import__("pathlib").Path(__file__).parent
        / "schemas"
        / "ingest_inventory_event.json"
    ).read_text(encoding="utf-8")
)


def _required_path_prefix() -> str:
    container = (
        os.environ.get("INVENTORY_CONTAINER") or _DEFAULT_CONTAINER
    ).strip("/")
    return f"{container}/incoming/csv/"


def _is_allowed_blob_url(url: str) -> bool:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    if not parsed.hostname or not parsed.hostname.endswith(
        _ALLOWED_BLOB_SUFFIX
    ):
        return False
    path = parsed.path.lstrip("/")
    return path.startswith(_required_path_prefix())


def _resolve_snapshot_date(payload: dict) -> str:
    explicit = (payload.get("snapshot_date") or "").strip()
    if explicit:
        return explicit
    return derive_snapshot_date(
        None, payload.get("source_file_name", ""), None
    ).isoformat()


def _prepare_event(payload: dict) -> dict | None:
    blob_path = payload.get("blob_path")
    if not blob_path or not _is_allowed_blob_url(blob_path):
        log_error(
            "inventory_url_rejected",
            document_id=payload.get("document_id"),
            blob_path=blob_path,
        )
        return None

    blob_bytes = download_blob_bytes(blob_path)
    file_type = payload.get("file_type") or "csv"
    raw_rows = parse_inventory_rows(blob_bytes, file_type)
    snapshot_date = _resolve_snapshot_date(payload)
    records = normalize_rows(
        raw_rows, snapshot_date, payload.get("vendor_name", "")
    )
    if not records:
        return None

    record_source = payload.get("source_file_name") or blob_path
    return {
        "payload": payload,
        "records": records,
        "record_source": record_source,
    }


@bp.function_name(name="sa_sub_bridge_inventory")
@bp.event_hub_message_trigger(
    arg_name="events",
    event_hub_name="%INVENTORY_EVENT_HUB_NAME%",
    connection="INVENTORY_EVENT_HUB_LISTEN_CONNECTION",
    consumer_group="%INVENTORY_EVENT_HUB_CONSUMER_GROUP%",
    cardinality=func.Cardinality.MANY,
)
def main(events: List[func.EventHubEvent]) -> None:
    pending = []
    source_hub = os.environ.get("INVENTORY_EVENT_HUB_NAME", "")
    for event in events:
        sequence_number = getattr(event, "sequence_number", None)
        try:
            payload = json.loads(event.get_body().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error(
                "inventory_parse_error",
                exc=exc,
                sequence_number=sequence_number,
            )
            send_to_dlq(
                original_payload={},
                source_pipeline="bridge_inventory",
                original_hub=source_hub,
                failure_reason=f"unparseable body: {exc}",
                sequence_number=sequence_number,
            )
            continue

        if not isinstance(payload, dict):
            log_error(
                "inventory_invalid_type",
                sequence_number=sequence_number,
                actual_type=type(payload).__name__,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="bridge_inventory",
                original_hub=source_hub,
                failure_reason=f"invalid payload type: {type(payload).__name__}",
                sequence_number=sequence_number,
            )
            continue

        if _TAG not in payload.get("tags", []):
            continue

        valid, schema_error = validate_payload(payload, _SCHEMA)
        if not valid:
            log_error(
                "inventory_schema_violation",
                sequence_number=sequence_number,
                reason=schema_error,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="bridge_inventory",
                original_hub=source_hub,
                failure_reason=f"schema_violation: {schema_error}",
                sequence_number=sequence_number,
            )
            continue

        try:
            prepared = _prepare_event(payload)
        except Exception as exc:
            log_error(
                "inventory_prepare_error",
                document_id=payload.get("document_id"),
                exc=exc,
                error=str(exc),
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="bridge_inventory",
                original_hub=source_hub,
                failure_reason=f"prepare_failed: {exc}",
                sequence_number=sequence_number,
            )
            continue

        if prepared is not None:
            pending.append(prepared)

    if not pending:
        return

    merge_sql = build_merge_statement()

    try:
        conn = get_snowflake_connection()
    except Exception as exc:
        log_error("inventory_connection_error", exc=exc, error=str(exc))
        raise
    try:
        cursor = conn.cursor()
        try:
            for item in pending:
                payload = item["payload"]
                token = resume_trace_context(payload)
                try:
                    with start_consumer_span(
                        "bridge_inventory.write_event",
                        attributes={
                            "messaging.system": "eventhubs",
                            "sa.document_id": payload.get("document_id"),
                        },
                    ):
                        try:
                            _write_records(
                                cursor,
                                merge_sql,
                                item["records"],
                                item["record_source"],
                            )
                        except Exception as exc:
                            log_error(
                                "inventory_write_error",
                                document_id=payload.get("document_id"),
                                exc=exc,
                                error=str(exc),
                                error_type=type(exc).__name__,
                            )
                            continue

                        _move_to_processed(payload)
                        _write_cosmos_circuits(payload, item["records"])
                        _emit_inventory_bridged(payload, item["records"])
                finally:
                    detach_trace_context(token)
        finally:
            cursor.close()
    finally:
        conn.close()


def _parse_snapshot_date(value: str):
    from datetime import date as _date
    try:
        return _date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _clean_blob_url(url: str) -> str:
    return url.split("?")[0].split("#")[0] if url else url


def _derive_processed_blob_url(original_url: str) -> str | None:
    if "/incoming/csv/" in original_url:
        return original_url.replace("/incoming/csv/", "/processed/csv/", 1)
    return None


def _write_cosmos_circuits(payload: dict, records: list) -> None:
    from datetime import datetime, timezone

    vendor_name = (payload.get("vendor_name") or "").strip()
    if not vendor_name:
        log_info(
            "inventory_cosmos_circuits_skipped_no_vendor",
            document_id=payload.get("document_id"),
        )
        return

    source_file_name = payload.get("source_file_name", "")
    source_blob_path = _clean_blob_url(payload.get("blob_path", ""))
    processed_blob_path = _derive_processed_blob_url(source_blob_path)
    ingested_at = datetime.now(timezone.utc).isoformat()

    try:
        with cosmos_container("inventory") as container:
            for record in records:
                circuit_id = record.get("circuit_id")
                if not circuit_id:
                    continue
                doc = _json_safe({
                    "id": circuit_id,
                    "circuit_id": circuit_id,
                    "vendor_name": vendor_name,
                    "snapshot_date": record.get("snapshot_date", ""),
                    "source_file_name": source_file_name,
                    "service_number": record.get("service_number"),
                    "status": record.get("status"),
                    "service_summary": record.get("service_summary"),
                    "service_type": record.get("service_type"),
                    "service_category": record.get("service_category"),
                    "service_speed": record.get("service_speed"),
                    "service_speed_mbps": record.get("service_speed_mbps"),
                    "mrc": record.get("mrc"),
                    "a_location_address": record.get("a_location_address"),
                    "z_location_address": record.get("z_location_address"),
                    "handoff_a": record.get("handoff_a"),
                    "handoff_z": record.get("handoff_z"),
                    "ip_block": record.get("ip_block"),
                    "ab_number": record.get("ab_number"),
                    "msa_number": record.get("msa_number"),
                    "contract": record.get("contract"),
                    "install_date": record.get("install_date"),
                    "ingested_at": ingested_at,
                    "source_blob_path": source_blob_path,
                    "processed_blob_path": processed_blob_path,
                })
                try:
                    try:
                        existing = container.read_item(
                            item=circuit_id, partition_key=vendor_name
                        )
                        existing_date = _parse_snapshot_date(
                            existing.get("snapshot_date", "")
                        )
                        incoming_date = _parse_snapshot_date(doc["snapshot_date"])
                        if existing_date and incoming_date and existing_date > incoming_date:
                            log_info(
                                "inventory_cosmos_circuit_skipped_stale",
                                circuit_id=circuit_id,
                                vendor_name=vendor_name,
                                document_id=payload.get("document_id"),
                                existing_snapshot=str(existing_date),
                                incoming_snapshot=str(incoming_date),
                            )
                            continue
                    except CosmosResourceNotFoundError:
                        pass
                    container.upsert_item(doc)
                except Exception as exc:
                    log_error(
                        "inventory_cosmos_circuit_write_error",
                        circuit_id=circuit_id,
                        document_id=payload.get("document_id"),
                        exc=exc,
                    )
    except Exception as exc:
        log_error(
            "inventory_cosmos_circuit_connection_error",
            document_id=payload.get("document_id"),
            exc=exc,
        )


def _emit_inventory_bridged(payload: dict, records: list) -> None:
    from datetime import datetime, timezone

    conn_str = os.environ.get("INVENTORY_BRIDGED_EH_SEND_CONNECTION", "").strip()
    hub_name = os.environ.get("INVENTORY_BRIDGED_EH_NAME", "").strip()
    if not conn_str or not hub_name:
        log_info(
            "inventory_bridged_eventhub_not_configured",
            document_id=payload.get("document_id"),
        )
        return

    bridged_event = {
        "tags": ["InventoryBridged"],
        "document_id": payload.get("document_id"),
        "vendor_name": payload.get("vendor_name", ""),
        "blob_path": payload.get("blob_path", ""),
        "source_file_name": payload.get("source_file_name", ""),
        "snapshot_date": payload.get("snapshot_date", ""),
        "row_count": len(records),
        "ingested_at": datetime.now(timezone.utc).isoformat(),
    }
    source_hub = os.environ.get("INVENTORY_BRIDGED_EH_NAME", "")
    try:
        send_event_with_tags(conn_str, hub_name, bridged_event)
    except Exception as exc:
        log_error(
            "inventory_bridged_emit_failed",
            document_id=payload.get("document_id"),
            exc=exc,
        )
        send_to_dlq(
            original_payload=bridged_event,
            source_pipeline="bridge_inventory._emit_inventory_bridged",
            original_hub=source_hub,
            failure_reason=f"emit_failed: {exc}",
            sequence_number=None,
        )


def _move_to_processed(payload: dict) -> None:
    blob_url = payload.get("blob_path")
    if not blob_url:
        return

    if not _is_allowed_blob_url(blob_url):
        log_error(
            "inventory_move_rejected_url",
            document_id=payload.get("document_id"),
            url=str(blob_url).split("?")[0],
        )
        return

    from urllib.parse import unquote, urlparse

    parsed = urlparse(blob_url)
    path_parts = parsed.path.lstrip("/").split("/", 1)
    if len(path_parts) < 2:
        return

    source_path = unquote(path_parts[1])
    if not source_path.startswith("incoming/csv/"):
        return

    dest_path = source_path.replace("incoming/csv/", "processed/csv/", 1)
    try:
        move_blob(blob_url, dest_path)
        log_info(
            "inventory_moved",
            document_id=payload.get("document_id"),
            source=source_path,
            destination=dest_path,
        )
    except Exception as exc:
        log_error(
            "inventory_move_failed",
            document_id=payload.get("document_id"),
            source=source_path,
            destination=dest_path,
            exc=exc,
        )


def _write_records(cursor, merge_sql, records, record_source) -> None:
    cursor.executemany(
        merge_sql,
        [merge_params(record, record_source) for record in records],
    )

    log_info(
        "inventory_bridged",
        event="inventory_bridged",
        record_source=record_source,
        records_written=len(records),
        snapshot_date=records[0].get("snapshot_date") if records else None,
    )
