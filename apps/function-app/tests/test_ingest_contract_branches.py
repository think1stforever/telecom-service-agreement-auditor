from unittest.mock import MagicMock, patch


def _make_blob(name: str, uri: str) -> MagicMock:
    blob = MagicMock()
    blob.name = name
    blob.uri = uri
    blob.read.return_value = b"fake pdf content"
    return blob


@patch.dict("os.environ", {}, clear=True)
@patch("src.functions.ingest_contract.send_event_with_tags")
def test_sof_without_eventhub_config_does_not_publish(mock_send):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
        "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
    )

    from src.functions.ingest_contract import main
    main(blob)

    assert mock_send.call_count == 0


@patch("src.functions.ingest_contract.log_info")
def test_short_blob_path_does_not_publish_sof(mock_log):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/loose-file.csv",
        "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/loose-file.csv",
    )

    from src.functions.ingest_contract import main
    main(blob)

    logged_events = [c[0][0] for c in mock_log.call_args_list]
    assert "contract_blob_received" in logged_events
    assert "sof_intake_published" not in logged_events


@patch("src.functions.ingest_contract.send_to_dlq")
@patch("src.functions.ingest_contract.log_info")
def test_exception_routes_to_dlq(mock_log, mock_dlq):
    mock_log.side_effect = RuntimeError("log failure")

    blob = _make_blob(
        "sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
        "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
    )

    from src.functions.ingest_contract import main
    main(blob)

    assert mock_dlq.call_count == 1
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "ingest_contract"
    assert "ingest_failed" in call_kwargs["failure_reason"]


@patch("src.functions.ingest_contract.send_event_with_tags")
def test_non_pdf_file_does_not_publish(mock_send):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/microsoft/contract-001.csv",
        "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/microsoft/contract-001.csv",
    )

    from src.functions.ingest_contract import main
    main(blob)

    assert mock_send.call_count == 0


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://example/;SharedAccessKeyName=example;SharedAccessKey=fake",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.ingest_contract.send_event_with_tags")
def test_pdf_publishes_sof_event(mock_send):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
        "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-001.pdf",
    )

    from src.functions.ingest_contract import main
    main(blob)

    assert mock_send.call_count == 1


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://example/;SharedAccessKeyName=example;SharedAccessKey=fake",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.ingest_contract.send_event_with_tags")
def test_missing_provider_segment_uses_unknown(mock_send):
    blob = _make_blob(
        "sa-orderforms/incoming/pdf/so-001.pdf",
        "https://s.blob.core.windows.net/sa-orderforms/incoming/pdf/so-001.pdf",
    )

    from src.functions.ingest_contract import main
    main(blob)

    assert mock_send.call_count == 1
    published = mock_send.call_args[0][2]
    assert published["vendor_name"] == "unknown"
