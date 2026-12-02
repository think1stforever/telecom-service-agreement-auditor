import os
import re
import uuid
from pathlib import PurePosixPath
from typing import Optional
from urllib.parse import quote

import azure.functions as func
from azure.storage.blob import ContentSettings

from src.shared import (
    get_blob_service_client,
    inject_trace_context,
    log_error,
    log_info,
    require_env,
    send_event_with_tags,
    send_to_dlq,
    start_producer_span,
)
from src.shared.pdf_extract import prepare_pdf


bp = func.Blueprint()

_VENDOR_SLUG = "apex-fiber"
_SOURCE_PIPELINE = "contract_store_scan"
_DEFAULT_BATCH_SIZE = 100
_CONTRACT_RE = re.compile(r"(^|[_\-\s])contract([_\-\s]|$)", re.IGNORECASE)
_SITE_CODE_RE = re.compile(r"^(?P<site_code>[^_]+)_Contract_", re.IGNORECASE)


def build_document_id(
    account_name: str,
    container_name: str,
    blob_name: str,
    etag: str,
) -> str:
    source_key = f"azure-blob://{account_name}/{container_name}/{blob_name}#{etag or ''}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, source_key))


def is_contract_store_attachment(blob_name: str) -> bool:
    return bool(_CONTRACT_RE.search(PurePosixPath(blob_name).name or ""))


def has_apex_fiber_filename_evidence(blob_name: str) -> bool:
    filename = PurePosixPath(blob_name).name.lower()
    compact = re.sub(r"[^a-z0-9]", "", filename)
    if "apexfiber" in compact:
        return True
    if "apex" in compact and "fiber" in compact:
        return True
    return bool(re.search(r"(^|[^a-z0-9])afn([^a-z0-9]|$)", filename))


def has_apex_fiber_content_evidence(text: str) -> bool:
    normalized = (text or "").lower()
    compact = re.sub(r"[^a-z0-9]", "", normalized)
    if "apexfiber" in compact:
        return True
    return "apex fiber" in normalized or "apex fiber networks" in normalized


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    return max(value, 1)


def _source_hub(account_name: str, container_name: str) -> str:
    return f"{account_name}/{container_name}"


def _source_blob_url(account_name: str, container_name: str, blob_name: str) -> str:
    encoded_name = quote(blob_name, safe="/")
    return f"https://{account_name}.blob.core.windows.net/{container_name}/{encoded_name}"


def _site_code(blob_name: str) -> Optional[str]:
    match = _SITE_CODE_RE.match(PurePosixPath(blob_name).name)
    return match.group("site_code") if match else None


def _safe_etag(blob) -> str:
    return str(getattr(blob, "etag", "") or "")


def _send_dlq(
    account_name: str,
    container_name: str,
    blob_name: str,
    reason: str,
    **extra,
) -> None:
    payload = {
        "source_account": account_name,
        "source_container": container_name,
        "source_blob_name": blob_name,
        **extra,
    }
    send_to_dlq(
        original_payload=payload,
        source_pipeline=_SOURCE_PIPELINE,
        original_hub=_source_hub(account_name, container_name),
        failure_reason=reason,
        sequence_number=None,
    )


def _result_exists(target_container, document_id: str) -> bool:
    result_path = f"processed/pdf-json/{_VENDOR_SLUG}/{document_id}.json"
    return bool(target_container.get_blob_client(result_path).exists())


def _extract_text_for_classification(pdf_bytes: bytes) -> str:
    _kind, text, _page_images = prepare_pdf(pdf_bytes)
    return text or ""


def _stage_pdf(target_container, document_id: str, pdf_bytes: bytes):
    staged_path = f"incoming/pdf/{_VENDOR_SLUG}/{document_id}.pdf"
    staged_client = target_container.get_blob_client(staged_path)
    staged_client.upload_blob(
        pdf_bytes,
        overwrite=True,
        content_settings=ContentSettings(content_type="application/pdf"),
    )
    return staged_client


def _publish_ingest_event(
    *,
    conn_str: str,
    hub_name: str,
    document_id: str,
    staged_blob_url: str,
    account_name: str,
    container_name: str,
    blob_name: str,
    etag: str,
) -> None:
    payload = inject_trace_context({
        "tags": ["IngestSOF"],
        "document_id": document_id,
        "vendor_name": _VENDOR_SLUG,
        "blob_path": staged_blob_url,
        "source_file_name": PurePosixPath(blob_name).name,
        "file_type": "pdf",
        "source_system": "contract_store",
        "source_account": account_name,
        "source_container": container_name,
        "source_blob_name": blob_name,
        "source_blob_path": _source_blob_url(account_name, container_name, blob_name),
        "source_blob_etag": etag,
        "facility_site_code": _site_code(blob_name),
    })
    send_event_with_tags(conn_str, hub_name, payload)


def _process_blob(blob, source_container, target_container, config: dict) -> bool:
    blob_name = str(getattr(blob, "name", "") or "")
    if not is_contract_store_attachment(blob_name):
        return False

    account_name = config["source_account"]
    container_name = config["source_container"]
    etag = _safe_etag(blob)

    if not blob_name.lower().endswith(".pdf"):
        _send_dlq(
            account_name,
            container_name,
            blob_name,
            "non_pdf_contract_attachment",
            source_blob_etag=etag,
        )
        return True

    document_id = build_document_id(account_name, container_name, blob_name, etag)
    if _result_exists(target_container, document_id):
        log_info(
            "contract_store_scan_skip_existing_result",
            document_id=document_id,
            source_blob_name=blob_name,
        )
        return True

    try:
        source_client = source_container.get_blob_client(blob_name)
        pdf_bytes = source_client.download_blob().readall()
    except Exception as exc:
        log_error(
            "contract_store_download_failed",
            document_id=document_id,
            source_blob_name=blob_name,
            exc=exc,
        )
        _send_dlq(
            account_name,
            container_name,
            blob_name,
            f"download_failed: {exc}",
            document_id=document_id,
            source_blob_etag=etag,
        )
        return True

    is_target_vendor = has_apex_fiber_filename_evidence(blob_name)
    if not is_target_vendor:
        try:
            text = _extract_text_for_classification(pdf_bytes)
            is_target_vendor = has_apex_fiber_content_evidence(text)
        except Exception as exc:
            log_error(
                "contract_store_parse_failed",
                document_id=document_id,
                source_blob_name=blob_name,
                exc=exc,
            )
            _send_dlq(
                account_name,
                container_name,
                blob_name,
                f"pdf_parse_failed: {exc}",
                document_id=document_id,
                source_blob_etag=etag,
            )
            return True

    if not is_target_vendor:
        log_info(
            "contract_store_scan_skip_non_target_vendor",
            document_id=document_id,
            source_blob_name=blob_name,
        )
        return True

    try:
        staged_client = _stage_pdf(target_container, document_id, pdf_bytes)
        _publish_ingest_event(
            conn_str=config["sof_eventhub_conn"],
            hub_name=config["sof_eventhub_name"],
            document_id=document_id,
            staged_blob_url=staged_client.url,
            account_name=account_name,
            container_name=container_name,
            blob_name=blob_name,
            etag=etag,
        )
        log_info(
            "contract_store_scan_published",
            document_id=document_id,
            source_blob_name=blob_name,
        )
    except Exception as exc:
        log_error(
            "contract_store_stage_or_publish_failed",
            document_id=document_id,
            source_blob_name=blob_name,
            exc=exc,
        )
        _send_dlq(
            account_name,
            container_name,
            blob_name,
            f"stage_or_publish_failed: {exc}",
            document_id=document_id,
            source_blob_etag=etag,
        )
    return True


def _load_config() -> dict:
    return {
        "source_account": require_env("CONTRACT_STORE_BLOB_ACCOUNT_NAME"),
        "source_container": require_env("CONTRACT_STORE_BLOB_CONTAINER_NAME"),
        "source_prefix": require_env("CONTRACT_STORE_PREFIX"),
        "batch_size": _int_env("CONTRACT_STORE_SCAN_BATCH_SIZE", _DEFAULT_BATCH_SIZE),
        "target_account": require_env("BLOB_ACCOUNT_NAME"),
        "target_container": require_env("SA_ORDERFORMS_CONTAINER"),
        "sof_eventhub_conn": require_env("SOF_EVENT_HUB_SEND_CONNECTION"),
        "sof_eventhub_name": require_env("SOF_EVENT_HUB_NAME"),
    }


@bp.function_name(name="sa_sub_contract_store_scan")
@bp.timer_trigger(
    arg_name="mytimer",
    schedule="%CONTRACT_STORE_SCAN_SCHEDULE%",
    run_on_startup=False,
    use_monitor=True,
)
def main(mytimer: func.TimerRequest) -> None:
    config = _load_config()
    with start_producer_span(
        "contract_store_scan",
        attributes={
            "messaging.system": "azureblob",
            "sa.source_account": config["source_account"],
            "sa.source_container": config["source_container"],
        },
    ):
        source_service = get_blob_service_client(config["source_account"])
        target_service = get_blob_service_client(config["target_account"])
        source_container = source_service.get_container_client(config["source_container"])
        target_container = target_service.get_container_client(config["target_container"])

        scanned = 0
        processed = 0
        for blob in source_container.list_blobs(name_starts_with=config["source_prefix"]):
            if scanned >= config["batch_size"]:
                break
            scanned += 1
            if _process_blob(blob, source_container, target_container, config):
                processed += 1

        log_info(
            "contract_store_scan_completed",
            scanned_count=scanned,
            processed_count=processed,
        )
