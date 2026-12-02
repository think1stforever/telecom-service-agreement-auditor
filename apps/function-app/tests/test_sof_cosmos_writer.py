from unittest.mock import patch

from src.shared.sof_cosmos_writer import build_cosmos_document, write_sof_to_cosmos


VALID_PAYLOAD = {
    "tags": ["SOFExtracted"],
    "so_id": "2025-10002",
    "document_id": "00000000-0000-0000-0000-000000000001",
    "vendor_name": "example-vendor",
    "blob_path": "https://exampleaccount.blob.core.windows.net/sa-orderforms/incoming/pdf/example-vendor/sof.pdf",
    "source_file_name": "sof.pdf",
    "extraction_method": "llm",
    "prompt_version": "sof-v1.0",
    "provider": "Example Vendor LLC",
    "customer": "Example Customer",
    "order_type": "New",
    "effective_date": "2022-10-04",
    "term_months": 60,
    "ethernet_mrc": 78130,
    "ethernet_nrc": 0,
    "internet_mrc": 75550,
    "internet_nrc": 0,
    "total_mrc": 12000,
    "total_nrc": 0,
    "currency": "USD",
    "services": [
        {"service_family": "Ethernet", "mrc": 1645, "nrc": 0,
         "location_a": {"raw_address": "123 Example St"}},
    ],
    "warnings": ["test warning"],
}


def test_build_cosmos_document_sets_id_to_so_id():
    doc = build_cosmos_document(VALID_PAYLOAD)
    assert doc["id"] == "2025-10002"
    assert "so_id" not in doc


def test_build_cosmos_document_includes_all_top_level_fields():
    doc = build_cosmos_document(VALID_PAYLOAD)
    assert doc["vendor_name"] == "example-vendor"
    assert doc["document_id"] == "00000000-0000-0000-0000-000000000001"
    assert doc["provider"] == "Example Vendor LLC"
    assert doc["customer"] == "Example Customer"
    assert doc["order_type"] == "New"
    assert doc["effective_date"] == "2022-10-04"
    assert doc["term_months"] == 60
    assert doc["ethernet_mrc"] == 78130
    assert doc["ethernet_nrc"] == 0
    assert doc["internet_mrc"] == 75550
    assert doc["internet_nrc"] == 0
    assert doc["total_mrc"] == 12000
    assert doc["total_nrc"] == 0
    assert doc["currency"] == "USD"
    assert doc["extraction_method"] == "llm"
    assert doc["prompt_version"] == "sof-v1.0"


def test_build_cosmos_document_excludes_blob_path_and_source_file_name():
    doc = build_cosmos_document(VALID_PAYLOAD)
    assert "blob_path" not in doc
    assert "source_file_name" not in doc


def test_build_cosmos_document_excludes_routing_keys():
    payload = {
        **VALID_PAYLOAD,
        "trace_carrier": {"traceparent": "00-abc-def-01"},
        "_trace": {"traceparent": "00-0000000000000000-0000000000000001-03"},
        "result_blob_url": "https://example.blob.core.windows.net/sa-orderforms/processed/pdf-json/vendor/doc.json",
        "result_blob_path": "sa-orderforms/processed/pdf-json/vendor/doc.json",
    }
    doc = build_cosmos_document(payload)
    assert "tags" not in doc
    assert "trace_carrier" not in doc
    assert "_trace" not in doc
    assert "result_blob_url" not in doc
    assert "result_blob_path" not in doc
    assert "blob_path" not in doc
    assert "source_file_name" not in doc


def test_build_cosmos_document_preserves_unexpected_fields():
    payload = {**VALID_PAYLOAD, "custom_field": "extra_value"}
    doc = build_cosmos_document(payload)
    assert doc["custom_field"] == "extra_value"


def test_build_cosmos_document_includes_services():
    doc = build_cosmos_document(VALID_PAYLOAD)
    assert len(doc["services"]) == 1
    assert doc["services"][0]["service_family"] == "Ethernet"
    assert doc["services"][0]["location_a"]["raw_address"] == "123 Example St"


def test_build_cosmos_document_includes_warnings():
    doc = build_cosmos_document(VALID_PAYLOAD)
    assert doc["warnings"] == ["test warning"]


def test_build_cosmos_document_service_count():
    doc = build_cosmos_document(VALID_PAYLOAD)
    assert doc["service_count"] == 1


def test_build_cosmos_document_status_is_active():
    doc = build_cosmos_document(VALID_PAYLOAD)
    assert doc["status"] == "active"


def test_build_cosmos_document_has_ingested_at():
    doc = build_cosmos_document(VALID_PAYLOAD)
    assert "ingested_at" in doc
    assert "T" in doc["ingested_at"]


def test_build_cosmos_document_url_attachments_pdf_uses_processed():
    doc = build_cosmos_document(VALID_PAYLOAD)
    assert "processed/pdf/example-vendor/sof.pdf" in doc["url_attachments"]["pdf"]
    assert "incoming" not in doc["url_attachments"]["pdf"]


def test_build_cosmos_document_url_attachments_json():
    doc = build_cosmos_document(VALID_PAYLOAD)
    expected = "processed/pdf-json/example-vendor/00000000-0000-0000-0000-000000000001.json"
    assert expected in doc["url_attachments"]["json"]


def test_build_cosmos_document_url_preserves_netloc():
    doc = build_cosmos_document(VALID_PAYLOAD)
    expected_host = "https://exampleaccount.blob.core.windows.net/"
    assert doc["url_attachments"]["pdf"].startswith(expected_host)
    assert doc["url_attachments"]["json"].startswith(expected_host)


def test_build_cosmos_document_json_url_empty_when_missing_fields():
    payload = {**VALID_PAYLOAD, "document_id": "", "vendor_name": ""}
    doc = build_cosmos_document(payload)
    assert doc["url_attachments"]["json"] == ""


def test_build_cosmos_document_null_services_yields_empty_list():
    payload = {**VALID_PAYLOAD, "services": None}
    doc = build_cosmos_document(payload)
    assert doc["services"] == []
    assert doc["service_count"] == 0


def test_build_cosmos_document_null_warnings_yields_empty_list():
    payload = {**VALID_PAYLOAD, "warnings": None}
    doc = build_cosmos_document(payload)
    assert doc["warnings"] == []


@patch("src.shared.sof_cosmos_writer.upsert_cosmos_document")
def test_write_sof_to_cosmos_calls_upsert(mock_upsert):
    write_sof_to_cosmos(VALID_PAYLOAD)

    mock_upsert.assert_called_once()
    container_name = mock_upsert.call_args[0][0]
    upserted_doc = mock_upsert.call_args[0][1]
    assert container_name == "service-orders"
    assert upserted_doc["id"] == "2025-10002"
    assert upserted_doc["vendor_name"] == "example-vendor"


@patch("src.shared.sof_cosmos_writer.upsert_cosmos_document")
def test_write_sof_to_cosmos_upsert_same_so_id_overwrites(mock_upsert):
    write_sof_to_cosmos(VALID_PAYLOAD)
    write_sof_to_cosmos(VALID_PAYLOAD)

    assert mock_upsert.call_count == 2
    first_doc = mock_upsert.call_args_list[0][0][1]
    second_doc = mock_upsert.call_args_list[1][0][1]
    assert first_doc["id"] == second_doc["id"]
