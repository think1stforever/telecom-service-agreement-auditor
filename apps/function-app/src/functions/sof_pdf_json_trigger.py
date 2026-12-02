import json
import uuid

import azure.functions as func

from src.shared import (
    log_error,
    log_info,
    require_env,
    send_event_with_tags,
    send_to_dlq,
    inject_trace_context,
    start_producer_span,
)


bp = func.Blueprint()


@bp.function_name(name="sa_sub_sof_pdf_json_trigger")
@bp.blob_trigger(
    arg_name="myblob",
    path="sa-orderforms/processed/pdf-json/{name}",
    connection="AzureWebJobsStorage",
)
def main(myblob: func.InputStream) -> None:
    blob_name = myblob.name
    run_id = str(uuid.uuid4())

    with start_producer_span(
        "sof_pdf_json_trigger.process_blob",
        attributes={
            "messaging.system": "eventhubs",
            "sa.blob.name": blob_name,
            "sa.run_id": run_id,
        },
    ):
        try:
            content = myblob.read()
            payload = json.loads(content.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error(
                "sof_pdf_json_trigger_parse_error",
                blob_name=blob_name,
                exc=exc,
            )
            send_to_dlq(
                original_payload={"blob_name": blob_name},
                source_pipeline="sof_pdf_json_trigger",
                original_hub=blob_name,
                failure_reason=f"parse_error: {exc}",
                sequence_number=None,
            )
            return

        if not isinstance(payload, dict):
            log_error(
                "sof_pdf_json_trigger_invalid_type",
                blob_name=blob_name,
                actual_type=type(payload).__name__,
            )
            send_to_dlq(
                original_payload={"blob_name": blob_name},
                source_pipeline="sof_pdf_json_trigger",
                original_hub=blob_name,
                failure_reason=f"invalid_payload_type: {type(payload).__name__}",
                sequence_number=None,
            )
            return

        tags = payload.get("tags", [])
        if not isinstance(tags, list) or "sof_analysis_result" not in tags:
            log_error(
                "sof_pdf_json_trigger_missing_tag",
                blob_name=blob_name,
                tags=tags,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof_pdf_json_trigger",
                original_hub=blob_name,
                failure_reason=f"missing_tag_sof_analysis_result: tags={tags}",
                sequence_number=None,
            )
            return

        document_id = payload.get("document_id")
        vendor_name = payload.get("vendor_name")
        if not document_id or not vendor_name:
            log_error(
                "sof_pdf_json_trigger_missing_fields",
                blob_name=blob_name,
                document_id=document_id,
                vendor_name=vendor_name,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof_pdf_json_trigger",
                original_hub=blob_name,
                failure_reason=f"missing_fields: document_id={document_id} vendor_name={vendor_name}",
                sequence_number=None,
            )
            return

        try:
            conn_str = require_env("SOF_ANALYSIS_EH_SEND_CONNECTION")
            hub_name = require_env("SOF_ANALYSIS_EH_NAME")

            pointer_event = inject_trace_context({
                "tags": ["sof_analysis_result"],
                "document_id": document_id,
                "vendor_name": vendor_name,
                "result_blob_path": blob_name,
                "result_blob_url": myblob.uri,
            })

            send_event_with_tags(conn_str, hub_name, pointer_event)

            log_info(
                "sof_pdf_json_trigger_published",
                run_id=run_id,
                document_id=document_id,
                vendor_name=vendor_name,
                blob_name=blob_name,
            )

        except Exception as exc:
            log_error(
                "sof_pdf_json_trigger_failed",
                blob_name=blob_name,
                exc=exc,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof_pdf_json_trigger",
                original_hub=blob_name,
                failure_reason=f"publish_failed: {exc}",
                sequence_number=None,
            )
