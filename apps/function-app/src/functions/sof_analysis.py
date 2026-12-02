import json
import os
from typing import Any, List, Tuple

import azure.functions as func
from azure.storage.blob import ContentSettings

from src.shared import (
    detach_trace_context,
    download_blob_bytes,
    get_azure_credential,
    get_blob_service_client,
    log_error,
    log_info,
    require_env,
    resume_trace_context,
    send_to_dlq,
    start_consumer_span,
)
from src.shared.pdf_extract import prepare_pdf
from src.shared.di_extract import (
    DIError,
    analyze_pdf,
    analyze_result_to_text,
    di_configured,
    load_di_config_from_env,
)
from src.shared.payload_validation import validate_payload

bp = func.Blueprint()

_SCHEMA = json.loads(
    (
        __import__("pathlib").Path(__file__).parent
        / "schemas"
        / "sof_analysis_event.json"
    ).read_text(encoding="utf-8")
)

PROMPT_VERSION = "sof-v1.0"
_SOURCE_METADATA_KEYS = {
    "source_system",
    "source_account",
    "source_container",
    "source_blob_name",
    "source_blob_path",
    "source_blob_etag",
    "facility_site_code",
}


_SYSTEM_PROMPT = (
    f"PROMPT_VERSION: {PROMPT_VERSION}\n"
    "Role: Extract structured contracted terms from a Apex Fiber Service Order Form (SOF) PDF. "
    "Return ONLY a JSON object that conforms to the provided JSON Schema. No prose, no markdown.\n\n"
    "PDF input:\n"
    "- PDFs are parsed with Azure Document Intelligence (prebuilt-layout) and arrive as layout text "
    "with tables preserved.\n"
    "- If Document Intelligence is unavailable, extracted page text (--- page N --- sections) or page "
    "images (for scanned PDFs) are provided instead.\n\n"
    "Extraction rules:\n"
    "- so_id: The service order number / SOF identifier.\n"
    "- provider: The vendor/provider name (e.g. Apex Fiber Networks LLC).\n"
    "- customer: The customer/buyer name.\n"
    "- order_type: New, Renewal, Amendment, etc. when shown.\n"
    "- effective_date: Service order effective date (ISO 8601 YYYY-MM-DD).\n"
    "- term_months: Contract term length in months.\n"
    "- ethernet_mrc / ethernet_nrc / internet_mrc / internet_nrc: Per-service-type recurring and "
    "non-recurring charges when broken out.\n"
    "- total_mrc: Total monthly recurring charge (required).\n"
    "- total_nrc: Total non-recurring charge.\n"
    "- services[]: One entry per circuit/service line with service_family, product_type, "
    "bandwidth_mbps, mrc, nrc, service_level, handoff_a, handoff_z, ip_block, and location_a/location_z.\n"
    "- location_a / location_z: Endpoint addresses (raw_address required when a location is present).\n"
    "- canonical_service_orders[]: One entry per contracted circuit for Cosmos DB. "
    "Set circuit_id to the carrier circuit/service identifier, negotiated_price to the contracted "
    "recurring monthly charge for that circuit, service_type to the contracted product/service type, "
    "address to the service location address, vendor_name to the provider/vendor name, and "
    "effective_date to the order or circuit effective date in ISO 8601 YYYY-MM-DD format.\n"
    "Only include canonical_service_orders records when all required canonical fields are found; "
    "otherwise leave the array empty or omit that circuit and add a warning so downstream validation "
    "can route incomplete extractions to the DLQ.\n"
    "Add a warning for any field that could not be found or was inferred."
)


def _load_schema() -> dict:
    schema_path = os.path.join(os.path.dirname(__file__), "sof_llm_schema.json")
    with open(schema_path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _openai_client_and_deployment() -> Tuple[Any, str]:
    from azure.keyvault.secrets import SecretClient
    from openai import AzureOpenAI

    endpoint = require_env("OPENAI_ENDPOINT")
    deployment = require_env("OPENAI_DEPLOYMENT_NAME")
    secret_name = require_env("OPENAI_KEY_SECRET_NAME")
    kv_url = require_env("KEYVAULT_URL")

    credential = get_azure_credential()
    api_key = SecretClient(vault_url=kv_url, credential=credential).get_secret(secret_name).value
    client = AzureOpenAI(api_key=api_key, azure_endpoint=endpoint, api_version="2024-08-01-preview")
    return client, deployment


def _build_user_content(extracted_text: str, page_images: List[str]) -> Any:
    text_block = (
        f"PROMPT_VERSION: {PROMPT_VERSION}\n"
        "Service Order Form (application/pdf):\n"
        f"--- sof.pdf ---\n{extracted_text}\n\n"
        "Extract the SOF fields matching the JSON Schema."
    )
    if not page_images:
        return text_block
    blocks: List[dict] = [{"type": "text", "text": text_block}]
    for idx, b64 in enumerate(page_images, start=1):
        blocks.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64}", "detail": "high"},
            }
        )
        blocks.append(
            {
                "type": "text",
                "text": f"--- sof.pdf page {idx} (image-based PDF; read data from image) ---",
            }
        )
    return blocks


def _build_di_user_content(pdf_bytes: bytes) -> str:
    config = load_di_config_from_env()
    analyze_result = analyze_pdf(pdf_bytes, config=config)
    di_text = analyze_result_to_text(analyze_result)
    return (
        f"PROMPT_VERSION: {PROMPT_VERSION}\n"
        "Service Order Form (Document Intelligence prebuilt-layout extraction):\n"
        f"--- sof.pdf ---\n{di_text}\n\n"
        "Extract the SOF fields matching the JSON Schema."
    )


def _call_llm(client: Any, deployment: str, schema: dict, user_content: Any) -> dict:
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "sof_extraction",
            "strict": True,
            "schema": schema,
        },
    }

    response = client.chat.completions.create(
        model=deployment,
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        response_format=response_format,
        timeout=300.0,
    )

    if not response.choices:
        raise RuntimeError("Azure OpenAI returned no choices")
    choice = response.choices[0]
    refusal = getattr(choice.message, "refusal", None)
    if refusal:
        raise RuntimeError(f"Model refused: {refusal}")
    content = getattr(choice.message, "content", None)
    if not content:
        raise RuntimeError("Azure OpenAI returned empty content")
    return json.loads(str(content))


def _build_extraction_content(pdf_bytes: bytes) -> Any:
    if di_configured():
        try:
            return _build_di_user_content(pdf_bytes)
        except DIError as exc:
            log_error(
                "sof_analysis_di_failed_fallback",
                exc=exc,
                error_code=exc.code,
                error=exc.message,
            )
    else:
        log_info("sof_analysis_di_not_configured_fallback")
    _kind, extracted_text, page_images = prepare_pdf(pdf_bytes)
    return _build_user_content(extracted_text, page_images)


def _extract_sof(pdf_bytes: bytes) -> dict:
    client, deployment = _openai_client_and_deployment()
    schema = _load_schema()
    user_content = _build_extraction_content(pdf_bytes)
    return _call_llm(client, deployment, schema, user_content)


def _safe_path_segment(value: str) -> str:
    """Validate that a value is a safe single path segment (no traversal)."""
    if "/" in value or "\\" in value or ".." in value:
        raise ValueError(f"Unsafe path segment: {value!r}")
    return value


def _source_metadata(payload: dict) -> dict:
    return {key: payload[key] for key in _SOURCE_METADATA_KEYS if key in payload}


def _publish_result(payload: dict, extracted: dict) -> str:
    account_name = require_env("BLOB_ACCOUNT_NAME")
    container = require_env("SA_ORDERFORMS_CONTAINER")
    vendor_name = payload.get("vendor_name")
    document_id = payload.get("document_id")

    if not vendor_name or not document_id:
        raise ValueError(
            f"vendor_name and document_id are required for blob path: "
            f"vendor_name={vendor_name!r}, document_id={document_id!r}"
        )

    vendor_name = _safe_path_segment(vendor_name)
    document_id = _safe_path_segment(document_id)

    result_event = {
        "tags": ["sof_analysis_result"],
        "document_id": document_id,
        "vendor_name": vendor_name,
        "blob_path": payload.get("blob_path"),
        "source_file_name": payload.get("source_file_name"),
        "extraction_method": "llm",
        "prompt_version": PROMPT_VERSION,
        **_source_metadata(payload),
        **extracted,
    }

    blob_path = f"processed/pdf-json/{vendor_name}/{document_id}.json"
    blob_service = get_blob_service_client(account_name)
    blob_client = blob_service.get_container_client(container).get_blob_client(blob_path)
    blob_client.upload_blob(
        json.dumps(result_event, default=str),
        overwrite=True,
        content_settings=ContentSettings(content_type="application/json"),
    )
    return blob_path


@bp.function_name(name="sa_sub_sof_analysis")
@bp.event_hub_message_trigger(
    arg_name="events",
    event_hub_name="%SOF_ANALYSIS_EH_NAME%",
    connection="SOF_ANALYSIS_EH_LISTEN_CONNECTION",
    consumer_group="cg-sof-llm",
    cardinality=func.Cardinality.MANY,
)
def main(events: List[func.EventHubEvent]) -> None:
    source_hub = os.environ.get("SOF_ANALYSIS_EH_NAME", "")
    for event in events:
        try:
            payload = json.loads(event.get_body().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_error(
                "sof_analysis_parse_error",
                exc=exc,
                sequence_number=getattr(event, "sequence_number", None),
            )
            send_to_dlq(
                original_payload={},
                source_pipeline="sof_analysis",
                original_hub=source_hub,
                failure_reason=f"unparseable body: {exc}",
                sequence_number=getattr(event, "sequence_number", None),
            )
            continue

        if not isinstance(payload, dict):
            log_error(
                "sof_analysis_invalid_type",
                sequence_number=getattr(event, "sequence_number", None),
                actual_type=type(payload).__name__,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof_analysis",
                original_hub=source_hub,
                failure_reason=f"invalid payload type: {type(payload).__name__}",
                sequence_number=getattr(event, "sequence_number", None),
            )
            continue

        valid, schema_error = validate_payload(payload, _SCHEMA)
        if not valid:
            log_error(
                "sof_analysis_schema_violation",
                sequence_number=getattr(event, "sequence_number", None),
                reason=schema_error,
            )
            send_to_dlq(
                original_payload=payload,
                source_pipeline="sof_analysis",
                original_hub=source_hub,
                failure_reason=f"schema_violation: {schema_error}",
                sequence_number=getattr(event, "sequence_number", None),
            )
            continue

        token = resume_trace_context(payload)
        try:
            with start_consumer_span(
                "sof_analysis.process_event",
                attributes={
                    "messaging.system": "eventhubs",
                    "messaging.source.name": source_hub,
                    "sa.document_id": payload.get("document_id"),
                    "sa.tags": ",".join(payload.get("tags") or []),
                },
            ):
                tags = payload.get("tags", [])
                if "sof_analysis" not in tags:
                    continue

                document_id = payload.get("document_id")
                blob_path = payload.get("blob_path")

                if not blob_path:
                    log_error("sof_analysis_missing_blob_path", document_id=document_id)
                    continue

                try:
                    pdf_bytes = download_blob_bytes(blob_path)
                    extracted = _extract_sof(pdf_bytes)
                    result_blob_path = _publish_result(payload, extracted)
                    log_info(
                        "sof_analysis_completed",
                        document_id=document_id,
                        services_extracted=len(extracted.get("services", [])),
                        result_blob_path=result_blob_path,
                    )
                except Exception as exc:
                    log_error(
                        "sof_analysis_failed",
                        document_id=document_id,
                        exc=exc,
                    )
                    send_to_dlq(
                        original_payload=payload,
                        source_pipeline="sof_analysis",
                        original_hub=source_hub,
                        failure_reason=str(exc),
                        sequence_number=getattr(event, "sequence_number", None),
                    )
                    continue
        finally:
            detach_trace_context(token)
