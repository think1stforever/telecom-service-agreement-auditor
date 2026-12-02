from unittest.mock import MagicMock, patch


def _make_blob(name: str, uri: str) -> MagicMock:
    blob = MagicMock()
    blob.name = name
    blob.uri = uri
    blob.read.return_value = b"fake pdf content"
    return blob


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://example/;SharedAccessKeyName=example;SharedAccessKey=fake",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.ingest_contract.send_event_with_tags")
def test_sof_pdf_publishes_intake_event(mock_send):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
        "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
    )

    from src.functions.ingest_contract import main
    main(blob)

    assert mock_send.call_count == 1
    published = mock_send.call_args[0][2]
    assert published["tags"] == ["IngestSOF"]
    assert published["file_type"] == "pdf"
    assert published["vendor_name"] == "apex-fiber"


@patch("src.functions.ingest_contract.send_event_with_tags")
def test_non_pdf_does_not_publish(mock_send):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/apex-fiber/contract-001.csv",
        "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/contract-001.csv",
    )

    from src.functions.ingest_contract import main
    main(blob)

    assert mock_send.call_count == 0


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://example/;SharedAccessKeyName=example;SharedAccessKey=fake",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.ingest_contract.send_event_with_tags")
@patch("src.functions.ingest_contract.log_info")
def test_sof_logs_both_received_and_published(mock_log, mock_send):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
        "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
    )

    from src.functions.ingest_contract import main
    main(blob)

    logged_events = [c[0][0] for c in mock_log.call_args_list]
    assert "contract_blob_received" in logged_events
    assert "sof_intake_published" in logged_events
