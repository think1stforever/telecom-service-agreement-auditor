import json
import re
import uuid

import azure.functions as func
from azure.core.exceptions import ResourceExistsError
from azure.storage.blob import ContentSettings

from src.shared import (
    get_blob_service_client,
    require_env,
    log_info,
    log_error,
    start_producer_span,
)


bp = func.Blueprint()

_MAX_PDF_BYTES = 50 * 1024 * 1024


def sanitize_vendor_name(vendor):
    if not vendor:
        return None
    slug = vendor.strip().lower().replace(" ", "-")
    slug = re.sub(r"[^a-z0-9._-]", "", slug)
    slug = slug.strip("._-")
    if not slug or ".." in slug:
        return None
    return slug


def build_orderform_blob_path(vendor_slug, filename):
    safe_name = re.split(r"[\\/]", (filename or "").strip())[-1]
    return f"incoming/pdf/{vendor_slug}/{safe_name}"


def _error(message, status, run_id=None):
    payload = {"error": message}
    if run_id:
        payload["run_id"] = run_id
    return func.HttpResponse(
        json.dumps(payload), status_code=status, mimetype="application/json"
    )


@bp.function_name(name="sa_sub_upload_orderform")
@bp.route(
    route="sa_sub_upload_orderform",
    methods=["POST"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
def main(req: func.HttpRequest) -> func.HttpResponse:
    run_id = str(uuid.uuid4())

    with start_producer_span("upload_orderform", attributes={"sa.run_id": run_id}):
        vendor = sanitize_vendor_name(req.params.get("vendor_name"))
        if not vendor:
            return _error("Missing or invalid vendor_name", 400)

        filename = (req.params.get("file_name") or "").strip()
        if not filename.lower().endswith(".pdf"):
            return _error(
                "file_name query parameter is required and must end with .pdf", 400
            )

        content_type = req.headers.get("Content-Type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/pdf":
            return _error("Content-Type must be application/pdf", 415)

        body = req.get_body()
        if not body:
            return _error("Empty request body", 400)
        if len(body) > _MAX_PDF_BYTES:
            return _error("PDF exceeds maximum allowed size", 413)

        blob_path = build_orderform_blob_path(vendor, filename)
        account_name = require_env("BLOB_ACCOUNT_NAME")
        container = require_env("SA_ORDERFORMS_CONTAINER")

        try:
            blob_service = get_blob_service_client(account_name)
            blob_client = blob_service.get_container_client(container).get_blob_client(
                blob_path
            )
            blob_client.upload_blob(
                body,
                overwrite=False,
                content_settings=ContentSettings(content_type="application/pdf"),
            )
        except ResourceExistsError:
            log_info(
                "orderform_upload_conflict",
                run_id=run_id,
                vendor=vendor,
                blob_path=blob_path,
            )
            return _error("An order form already exists at this path", 409)
        except Exception as exc:
            log_error(
                "upload_orderform_failed",
                run_id=run_id,
                vendor=vendor,
                blob_path=blob_path,
                exc=exc,
            )
            return _error("Failed to store order form", 500, run_id)

        log_info("orderform_uploaded", run_id=run_id, vendor=vendor, blob_path=blob_path)
        return func.HttpResponse(
            json.dumps(
                {"blob_path": blob_path, "container": container, "vendor_name": vendor}
            ),
            status_code=201,
            mimetype="application/json",
        )
