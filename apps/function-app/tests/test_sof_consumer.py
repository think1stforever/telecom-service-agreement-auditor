import json
from unittest.mock import MagicMock, patch


def _make_event(payload: dict, sequence_number: int = 1) -> MagicMock:
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


@patch.dict("os.environ", {
    "SOF_ANALYSIS_EH_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_ANALYSIS_EH_NAME": "eh-sa-sof-analysis",
})
@patch("src.functions.sof_consumer.send_event_with_tags")
def test_pdf_forwarded_for_analysis(mock_send):
    event = _make_event({
        "tags": ["IngestSOF"],
        "document_id": "doc-1",
        "vendor_name": "apex-fiber",
        "blob_path": "https://s.blob.core.windows.net/sa-contracts/apex-fiber/sof/so-001.pdf",
        "file_type": "pdf",
    })

    from src.functions.sof_consumer import main
    main([event])

    assert mock_send.call_count == 1
    forwarded = mock_send.call_args[0][2]
    assert forwarded["tags"] == ["sof_analysis"]
    assert forwarded["document_id"] == "doc-1"


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.sof_consumer.send_event_with_tags")
def test_non_pdf_forwarded_as_extracted(mock_send):
    event = _make_event({
        "tags": ["IngestSOF"],
        "document_id": "doc-2",
        "vendor_name": "apex-fiber",
        "blob_path": "https://s.blob.core.windows.net/sa-contracts/apex-fiber/sof/so-002.json",
        "file_type": "json",
    })

    from src.functions.sof_consumer import main
    main([event])

    assert mock_send.call_count == 1
    forwarded = mock_send.call_args[0][2]
    assert forwarded["tags"] == ["SOFExtracted"]


@patch("src.functions.sof_consumer.send_event_with_tags")
def test_skips_events_without_ingestsof_tag(mock_send):
    event = _make_event({"tags": ["SOFExtracted"], "document_id": "doc-3"})

    from src.functions.sof_consumer import main
    main([event])

    assert mock_send.call_count == 0


@patch("src.functions.sof_consumer.send_event_with_tags")
def test_invalid_json_skipped(mock_send):
    event = MagicMock()
    event.get_body.return_value = b"not json"
    event.sequence_number = 9

    from src.functions.sof_consumer import main
    main([event])

    assert mock_send.call_count == 0


@patch.dict("os.environ", {
    "SOF_ANALYSIS_EH_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_ANALYSIS_EH_NAME": "eh-sa-sof-analysis",
})
@patch("src.functions.sof_consumer.send_event_with_tags")
def test_file_type_inferred_from_blob_path(mock_send):
    event = _make_event({
        "tags": ["IngestSOF"],
        "document_id": "doc-4",
        "blob_path": "https://s.blob.core.windows.net/sa-contracts/c/sof/so.pdf",
    })

    from src.functions.sof_consumer import main
    main([event])

    forwarded = mock_send.call_args[0][2]
    assert forwarded["tags"] == ["sof_analysis"]


@patch.dict("os.environ", {
    "SOF_ANALYSIS_EH_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_ANALYSIS_EH_NAME": "eh-sa-sof-analysis",
})
@patch("src.functions.sof_consumer.send_event_with_tags")
def test_pdf_forward_preserves_contract_store_metadata(mock_send):
    event = _make_event({
        "tags": ["IngestSOF"],
        "document_id": "doc-store",
        "vendor_name": "apex-fiber",
        "blob_path": "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/doc-store.pdf",
        "source_file_name": "SITE123_Contract_1_2024-01-0100-00-00_ApexFiber.pdf",
        "file_type": "pdf",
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

    from src.functions.sof_consumer import main
    main([event])

    forwarded = mock_send.call_args[0][2]
    assert forwarded["tags"] == ["sof_analysis"]
    assert forwarded["source_system"] == "contract_store"
    assert forwarded["source_blob_path"].startswith("https://contractstore.blob.core.windows.net/net/")
    assert forwarded["source_blob_etag"] == '"0xABC"'
    assert forwarded["facility_site_code"] == "SITE123"
