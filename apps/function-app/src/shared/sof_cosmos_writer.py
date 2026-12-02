from datetime import datetime, timezone
from urllib.parse import urlparse

from src.shared import log_info, upsert_cosmos_document

_CONTAINER_NAME = "service-orders"
_EXCLUDED_KEYS = {
    "tags",
    "trace_carrier",
    "_trace",
    "result_blob_url",
    "result_blob_path",
    "blob_path",
    "source_file_name",
    "so_id",
}
_TRAILING_KEYS = {
    "service_count",
    "status",
    "ingested_at",
    "url_attachments",
    "services",
    "warnings",
}


def _build_processed_pdf_url(blob_path: str) -> str:
    if not blob_path:
        return ""
    parsed = urlparse(blob_path)
    path = parsed.path.lstrip("/")
    if "incoming/pdf/" in path:
        processed_path = path.replace("incoming/pdf/", "processed/pdf/", 1)
    else:
        processed_path = path
    return f"{parsed.scheme}://{parsed.netloc}/{processed_path}"


def _build_json_url(blob_path: str, document_id: str, vendor_name: str) -> str:
    if not blob_path or not document_id or not vendor_name:
        return ""
    parsed = urlparse(blob_path)
    container = parsed.path.lstrip("/").split("/", 1)[0]
    return (
        f"{parsed.scheme}://{parsed.netloc}/{container}"
        f"/processed/pdf-json/{vendor_name}/{document_id}.json"
    )


def build_cosmos_document(payload: dict) -> dict:
    so_id = payload.get("so_id", "")
    vendor_name = payload.get("vendor_name", "")
    document_id = payload.get("document_id", "")
    blob_path = payload.get("blob_path", "")
    services = payload.get("services") or []
    warnings = payload.get("warnings") or []

    doc = {
        "id": so_id,
        "document_id": document_id,
        "vendor_name": vendor_name,
    }

    for k, v in payload.items():
        if k in _EXCLUDED_KEYS or k in _TRAILING_KEYS or k in ("document_id", "vendor_name"):
            continue
        doc[k] = v

    doc["service_count"] = len(services)
    doc["status"] = "active"
    doc["ingested_at"] = datetime.now(timezone.utc).isoformat()
    doc["url_attachments"] = {
        "pdf": _build_processed_pdf_url(blob_path),
        "json": _build_json_url(blob_path, document_id, vendor_name),
    }
    doc["services"] = services
    doc["warnings"] = warnings
    return doc


def write_sof_to_cosmos(payload: dict) -> None:
    document = build_cosmos_document(payload)
    upsert_cosmos_document(_CONTAINER_NAME, document)
    log_info(
        "sof_cosmos_written",
        so_id=document.get("id", ""),
        vendor_name=document.get("vendor_name", ""),
        document_id=document.get("document_id", ""),
    )
