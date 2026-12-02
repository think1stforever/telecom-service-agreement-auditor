import os
import uuid
from pathlib import PurePosixPath

import azure.functions as func

from src.shared import (
    log_error,
    log_info,
    send_event_with_tags,
    start_producer_span,
)


bp = func.Blueprint()

_USAC_SUFFIXES = (".csv", ".xlsx", ".xlsm")


def _is_usac_file(blob_name: str) -> bool:
    return (blob_name or "").lower().endswith(_USAC_SUFFIXES)


def _publish_usac_event(
    document_id: str,
    blob_uri: str,
    source_file_name: str,
) -> None:
    conn_str = os.environ.get("USAC_EVENT_HUB_SEND_CONNECTION")
    hub_name = os.environ.get("USAC_EVENT_HUB_NAME")
    if not conn_str or not hub_name:
        log_error(
            "usac_eventhub_not_configured",
            document_id=document_id,
        )
        return

    file_type = PurePosixPath(source_file_name).suffix.lstrip(".").lower()
    payload = {
        "tags": ["IngestUSAC"],
        "document_id": document_id,
        "blob_path": blob_uri,
        "source_file_name": source_file_name,
        "file_type": file_type,
    }
    send_event_with_tags(conn_str, hub_name, payload)


@bp.function_name(name="sa_sub_ingest_usac")
@bp.blob_trigger(
    arg_name="myblob",
    path="%USAC_CONTAINER%/incoming/{name}",
    connection="AzureWebJobsStorage",
)
def main(myblob: func.InputStream) -> None:
    blob_name = myblob.name
    blob_uri = myblob.uri
    document_id = str(uuid.uuid4())

    with start_producer_span(
        "ingest_usac.process_blob",
        attributes={
            "messaging.system": "eventhubs",
            "sa.blob.name": blob_name,
            "sa.document_id": document_id,
        },
    ):
        try:
            parts = PurePosixPath(blob_name).parts
            source_file_name = parts[-1] if parts else blob_name

            log_info(
                "usac_blob_received",
                event="usac_blob_received",
                document_id=document_id,
                blob_name=blob_name,
            )

            if _is_usac_file(blob_name):
                _publish_usac_event(
                    document_id,
                    blob_uri,
                    source_file_name,
                )
                log_info(
                    "usac_published",
                    event="usac_published",
                    document_id=document_id,
                    blob_name=blob_name,
                )

        except Exception as exc:
            log_error(
                "usac_ingest_failed",
                document_id=document_id,
                blob_name=blob_name,
                exc=exc,
            )
            raise
