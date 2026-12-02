from datetime import datetime, timezone
from urllib.parse import urlparse

from src.shared import log_info, upsert_cosmos_document


_CONTAINER_NAME = "service-orders"
_REQUIRED_FIELDS = (
    "circuit_id",
    "negotiated_price",
    "service_type",
    "address",
    "vendor_name",
    "effective_date",
)
_LINEAGE_FIELDS = (
    "source_system",
    "source_account",
    "source_container",
    "source_blob_name",
    "source_blob_path",
    "source_blob_etag",
    "source_file_name",
    "extraction_method",
    "prompt_version",
    "facility_site_code",
)


def _build_processed_pdf_url(blob_path: str) -> str:
    if not blob_path:
        return ""
    parsed = urlparse(blob_path)
    path = parsed.path.lstrip("/")
    if "incoming/pdf/" in path:
        path = path.replace("incoming/pdf/", "processed/pdf/", 1)
    return f"{parsed.scheme}://{parsed.netloc}/{path}"


def _build_json_url(blob_path: str, document_id: str, vendor_slug: str) -> str:
    if not blob_path or not document_id or not vendor_slug:
        return ""
    parsed = urlparse(blob_path)
    container = parsed.path.lstrip("/").split("/", 1)[0]
    return (
        f"{parsed.scheme}://{parsed.netloc}/{container}"
        f"/processed/pdf-json/{vendor_slug}/{document_id}.json"
    )


def _is_missing_required(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def _validate_record(record: dict) -> None:
    if not isinstance(record, dict):
        raise ValueError(
            f"canonical_service_order_must_be_object: {type(record).__name__}"
        )
    for field in _REQUIRED_FIELDS:
        if _is_missing_required(record.get(field)):
            raise ValueError(f"missing_required_field: {field}")


def build_service_order_documents(payload: dict) -> list[dict]:
    records = payload.get("canonical_service_orders")
    if not records:
        raise ValueError("missing_canonical_service_orders")
    if not isinstance(records, list):
        raise ValueError("canonical_service_orders_must_be_list")

    ingested_at = datetime.now(timezone.utc).isoformat()
    document_id = payload.get("document_id", "")
    vendor_slug = payload.get("vendor_name", "")
    blob_path = payload.get("blob_path", "")
    warnings = payload.get("warnings") or []
    docs = []

    for record in records:
        _validate_record(record)
        doc = {
            "id": record["circuit_id"],
            "circuit_id": record["circuit_id"],
            "negotiated_price": record["negotiated_price"],
            "service_type": record["service_type"],
            "address": record["address"],
            "vendor_name": record["vendor_name"],
            "effective_date": record["effective_date"],
            "document_id": document_id,
            "status": "active",
            "ingested_at": ingested_at,
            "url_attachments": {
                "pdf": _build_processed_pdf_url(blob_path),
                "json": _build_json_url(blob_path, document_id, vendor_slug),
            },
            "warnings": warnings,
        }
        for field in _LINEAGE_FIELDS:
            if field in payload:
                doc[field] = payload[field]
        docs.append(doc)

    return docs


def write_service_orders_to_cosmos(payload: dict) -> int:
    documents = build_service_order_documents(payload)
    for document in documents:
        upsert_cosmos_document(_CONTAINER_NAME, document)
        log_info(
            "service_order_cosmos_written",
            circuit_id=document.get("circuit_id", ""),
            vendor_name=document.get("vendor_name", ""),
            document_id=document.get("document_id", ""),
        )
    return len(documents)
