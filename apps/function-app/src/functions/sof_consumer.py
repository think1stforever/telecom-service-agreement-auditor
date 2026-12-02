import json
import os
from pathlib import PurePosixPath
from typing import List

import azure.functions as func

from src.shared import (
    detach_trace_context,
    log_error,
    log_info,
    require_env,
    resume_trace_context,
    send_event_with_tags,
    send_to_dlq,
    start_consumer_span,
)
from src.shared.payload_validation import validate_payload

_SCHEMA = json.loads(
    (
        __import__("pathlib").Path(__file__).parent
        / "schemas"
        / "ingest_sof_event.json"
    ).read_text(encoding="utf-8")
)

bp = func.Blueprint()


def _file_type(payload: dict) -> str:
    explicit = (payload.get("file_type") or "").strip().lower()
    if explicit:
        return explicit
    blob_path = payload.get("blob_path") or payload.get("source_file_name") or ""
    return PurePosixPath(blob_path).suffix.lstrip(".").lower()


def _forward_pdf_for_analysis(payload: dict) -> None:
    conn_str = require_env("SOF_ANALYSIS_EH_SEND_CONNECTION")
    hub_name = require_env("SOF_ANALYSIS_EH_NAME")
    analysis_event = {**payload, "tags": ["sof_analysis"]}
    send_event_with_tags(conn_str, hub_name, analysis_event)


def _forward_as_extracted(payload: dict) -> None:
    conn_str = require_env("SOF_EVENT_HUB_SEND_CONNECTION")
    hub_name = require_env("SOF_EVENT_HUB_NAME")
    extracted_event = {**payload, "tags": ["SOFExtracted"]}
    send_event_with_tags(conn_str, hub_name, extracted_event)


@bp.function_name(name="sa_sub_sof_consumer")
@bp.event_hub_message_trigger(
    arg_name="events",
    event_hub_name="%SOF_EVENT_HUB_NAME%",
    connection="SOF_EVENT_HUB_LISTEN_CONNECTION",
    consumer_group="cg-sof-router",
    cardinality=func.Cardinality.MANY,
)
def main(events: List[func.EventHubEvent]) -> None:
    source_hub = os.environ.get("SOF_EVENT_HUB_NAME", "")
    for event in events:
        try:
            payload = json.loads(event.get_body().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error(
                "sof_consumer_parse_error",
                exc=exc,
                sequence_number=getattr(event, "sequence_number", None),
            )
            send_to_dlq(
                original_payload={},
                source_pipeline="sof",
                original_hub=source_hub,
                failure_reason=f"unparseable body: {exc}",
                sequence_number=getattr(event, "sequence_number", None),
            )
            continue

        if not isinstance(payload, dict):
            log_error(
                "sof_consumer_invalid_type",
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

        valid, schema_error = validate_payload(payload, _SCHEMA)
        if not valid:
            log_error(
                "sof_consumer_schema_violation",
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

        token = resume_trace_context(payload)
        try:
            with start_consumer_span(
                "sof_consumer.process_event",
                attributes={
                    "messaging.system": "eventhubs",
                    "messaging.source.name": source_hub,
                    "sa.document_id": payload.get("document_id"),
                    "sa.tags": ",".join(payload.get("tags") or []),
                },
            ):
                tags = payload.get("tags", [])
                if "IngestSOF" not in tags:
                    continue

                file_type = _file_type(payload)
                document_id = payload.get("document_id")

                try:
                    if file_type == "pdf":
                        _forward_pdf_for_analysis(payload)
                        log_info(
                            "sof_forwarded_for_analysis",
                            document_id=document_id,
                            file_type=file_type,
                        )
                    else:
                        _forward_as_extracted(payload)
                        log_info(
                            "sof_forwarded_as_extracted",
                            document_id=document_id,
                            file_type=file_type,
                        )
                except Exception as exc:
                    log_error(
                        "sof_consumer_forward_failed",
                        document_id=document_id,
                        exc=exc,
                    )
                    continue
        finally:
            detach_trace_context(token)
