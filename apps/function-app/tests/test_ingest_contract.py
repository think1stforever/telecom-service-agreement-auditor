from unittest.mock import MagicMock, patch


def _make_blob(name: str, uri: str) -> MagicMock:
    blob = MagicMock()
    blob.name = name
    blob.uri = uri
    blob.read.return_value = b"fake pdf content"
    return blob


@patch("src.functions.ingest_contract.log_info")
def test_happy_path_logs_blob_received(mock_log):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
        "https://storage.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
    )

    from src.functions.ingest_contract import main
    main(blob)

    logged_events = [c[0][0] for c in mock_log.call_args_list]
    assert "contract_blob_received" in logged_events


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://example/;SharedAccessKeyName=example;SharedAccessKey=fake",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.ingest_contract.send_event_with_tags")
def test_provider_extracted_into_published_vendor_name(mock_send):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
        "https://storage.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
    )

    from src.functions.ingest_contract import main
    main(blob)

    assert mock_send.call_count == 1
    published = mock_send.call_args[0][2]
    assert published["vendor_name"] == "apex-fiber"


@patch("src.functions.ingest_contract.log_info")
def test_short_blob_path_still_logs(mock_log):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/loose-file.pdf",
        "https://example.com/blob",
    )

    from src.functions.ingest_contract import main
    main(blob)

    logged_events = [c[0][0] for c in mock_log.call_args_list]
    assert "contract_blob_received" in logged_events
