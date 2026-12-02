import json
import os
import uuid
from typing import List

import azure.functions as func

from src.shared import (
    detach_trace_context,
    download_blob_bytes,
    log_error,
    log_info,
    resume_trace_context,
    send_to_dlq,
    start_consumer_span,
)
from src.shared.payload_validation import validate_payload
from src.shared.service_orders_cosmos_writer import write_service_orders_to_cosmos


bp = func.Blueprint()

_ALLOWED_BLOB_SUFFIX = ".blob.core.windows.net"
_REQUIRED_PATH_PREFIX = "sa-orderforms/"
_SOURCE_PIPELINE = "bridge_service_orders_cosmos"
_INBOUND_SCHEMA = json.loads(
    (
        __import__("pathlib").Path(__file__).parent
        / "schemas"
        / "sof_extracted_event.json"
    ).read_text(encoding="utf-8")
)


def _is_allowed_blob_url(url: str) -> bool:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    if not parsed.hostname or not parsed.hostname.endswith(_ALLOWED_BLOB_SUFFIX):
        return False
    return parsed.path.lstrip("/").startswith(_REQUIRED_PATH_PREFIX)


def _send_dlq(payload, source_hub: str, reason: str, sequence_number) -> None:
    send_to_dlq(
        original_payload=payload,
        source_pipeline=_SOURCE_PIPELINE,
        original_hub=source_hub,
        failure_reason=reason,
        sequence_number=sequence_number,
    )


def _hydrate_if_needed(payload: dict) -> dict:
    result_blob_url = payload.get("result_blob_url")
    if not result_blob_url:
        return payload
    if not _is_allowed_blob_url(result_blob_url):
        raise ValueError("result_blob_url_rejected")

    blob_bytes = download_blob_bytes(result_blob_url)
    hydrated = json.loads(blob_bytes.decode("utf-8"))
    if not isinstance(hydrated, dict):
        raise ValueError(f"hydrated_payload_not_dict: {type(hydrated).__name__}")

    pointer_doc_id = payload.get("document_id")
    blob_doc_id = hydrated.get("document_id")
    if pointer_doc_id and blob_doc_id and pointer_doc_id != blob_doc_id:
        raise ValueError(
            f"document_id_mismatch: pointer={pointer_doc_id} blob={blob_doc_id}"
        )

    pointer_meta = {key: value for key, value in payload.items() if key != "tags"}
    return {
        **hydrated,
        **pointer_meta,
        "tags": payload.get("tags", hydrated.get("tags", [])),
    }


@bp.function_name(name="sa_sub_bridge_service_orders_cosmos")
@bp.event_hub_message_trigger(
    arg_name="events",
    event_hub_name="%SOF_EVENT_HUB_NAME%",
    connection="SOF_EVENT_HUB_LISTEN_CONNECTION",
    consumer_group="%SERVICE_ORDERS_COSMOS_EH_CONSUMER_GROUP%",
    cardinality=func.Cardinality.MANY,
)
def main(events: List[func.EventHubEvent]) -> None:
    run_id = str(uuid.uuid4())
    source_hub = os.environ.get("SOF_EVENT_HUB_NAME", "")

    for event in events:
        sequence_number = getattr(event, "sequence_number", None)
        raw_body = None
        try:
            raw_body = event.get_body().decode("utf-8")
            payload = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error(
                "service_orders_cosmos_parse_error",
                run_id=run_id,
                exc=exc,
                sequence_number=sequence_number,
            )
            _send_dlq(
                raw_body if raw_body is not None else "",
                source_hub,
                f"unparseable_body: {exc}",
                sequence_number,
            )
            continue

        if not isinstance(payload, dict):
            _send_dlq(
                payload,
                source_hub,
                f"non_dict_payload: {type(payload).__name__}",
                sequence_number,
            )
            continue

        valid, schema_error = validate_payload(payload, _INBOUND_SCHEMA)
        if not valid:
            _send_dlq(
                payload,
                source_hub,
                f"schema_violation: {schema_error}",
                sequence_number,
            )
            continue

        if "SOFExtracted" not in payload.get("tags", []):
            continue

        token = resume_trace_context(payload)
        try:
            with start_consumer_span(
                "bridge_service_orders_cosmos.write_event",
                attributes={
                    "messaging.system": "eventhubs",
                    "messaging.source.name": source_hub,
                    "sa.document_id": payload.get("document_id"),
                },
            ):
                try:
                    payload = _hydrate_if_needed(payload)
                except Exception as exc:
                    log_error(
                        "service_orders_cosmos_hydration_error",
                        run_id=run_id,
                        document_id=payload.get("document_id"),
                        exc=exc,
                    )
                    _send_dlq(
                        payload,
                        source_hub,
                        f"blob_hydration_failed: {exc}",
                        sequence_number,
                    )
                    continue

                try:
                    count = write_service_orders_to_cosmos(payload)
                    log_info(
                        "service_orders_cosmos_written",
                        run_id=run_id,
                        document_id=payload.get("document_id"),
                        document_count=count,
                    )
                except ValueError as exc:
                    log_error(
                        "service_orders_cosmos_validation_error",
                        run_id=run_id,
                        document_id=payload.get("document_id"),
                        exc=exc,
                    )
                    _send_dlq(payload, source_hub, str(exc), sequence_number)
                except Exception as exc:
                    log_error(
                        "service_orders_cosmos_write_error",
                        run_id=run_id,
                        document_id=payload.get("document_id"),
                        exc=exc,
                    )
                    _send_dlq(
                        payload,
                        source_hub,
                        f"cosmos_write_failed: {exc}",
                        sequence_number,
                    )
        finally:
            detach_trace_context(token)
