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
from src.functions.inventory import derive_snapshot_date


bp = func.Blueprint()

_INVENTORY_SUFFIXES = (".csv", ".xlsx", ".xlsm")


def _is_inventory_file(blob_name: str) -> bool:
    return (blob_name or "").lower().endswith(_INVENTORY_SUFFIXES)


def _extract_vendor(parts) -> str:
    if len(parts) < 5:
        return ""
    return parts[3]


def _publish_inventory_event(
    document_id: str,
    blob_uri: str,
    source_file_name: str,
    snapshot_date: str,
    vendor: str,
) -> None:
    conn_str = os.environ.get("INVENTORY_EVENT_HUB_SEND_CONNECTION")
    hub_name = os.environ.get("INVENTORY_EVENT_HUB_NAME")
    if not conn_str or not hub_name:
        log_error(
            "inventory_eventhub_not_configured",
            document_id=document_id,
        )
        return

    if not vendor:
        log_error(
            "inventory_vendor_not_in_path",
            document_id=document_id,
        )
        return

    file_type = PurePosixPath(source_file_name).suffix.lstrip(".").lower()
    payload = {
        "tags": ["IngestInventory"],
        "document_id": document_id,
        "vendor_name": vendor,
        "blob_path": blob_uri,
        "source_file_name": source_file_name,
        "file_type": file_type,
        "snapshot_date": snapshot_date,
    }
    send_event_with_tags(conn_str, hub_name, payload)


@bp.function_name(name="sa_sub_ingest_inventory")
@bp.blob_trigger(
    arg_name="myblob",
    path="%INVENTORY_CONTAINER%/incoming/csv/{name}",
    connection="AzureWebJobsStorage",
)
def main(myblob: func.InputStream) -> None:
    blob_name = myblob.name
    blob_uri = myblob.uri
    document_id = str(uuid.uuid4())

    with start_producer_span(
        "ingest_inventory.process_blob",
        attributes={
            "messaging.system": "eventhubs",
            "sa.blob.name": blob_name,
            "sa.document_id": document_id,
        },
    ):
        try:
            parts = PurePosixPath(blob_name).parts
            source_file_name = parts[-1] if parts else blob_name
            vendor = _extract_vendor(parts)
            snapshot_date = derive_snapshot_date(
                None, source_file_name, None
            ).isoformat()

            log_info(
                "inventory_blob_received",
                event="inventory_blob_received",
                document_id=document_id,
                blob_name=blob_name,
                snapshot_date=snapshot_date,
            )

            if _is_inventory_file(blob_name):
                _publish_inventory_event(
                    document_id,
                    blob_uri,
                    source_file_name,
                    snapshot_date,
                    vendor,
                )
                log_info(
                    "inventory_published",
                    event="inventory_published",
                    document_id=document_id,
                    blob_name=blob_name,
                )

        except Exception as exc:
            log_error(
                "inventory_ingest_failed",
                document_id=document_id,
                blob_name=blob_name,
                exc=exc,
            )
            raise
