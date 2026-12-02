from unittest.mock import MagicMock, patch


def _make_blob(name: str, uri: str) -> MagicMock:
    blob = MagicMock()
    blob.name = name
    blob.uri = uri
    blob.read.return_value = b"col\nval\n"
    return blob


_CSV_FILE = "2024 Apex Fiber.csv"
_CSV_NAME = "sa-usac/incoming/" + _CSV_FILE
_CSV_URI = "https://storage.blob.core.windows.net/" + _CSV_NAME

_ENV = {
    "USAC_EVENT_HUB_SEND_CONNECTION": (
        "Endpoint=sb://example/;SharedAccessKeyName=example;SharedAccessKey=fake"
    ),
    "USAC_EVENT_HUB_NAME": "eh-sa-usac",
    "USAC_CONTAINER": "sa-usac",
}


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_usac.send_event_with_tags")
def test_csv_blob_publishes_usac_event(mock_send):
    blob = _make_blob(_CSV_NAME, _CSV_URI)

    from src.functions.ingest_usac import main
    main(blob)

    assert mock_send.call_count == 1
    conn, hub, payload = mock_send.call_args[0]
    assert hub == "eh-sa-usac"
    assert payload["tags"] == ["IngestUSAC"]
    assert payload["file_type"] == "csv"
    assert payload["blob_path"] == _CSV_URI
    assert payload["source_file_name"] == _CSV_FILE


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_usac.send_event_with_tags")
def test_xlsx_blob_sets_file_type(mock_send):
    name = "sa-usac/incoming/2025 MetroWave Telecom.xlsx"
    uri = "https://storage.blob.core.windows.net/" + name
    blob = _make_blob(name, uri)

    from src.functions.ingest_usac import main
    main(blob)

    assert mock_send.call_count == 1
    payload = mock_send.call_args[0][2]
    assert payload["file_type"] == "xlsx"


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_usac.send_event_with_tags")
def test_non_usac_file_skipped(mock_send):
    blob = _make_blob(
        "sa-usac/incoming/notes.txt",
        "https://storage.blob.core.windows.net/sa-usac/incoming/notes.txt",
    )

    from src.functions.ingest_usac import main
    main(blob)

    assert mock_send.call_count == 0


@patch.dict("os.environ", {}, clear=True)
@patch("src.functions.ingest_usac.send_event_with_tags")
def test_missing_eventhub_config_does_not_publish(mock_send):
    blob = _make_blob(_CSV_NAME, _CSV_URI)

    from src.functions.ingest_usac import main
    main(blob)

    assert mock_send.call_count == 0


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_usac.log_info")
@patch("src.functions.ingest_usac.send_event_with_tags")
def test_logs_blob_received(mock_send, mock_log):
    blob = _make_blob(_CSV_NAME, _CSV_URI)

    from src.functions.ingest_usac import main
    main(blob)

    logged = [c[0][0] for c in mock_log.call_args_list]
    assert "usac_blob_received" in logged


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_usac.send_event_with_tags")
def test_xlsm_file_supported(mock_send):
    name = "sa-usac/incoming/data.xlsm"
    uri = "https://storage.blob.core.windows.net/" + name
    blob = _make_blob(name, uri)

    from src.functions.ingest_usac import main
    main(blob)

    assert mock_send.call_count == 1
    payload = mock_send.call_args[0][2]
    assert payload["file_type"] == "xlsm"
