"""USAC credit bridge function.

Consumes IngestUSAC events from eh-sa-usac, downloads the blob,
parses the CSV/XLSX, writes to Snowflake (USAC_RHC_SCHEMA) and
Cosmos DB (usac-credits container), then moves the blob to processed/.
"""

from __future__ import annotations

import json
import os
from typing import List

import azure.functions as func

from src.shared import (
    cosmos_container,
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
from src.functions.usac import (
    build_credit_merge,
    build_frn_merge,
    build_hcp_merge,
    credit_merge_params,
    extract_frn_records,
    extract_hcp_records,
    frn_merge_params,
    hcp_merge_params,
    normalize_usac_rows,
    parse_usac_file,
)


bp = func.Blueprint()

_TAG = "IngestUSAC"
_ALLOWED_BLOB_SUFFIX = ".blob.core.windows.net"
_DEFAULT_CONTAINER = "sa-usac"
_COSMOS_CONTAINER_NAME = "usac-credits"

_SCHEMA = json.loads(
    (
        __import__("pathlib").Path(__file__).parent
        / "schemas"
        / "ingest_usac_event.json"
    ).read_text(encoding="utf-8")
)


def _required_path_prefix() -> str:
    container = (
        os.environ.get("USAC_CONTAINER") or _DEFAULT_CONTAINER
    ).strip("/")
    return f"{container}/incoming/"


def _is_allowed_blob_url(url: str) -> bool:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    if not parsed.hostname or not parsed.hostname.endswith(
        _ALLOWED_BLOB_SUFFIX
    ):
        return False
    # Restrict to expected storage account when configured
    blob_account = os.environ.get("BLOB_ACCOUNT_NAME")
    if blob_account:
        expected_host = f"{blob_account}{_ALLOWED_BLOB_SUFFIX}"
        if parsed.hostname != expected_host:
            return False
    path = parsed.path.lstrip("/")
    return path.startswith(_required_path_prefix())


@bp.function_name(name="sa_sub_bridge_usac")
@bp.event_hub_message_trigger(
    arg_name="events",
    event_hub_name="%USAC_EVENT_HUB_NAME%",
    connection="USAC_EVENT_HUB_LISTEN_CONNECTION",
    consumer_group="%USAC_EVENT_HUB_CONSUMER_GROUP%",
    cardinality=func.Cardinality.MANY,
)
def main(events: List[func.EventHubEvent]) -> None:
    pending = []
    source_hub = os.environ.get("USAC_EVENT_HUB_NAME", "")

    for event in events:
        sequence_number = getattr(event, "sequence_number", None)
        try:
            payload = json.loads(event.get_body().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error(
                "usac_parse_error",
                exc=exc,
                sequence_number=sequence_number,
            )
            send_to_dlq(
                original_payload={},
                source_pipeline="bridge_usac",
                original_hub=source_hub,
                failure_reason=f"unparseable body: {exc}",
                sequence_number=sequence_number,
            )
            continue

        if not isinstance(payload, dict):
            log_error(
                "usac_invalid_type",
                sequence_number=sequence_number,
                actual_type=type(payload).__name__,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="bridge_usac",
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
                "usac_schema_violation",
                sequence_number=sequence_number,
                reason=schema_error,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="bridge_usac",
                original_hub=source_hub,
                failure_reason=f"schema_violation: {schema_error}",
                sequence_number=sequence_number,
            )
            continue

        try:
            prepared = _prepare_event(payload)
        except Exception as exc:
            log_error(
                "usac_prepare_error",
                document_id=payload.get("document_id"),
                exc=exc,
                error=str(exc),
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="bridge_usac",
                original_hub=source_hub,
                failure_reason=f"prepare_failed: {exc}",
                sequence_number=sequence_number,
            )
            continue

        if prepared is not None:
            prepared["sequence_number"] = sequence_number
            pending.append(prepared)

    if not pending:
        return

    try:
        conn = get_snowflake_connection()
    except Exception as exc:
        log_error("usac_connection_error", exc=exc, error=str(exc))
        raise

    try:
        cursor = conn.cursor()
        try:
            frn_sql = build_frn_merge()
            hcp_sql = build_hcp_merge()
            credit_sql = build_credit_merge()

            for item in pending:
                payload = item["payload"]
                token = resume_trace_context(payload)
                try:
                    with start_consumer_span(
                        "bridge_usac.write_event",
                        attributes={
                            "messaging.system": "eventhubs",
                            "sa.document_id": payload.get("document_id"),
                        },
                    ):
                        try:
                            _write_to_snowflake(
                                cursor,
                                frn_sql,
                                hcp_sql,
                                credit_sql,
                                item["frn_records"],
                                item["hcp_records"],
                                item["credit_records"],
                            )
                        except Exception as exc:
                            log_error(
                                "usac_snowflake_write_error",
                                document_id=payload.get("document_id"),
                                exc=exc,
                                error=str(exc),
                                error_type=type(exc).__name__,
                            )
                            send_to_dlq(
                                original_payload=payload,
                                source_pipeline="bridge_usac",
                                original_hub=source_hub,
                                failure_reason=f"snowflake_write: {exc}",
                                sequence_number=item.get(
                                    "sequence_number"
                                ),
                            )
                            continue

                        try:
                            _write_cosmos_credits(
                                payload, item["credit_records"]
                            )
                        except Exception as exc:
                            log_error(
                                "usac_cosmos_write_error_batch",
                                document_id=payload.get("document_id"),
                                exc=exc,
                                error=str(exc),
                            )
                            send_to_dlq(
                                original_payload=payload,
                                source_pipeline="bridge_usac",
                                original_hub=source_hub,
                                failure_reason=f"cosmos_write: {exc}",
                                sequence_number=item.get(
                                    "sequence_number"
                                ),
                            )
                            continue

                        _move_to_processed(payload)

                        log_info(
                            "usac_bridged",
                            event="usac_bridged",
                            document_id=payload.get("document_id"),
                            source_file=payload.get("source_file_name"),
                            frn_count=len(item["frn_records"]),
                            hcp_count=len(item["hcp_records"]),
                            credit_count=len(item["credit_records"]),
                        )
                finally:
                    detach_trace_context(token)
        finally:
            cursor.close()
    finally:
        conn.close()


def _prepare_event(payload: dict) -> dict | None:
    blob_path = payload.get("blob_path")
    if not blob_path or not _is_allowed_blob_url(blob_path):
        raise ValueError(
            f"blob_path missing or rejected: {blob_path!r}"
        )

    blob_bytes = download_blob_bytes(blob_path)
    file_type = payload.get("file_type") or "csv"
    source_file_name = payload.get("source_file_name") or ""

    raw_rows = parse_usac_file(blob_bytes, file_type)
    credit_records = normalize_usac_rows(raw_rows, source_file_name)

    if not credit_records:
        log_info(
            "usac_empty_file",
            document_id=payload.get("document_id"),
            source_file=source_file_name,
        )
        return None

    frn_records = extract_frn_records(credit_records)
    hcp_records = extract_hcp_records(credit_records)

    return {
        "payload": payload,
        "credit_records": credit_records,
        "frn_records": frn_records,
        "hcp_records": hcp_records,
    }


def _write_to_snowflake(
    cursor,
    frn_sql: str,
    hcp_sql: str,
    credit_sql: str,
    frn_records: list,
    hcp_records: list,
    credit_records: list,
) -> None:
    # Write dimension tables first (FK targets)
    for frn in frn_records:
        cursor.execute(frn_sql, frn_merge_params(frn))

    for hcp in hcp_records:
        cursor.execute(hcp_sql, hcp_merge_params(hcp))

    # Write fact table
    for credit in credit_records:
        cursor.execute(credit_sql, credit_merge_params(credit))


def _write_cosmos_credits(payload: dict, credit_records: list) -> None:
    from datetime import datetime, timezone

    ingested_at = datetime.now(timezone.utc).isoformat()

    try:
        with cosmos_container(_COSMOS_CONTAINER_NAME) as container:
            for record in credit_records:
                carrier_name = (record.get("carrier_name") or "").strip()
                if not carrier_name:
                    continue

                doc = {
                    "id": record["source_row_hash"],
                    "vendor_name": carrier_name,
                    "credit_type": record.get("credit_type"),
                    "credit_amount": float(record["credit_amount"]) if record.get("credit_amount") else None,
                    "check_or_invoice_date": record.get("check_or_invoice_date"),
                    "credit_comment": record.get("credit_comment"),
                    "frn_number": record.get("frn_number"),
                    "frn_seq": record.get("frn_seq"),
                    "hcp_no": record.get("hcp_no"),
                    "hcp_name": record.get("hcp_name"),
                    "new_circuit_status": record.get("new_circuit_status"),
                    "carrier_name": carrier_name,
                    "circuit_account_number": record.get("circuit_account_number"),
                    "circuit_number": record.get("circuit_number"),
                    "circuit_description": record.get("circuit_description"),
                    "source_file": record.get("source_file"),
                    "source_fy": record.get("source_fy"),
                    "ingested_at": ingested_at,
                }
                try:
                    container.upsert_item(doc)
                except Exception as exc:
                    log_error(
                        "usac_cosmos_write_error",
                        source_row_hash=record["source_row_hash"],
                        document_id=payload.get("document_id"),
                        exc=exc,
                    )
                    raise
    except Exception as exc:
        log_error(
            "usac_cosmos_connection_error",
            document_id=payload.get("document_id"),
            exc=exc,
        )


def _move_to_processed(payload: dict) -> None:
    blob_url = payload.get("blob_path")
    if not blob_url:
        return

    if not _is_allowed_blob_url(blob_url):
        log_error(
            "usac_move_rejected_url",
            document_id=payload.get("document_id"),
            url=str(blob_url).split("?")[0],
        )
        return

    from urllib.parse import unquote, urlparse
    import posixpath

    parsed = urlparse(blob_url)
    path_parts = parsed.path.lstrip("/").split("/", 1)
    if len(path_parts) < 2:
        return

    source_path = unquote(path_parts[1])
    if not source_path.startswith("incoming/"):
        return

    # Flatten into processed/<timestamp>_<filename> -- strip the emailID
    # subfolder inserted by the email microservice
    # (incoming/<emailID>/<filename>). A UTC timestamp prefix avoids
    # overwrites when different emails carry the same attachment name.
    from datetime import datetime, timezone

    filename = posixpath.basename(source_path)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest_path = f"processed/{ts}_{filename}"
    try:
        move_blob(blob_url, dest_path)
        log_info(
            "usac_moved",
            document_id=payload.get("document_id"),
            source=source_path,
            destination=dest_path,
        )
    except Exception as exc:
        log_error(
            "usac_move_failed",
            document_id=payload.get("document_id"),
            source=source_path,
            destination=dest_path,
            exc=exc,
        )
