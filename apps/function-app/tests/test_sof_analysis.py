import json
from unittest.mock import MagicMock, patch


def _make_event(payload: dict, sequence_number: int = 1) -> MagicMock:
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


_EXTRACTED = {
    "so_id": "2025-10001",
    "provider": "Apex Fiber Networks LLC",
    "customer": "Meridian Health System",
    "total_mrc": 27500.00,
    "services": [{"service_family": "Ethernet", "product_type": "E-Line", "mrc": 12500.00}],
}


@patch.dict("os.environ", {
    "BLOB_ACCOUNT_NAME": "testaccount",
    "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
})
@patch("src.functions.sof_analysis.get_blob_service_client")
@patch("src.functions.sof_analysis._extract_sof")
@patch("src.functions.sof_analysis.download_blob_bytes")
def test_happy_path_publishes_result(mock_download, mock_extract, mock_blob_svc):
    mock_download.return_value = b"%PDF-1.4 fake"
    mock_extract.return_value = dict(_EXTRACTED)

    mock_blob_client = MagicMock()
    mock_blob_svc.return_value.get_container_client.return_value.get_blob_client.return_value = mock_blob_client

    event = _make_event({
        "tags": ["sof_analysis"],
        "document_id": "doc-1",
        "vendor_name": "apex-fiber",
        "blob_path": "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so.pdf",
    })

    from src.functions.sof_analysis import main
    main([event])

    assert mock_blob_client.upload_blob.call_count == 1
    uploaded_json = json.loads(mock_blob_client.upload_blob.call_args[0][0])
    assert uploaded_json["tags"] == ["sof_analysis_result"]
    assert uploaded_json["so_id"] == "2025-10001"
    assert uploaded_json["document_id"] == "doc-1"

    blob_path_arg = mock_blob_svc.return_value.get_container_client.return_value.get_blob_client.call_args[0][0]
    assert blob_path_arg == "processed/pdf-json/apex-fiber/doc-1.json"


@patch("src.functions.sof_analysis.download_blob_bytes")
def test_skips_events_without_sof_analysis_tag(mock_download):
    event = _make_event({"tags": ["IngestSOF"], "document_id": "doc-2"})

    from src.functions.sof_analysis import main
    main([event])

    assert mock_download.call_count == 0


@patch("src.functions.sof_analysis.download_blob_bytes")
def test_missing_blob_path_skipped(mock_download):
    event = _make_event({"tags": ["sof_analysis"], "document_id": "doc-3"})

    from src.functions.sof_analysis import main
    main([event])

    assert mock_download.call_count == 0


@patch.dict("os.environ", {
    "BLOB_ACCOUNT_NAME": "testaccount",
    "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
})
@patch("src.functions.sof_analysis.get_blob_service_client")
@patch("src.functions.sof_analysis._extract_sof")
@patch("src.functions.sof_analysis.download_blob_bytes")
def test_extraction_failure_does_not_publish(mock_download, mock_extract, mock_blob_svc):
    mock_download.return_value = b"%PDF"
    mock_extract.side_effect = RuntimeError("LLM failed")

    event = _make_event({
        "tags": ["sof_analysis"],
        "document_id": "doc-4",
        "blob_path": "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so.pdf",
    })

    from src.functions.sof_analysis import main
    main([event])

    mock_blob_client = mock_blob_svc.return_value.get_container_client.return_value.get_blob_client.return_value
    assert mock_blob_client.upload_blob.call_count == 0


@patch.dict("os.environ", {
    "BLOB_ACCOUNT_NAME": "testaccount",
    "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
})
@patch("src.functions.sof_analysis.get_blob_service_client")
@patch("src.functions.sof_analysis._extract_sof")
@patch("src.functions.sof_analysis.download_blob_bytes")
def test_result_json_preserves_contract_store_metadata(mock_download, mock_extract, mock_blob_svc):
    mock_download.return_value = b"%PDF-1.4 fake"
    mock_extract.return_value = dict(_EXTRACTED)
    mock_blob_client = MagicMock()
    mock_blob_svc.return_value.get_container_client.return_value.get_blob_client.return_value = mock_blob_client

    event = _make_event({
        "tags": ["sof_analysis"],
        "document_id": "doc-store",
        "vendor_name": "apex-fiber",
        "blob_path": "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/doc-store.pdf",
        "source_file_name": "SITE123_Contract_1_2024-01-0100-00-00_ApexFiber.pdf",
        "source_system": "contract_store",
        "source_account": "contractstore",
        "source_container": "net",
        "source_blob_name": "contracts/site-files/x.pdf",
        "source_blob_path": (
            "https://contractstore.blob.core.windows.net/net/contracts/site-files/x.pdf"
        ),
        "source_blob_etag": '"0xABC"',
        "facility_site_code": "SITE123",
    })

    from src.functions.sof_analysis import main
    main([event])

    uploaded_json = json.loads(mock_blob_client.upload_blob.call_args[0][0])
    assert uploaded_json["source_system"] == "contract_store"
    assert uploaded_json["source_account"] == "contractstore"
    assert uploaded_json["source_container"] == "net"
    assert uploaded_json["source_blob_name"] == "contracts/site-files/x.pdf"
    assert uploaded_json["source_blob_etag"] == '"0xABC"'
    assert uploaded_json["facility_site_code"] == "SITE123"
