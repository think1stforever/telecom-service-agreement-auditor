import json
import os
from typing import List, Optional

import azure.functions as func

from src.shared import (
    detach_trace_context,
    download_blob_bytes,
    get_snowflake_connection,
    log_error,
    log_info,
    move_blob,
    resume_trace_context,
    send_to_dlq,
    start_consumer_span,
)
from src.shared.payload_validation import validate_payload
from src.shared.service_order_writer import write_service_order


bp = func.Blueprint()

_ALLOWED_BLOB_SUFFIX = ".blob.core.windows.net"
_REQUIRED_PATH_PREFIX = "sa-orderforms/"

_INBOUND_SCHEMA = json.loads(
    (
        __import__("pathlib").Path(__file__).parent
        / "schemas"
        / "sof_extracted_event.json"
    ).read_text(encoding="utf-8")
)


def _is_allowed_blob_url(url: str) -> bool:
    """Validate blob URL against allowlist to prevent SSRF."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    if not parsed.hostname or not parsed.hostname.endswith(
        _ALLOWED_BLOB_SUFFIX
    ):
        return False
    # Verify path starts with expected container/prefix
    path = parsed.path.lstrip("/")
    return path.startswith(_REQUIRED_PATH_PREFIX)


def _validate_sof_schema(payload: dict) -> Optional[str]:
    if not payload.get("so_id"):
        return "missing so_id"
    if not payload.get("provider"):
        return "missing required field: provider"
    if not payload.get("customer"):
        return "missing required field: customer"
    return None


@bp.function_name(name="sa_sub_bridge_sof")
@bp.event_hub_message_trigger(
    arg_name="events",
    event_hub_name="%SOF_EVENT_HUB_NAME%",
    connection="SOF_EVENT_HUB_LISTEN_CONNECTION",
    consumer_group="cg-sof-bridge",
    cardinality=func.Cardinality.MANY,
)
def main(events: List[func.EventHubEvent]) -> None:
    source_hub = os.environ.get("SOF_EVENT_HUB_NAME", "")
    pending = []
    for event in events:
        raw_body = None
        try:
            raw_body = event.get_body().decode("utf-8")
            payload = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error(
                "sof_bridge_parse_error",
                exc=exc,
                sequence_number=getattr(event, "sequence_number", None),
            )
            send_to_dlq(
                original_payload=raw_body if raw_body is not None else "",
                source_pipeline="sof",
                original_hub=source_hub,
                failure_reason=f"unparseable_body: {exc}",
                sequence_number=getattr(event, "sequence_number", None),
            )
            continue

        if not isinstance(payload, dict):
            log_error(
                "sof_bridge_invalid_type",
                sequence_number=getattr(event, "sequence_number", None),
                actual_type=type(payload).__name__,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof",
                original_hub=source_hub,
                failure_reason=f"invalid payload type: {type(payload).__name__}",
                sequence_number=getattr(event, "sequence_number", None),
            )
            continue

        valid, schema_error = validate_payload(payload, _INBOUND_SCHEMA)
        if not valid:
            log_error(
                "sof_bridge_schema_violation",
                sequence_number=getattr(event, "sequence_number", None),
                reason=schema_error,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof",
                original_hub=source_hub,
                failure_reason=f"schema_violation: {schema_error}",
                sequence_number=getattr(event, "sequence_number", None),
            )
            continue

        if "SOFExtracted" not in payload.get("tags", []):
            continue

        # Hydrate: download full extraction from blob if pointer-only
        result_blob_url = payload.get("result_blob_url")
        if result_blob_url:
            if not _is_allowed_blob_url(result_blob_url):
                log_error(
                    "sof_bridge_url_rejected",
                    document_id=payload.get("document_id"),
                    result_blob_url=result_blob_url,
                )
                continue
            try:
                blob_bytes = download_blob_bytes(result_blob_url)
                hydrated = json.loads(blob_bytes.decode("utf-8"))
                if not isinstance(hydrated, dict):
                    raise ValueError(
                        f"expected dict, got {type(hydrated).__name__}"
                    )
                pointer_doc_id = payload.get("document_id")
                blob_doc_id = hydrated.get("document_id")
                if (pointer_doc_id and blob_doc_id
                        and pointer_doc_id != blob_doc_id):
                    raise ValueError(
                        f"document_id mismatch: pointer={pointer_doc_id}"
                        f" blob={blob_doc_id}"
                    )
                pointer_meta = {}
                for key in ("_trace", "result_blob_url",
                            "result_blob_path", "vendor_name",
                            "document_id"):
                    if key in payload:
                        pointer_meta[key] = payload[key]
                payload = {**hydrated, **pointer_meta}
            except Exception as exc:
                log_error(
                    "sof_bridge_blob_download_error",
                    document_id=payload.get("document_id"),
                    result_blob_url=result_blob_url,
                    exc=exc,
                )
                send_to_dlq(
                    original_payload=payload,
                    source_pipeline="sof",
                    original_hub=source_hub,
                    failure_reason=f"blob_download_error: {exc}",
                    sequence_number=getattr(event, "sequence_number", None),
                )
                continue

        validation_error = _validate_sof_schema(payload)
        if validation_error:
            log_error(
                "sof_bridge_schema_validation_failed",
                document_id=payload.get("document_id"),
                reason=validation_error,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof",
                original_hub=source_hub,
                failure_reason=validation_error,
                sequence_number=getattr(event, "sequence_number", None),
            )
            continue

        pending.append(payload)

    if not pending:
        return

    try:
        conn = get_snowflake_connection()
    except Exception as exc:
        log_error("sof_bridge_connection_error", exc=exc, error=str(exc))
        raise
    try:
        cursor = conn.cursor()
        try:
            for payload in pending:
                token = resume_trace_context(payload)
                try:
                    with start_consumer_span(
                        "bridge_sof.write_event",
                        attributes={
                            "messaging.system": "eventhubs",
                            "messaging.source.name": source_hub,
                            "sa.document_id": payload.get("document_id"),
                        },
                    ):
                        try:
                            write_service_order(cursor, payload)
                        except Exception as exc:
                            log_error(
                                "sof_bridge_write_error",
                                document_id=payload.get("document_id"),
                                exc=exc,
                                error=str(exc),
                                error_type=type(exc).__name__,
                            )
                            continue

                        _move_pdf_to_processed(payload)
                finally:
                    detach_trace_context(token)
        finally:
            cursor.close()
    finally:
        conn.close()


def _move_pdf_to_processed(payload: dict) -> None:
    """Move the source PDF from incoming/pdf/ to processed/pdf/."""
    pdf_blob_url = payload.get("blob_path")
    if not pdf_blob_url:
        return

    if not _is_allowed_blob_url(pdf_blob_url):
        log_error(
            "sof_pdf_move_rejected_url",
            document_id=payload.get("document_id"),
            url=str(pdf_blob_url).split("?")[0],
        )
        return

    from urllib.parse import unquote, urlparse

    parsed = urlparse(pdf_blob_url)
    path_parts = parsed.path.lstrip("/").split("/", 1)
    if len(path_parts) < 2:
        return

    source_path = unquote(path_parts[1])
    if not source_path.startswith("incoming/pdf/"):
        return

    dest_path = source_path.replace("incoming/pdf/", "processed/pdf/", 1)
    try:
        move_blob(pdf_blob_url, dest_path)
        log_info(
            "sof_pdf_moved",
            document_id=payload.get("document_id"),
            source=source_path,
            destination=dest_path,
        )
    except Exception as exc:
        log_error(
            "sof_pdf_move_failed",
            document_id=payload.get("document_id"),
            source=source_path,
            destination=dest_path,
            exc=exc,
        )
