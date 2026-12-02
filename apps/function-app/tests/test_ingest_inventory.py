from unittest.mock import MagicMock, patch


def _make_blob(name: str, uri: str) -> MagicMock:
    blob = MagicMock()
    blob.name = name
    blob.uri = uri
    blob.read.return_value = b"col\nval\n"
    return blob


_CSV_FILE = "MeridianHealth_List_of_Services_September_2025.csv"
_VENDOR = "apexfiber"
_CSV_NAME = "sa-inventory/incoming/csv/" + _VENDOR + "/" + _CSV_FILE
_CSV_URI = "https://storage.blob.core.windows.net/" + _CSV_NAME


_ENV = {
    "INVENTORY_EVENT_HUB_SEND_CONNECTION": (
        "Endpoint=sb://example/;SharedAccessKeyName=example;SharedAccessKey=fake"
    ),
    "INVENTORY_EVENT_HUB_NAME": "eh-inventory",
}


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_inventory.send_event_with_tags")
def test_csv_blob_publishes_inventory_event(mock_send):
    blob = _make_blob(_CSV_NAME, _CSV_URI)

    from src.functions.ingest_inventory import main
    main(blob)

    assert mock_send.call_count == 1
    conn, hub, payload = mock_send.call_args[0]
    assert hub == "eh-inventory"
    assert payload["tags"] == ["IngestInventory"]
    assert payload["vendor_name"] == "apexfiber"
    assert payload["file_type"] == "csv"
    assert payload["snapshot_date"] == "2025-09-01"
    assert payload["blob_path"] == blob.uri
    assert payload["source_file_name"] == (
        "MeridianHealth_List_of_Services_September_2025.csv"
    )


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_inventory.send_event_with_tags")
def test_xlsx_blob_sets_file_type(mock_send):
    blob = _make_blob(
        "sa-inventory/incoming/csv/apexfiber/inventory_2025_09.xlsx",
        "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/apexfiber/inventory_2025_09.xlsx",
    )

    from src.functions.ingest_inventory import main
    main(blob)

    assert mock_send.call_count == 1
    payload = mock_send.call_args[0][2]
    assert payload["file_type"] == "xlsx"
    assert payload["snapshot_date"] == "2025-09-01"


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_inventory.send_event_with_tags")
def test_non_inventory_file_skipped(mock_send):
    blob = _make_blob(
        "sa-inventory/incoming/csv/apexfiber/notes.txt",
        "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/apexfiber/notes.txt",
    )

    from src.functions.ingest_inventory import main
    main(blob)

    assert mock_send.call_count == 0


@patch.dict("os.environ", {}, clear=True)
@patch("src.functions.ingest_inventory.send_event_with_tags")
def test_missing_eventhub_config_does_not_publish(mock_send):
    blob = _make_blob(_CSV_NAME, _CSV_URI)

    from src.functions.ingest_inventory import main
    main(blob)

    assert mock_send.call_count == 0


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_inventory.log_info")
@patch("src.functions.ingest_inventory.send_event_with_tags")
def test_logs_blob_received(mock_send, mock_log):
    blob = _make_blob(_CSV_NAME, _CSV_URI)

    from src.functions.ingest_inventory import main
    main(blob)

    logged = [c[0][0] for c in mock_log.call_args_list]
    assert "inventory_blob_received" in logged


@patch.dict("os.environ", _ENV)
@patch("src.functions.ingest_inventory.send_event_with_tags")
def test_missing_vendor_subfolder_does_not_publish(mock_send):
    name = "sa-inventory/incoming/csv/" + _CSV_FILE
    blob = _make_blob(name, "https://storage.blob.core.windows.net/" + name)

    from src.functions.ingest_inventory import main
    main(blob)

    assert mock_send.call_count == 0
