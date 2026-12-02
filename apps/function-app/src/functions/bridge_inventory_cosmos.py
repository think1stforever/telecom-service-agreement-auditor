import json
import os
import uuid
from datetime import datetime, timezone
from typing import List

import azure.functions as func

from src.shared import (
    detach_trace_context,
    log_error,
    log_info,
    resume_trace_context,
    send_to_dlq,
    start_consumer_span,
    upsert_cosmos_document,
)

bp = func.Blueprint()

_TAG = "InventoryBridged"
_CONTAINER = "inventory"


@bp.function_name(name="sa_sub_bridge_inventory_cosmos")
@bp.event_hub_message_trigger(
    arg_name="events",
    event_hub_name="%INVENTORY_BRIDGED_EH_NAME%",
    connection="INVENTORY_BRIDGED_EH_LISTEN_CONNECTION",
    consumer_group="%INVENTORY_BRIDGED_EH_CONSUMER_GROUP%",
    cardinality=func.Cardinality.MANY,
)
def main(events: List[func.EventHubEvent]) -> None:
    run_id = str(uuid.uuid4())
    source_hub = os.environ.get("INVENTORY_BRIDGED_EH_NAME", "")
    for event in events:
        sequence_number = getattr(event, "sequence_number", None)
        try:
            payload = json.loads(event.get_body().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error(
                "inventory_cosmos_parse_error",
                run_id=run_id,
                exc=exc,
                sequence_number=sequence_number,
            )
            send_to_dlq(
                original_payload={},
                source_pipeline="bridge_inventory_cosmos",
                original_hub=source_hub,
                failure_reason=f"unparseable_body: {exc}",
                sequence_number=sequence_number,
            )
            continue

        if not isinstance(payload, dict):
            send_to_dlq(
                original_payload=payload,
                source_pipeline="bridge_inventory_cosmos",
                original_hub=source_hub,
                failure_reason=f"non_dict_payload: {type(payload).__name__}",
                sequence_number=sequence_number,
            )
            continue

        if _TAG not in payload.get("tags", []):
            continue

        document_id = payload.get("document_id")
        vendor_name = payload.get("vendor_name", "")
        if not document_id or not vendor_name:
            send_to_dlq(
                original_payload=payload,
                source_pipeline="bridge_inventory_cosmos",
                original_hub=source_hub,
                failure_reason="missing_document_id_or_vendor_name",
                sequence_number=sequence_number,
            )
            continue

        try:
            if os.environ.get("INVENTORY_COSMOS_SNAPSHOT_ENABLED", "false").lower() != "true":
                log_info(
                    "inventory_cosmos_snapshot_disabled",
                    run_id=run_id,
                    document_id=document_id,
                )
                continue

            doc = {
                "id": document_id,
                "document_id": document_id,
                "vendor_name": vendor_name,
                "blob_path": payload.get("blob_path", ""),
                "source_file_name": payload.get("source_file_name", ""),
                "snapshot_date": payload.get("snapshot_date", ""),
                "row_count": payload.get("row_count", 0),
                "ingested_at": payload.get(
                    "ingested_at",
                    datetime.now(timezone.utc).isoformat(),
                ),
                "status": "processed",
            }
            token = resume_trace_context(payload)
            try:
                with start_consumer_span(
                    "bridge_inventory_cosmos.upsert_event",
                    attributes={
                        "messaging.system": "eventhubs",
                        "sa.document_id": document_id,
                    },
                ):
                    upsert_cosmos_document(_CONTAINER, doc)
                    log_info(
                        "inventory_cosmos_snapshot_written",
                        run_id=run_id,
                        document_id=document_id,
                        vendor_name=vendor_name,
                        row_count=doc["row_count"],
                    )
            finally:
                detach_trace_context(token)
        except Exception as exc:
            log_error(
                "inventory_cosmos_write_error",
                run_id=run_id,
                document_id=document_id,
                exc=exc,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="bridge_inventory_cosmos",
                original_hub=source_hub,
                failure_reason=f"cosmos_write_failed: {exc}",
                sequence_number=sequence_number,
            )
