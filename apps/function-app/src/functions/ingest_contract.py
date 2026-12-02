import os
import uuid
from pathlib import PurePosixPath

import azure.functions as func

from src.shared import (
    send_event_with_tags,
    send_to_dlq,
    log_info,
    log_error,
    inject_trace_context,
    start_producer_span,
)


bp = func.Blueprint()


def _is_sof(blob_name: str) -> bool:
    normalized = (blob_name or "").lower()
    return normalized.endswith(".pdf")


def _extract_provider(parts: tuple) -> str:
    if len(parts) < 5:
        return "unknown"
    return parts[3]


def _publish_sof_intake_event(document_id: str, blob_uri: str, provider: str, source_file_name: str) -> None:
    conn_str = os.environ.get("SOF_EVENT_HUB_SEND_CONNECTION")
    hub_name = os.environ.get("SOF_EVENT_HUB_NAME")
    if not conn_str or not hub_name:
        log_error(
            "sof_eventhub_not_configured",
            document_id=document_id,
        )
        return

    payload = inject_trace_context({
        "tags": ["IngestSOF"],
        "document_id": document_id,
        "vendor_name": provider,
        "blob_path": blob_uri,
        "source_file_name": source_file_name,
        "file_type": PurePosixPath(source_file_name).suffix.lstrip(".").lower(),
    })
    send_event_with_tags(conn_str, hub_name, payload)


@bp.function_name(name="sa_sub_ingest_contract")
@bp.blob_trigger(arg_name="myblob", path="sa-orderforms/incoming/pdf/{name}", connection="AzureWebJobsStorage")
def main(myblob: func.InputStream) -> None:
    blob_name = myblob.name
    blob_uri = myblob.uri
    document_id = str(uuid.uuid4())

    with start_producer_span(
        "ingest_contract.process_blob",
        attributes={
            "messaging.system": "eventhubs",
            "sa.blob.name": blob_name,
            "sa.document_id": document_id,
        },
    ):
        try:
            parts = PurePosixPath(blob_name).parts
            provider = _extract_provider(parts)
            source_file_name = parts[-1] if parts else blob_name

            log_info(
                "contract_blob_received",
                event="contract_blob_received",
                document_id=document_id,
                blob_name=blob_name,
            )

            if _is_sof(blob_name):
                _publish_sof_intake_event(document_id, blob_uri, provider, source_file_name)
                log_info(
                    "sof_intake_published",
                    event="sof_intake_published",
                    document_id=document_id,
                    blob_name=blob_name,
                )

        except Exception as exc:
            log_error(
                "contract_ingest_failed",
                document_id=document_id,
                blob_name=blob_name,
                exc=exc,
            )
            send_to_dlq(
                original_payload={"blob_name": blob_name, "document_id": document_id},
                source_pipeline="ingest_contract",
                original_hub=blob_name,
                failure_reason=f"ingest_failed: {exc}",
                sequence_number=None,
            )
