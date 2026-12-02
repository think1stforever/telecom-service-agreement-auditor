import json
import os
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
        / "sof_analysis_result_event.json"
    ).read_text(encoding="utf-8")
)

bp = func.Blueprint()


@bp.function_name(name="sa_sub_sof_consumer_result")
@bp.event_hub_message_trigger(
    arg_name="events",
    event_hub_name="%SOF_ANALYSIS_EH_NAME%",
    connection="SOF_ANALYSIS_EH_LISTEN_CONNECTION",
    consumer_group="cg-sof-result",
    cardinality=func.Cardinality.MANY,
)
def main(events: List[func.EventHubEvent]) -> None:
    conn_str = require_env("SOF_EVENT_HUB_SEND_CONNECTION")
    hub_name = require_env("SOF_EVENT_HUB_NAME")
    source_hub = os.environ.get("SOF_ANALYSIS_EH_NAME", "")

    for event in events:
        sequence_number = getattr(event, "sequence_number", None)
        try:
            payload = json.loads(event.get_body().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error(
                "sof_result_parse_error",
                exc=exc,
                sequence_number=sequence_number,
            )
            send_to_dlq(
                original_payload={},
                source_pipeline="sof_consumer_result",
                original_hub=source_hub,
                failure_reason=f"unparseable body: {exc}",
                sequence_number=sequence_number,
            )
            continue

        if not isinstance(payload, dict):
            log_error(
                "sof_result_invalid_type",
                sequence_number=sequence_number,
                actual_type=type(payload).__name__,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof_consumer_result",
                original_hub=source_hub,
                failure_reason=f"invalid payload type: {type(payload).__name__}",
                sequence_number=sequence_number,
            )
            continue

        valid, schema_error = validate_payload(payload, _SCHEMA)
        if not valid:
            log_error(
                "sof_result_schema_violation",
                sequence_number=sequence_number,
                reason=schema_error,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof_consumer_result",
                original_hub=source_hub,
                failure_reason=f"schema_violation: {schema_error}",
                sequence_number=sequence_number,
            )
            continue

        token = resume_trace_context(payload)
        try:
            with start_consumer_span(
                "sof_consumer_result.process_event",
                attributes={
                    "messaging.system": "eventhubs",
                    "messaging.source.name": source_hub,
                    "sa.document_id": payload.get("document_id"),
                    "sa.tags": ",".join(payload.get("tags") or []),
                },
            ):
                tags = payload.get("tags", [])
                if "sof_analysis_result" not in tags:
                    continue

                document_id = payload.get("document_id")

                try:
                    extracted_event = {**payload, "tags": ["SOFExtracted"]}
                    send_event_with_tags(conn_str, hub_name, extracted_event)
                    log_info(
                        "sof_result_forwarded",
                        document_id=document_id,
                    )
                except Exception as exc:
                    log_error(
                        "sof_result_forward_failed",
                        document_id=document_id,
                        exc=exc,
                    )
                    send_to_dlq(
                        original_payload=payload,
                        source_pipeline="sof_consumer_result",
                        original_hub=source_hub,
                        failure_reason=f"forward_failed: {exc}",
                        sequence_number=sequence_number,
                    )
                    continue
        finally:
            detach_trace_context(token)
