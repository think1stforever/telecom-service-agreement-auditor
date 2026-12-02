import json
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def mock_move_blob():
    with patch("src.functions.bridge_inventory.move_blob") as move:
        yield move


@pytest.fixture(autouse=True)
def mock_upsert_cosmos():
    mock_container = MagicMock()
    mock_container.read_item.return_value = {}
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=mock_container)
    cm.__exit__ = MagicMock(return_value=False)
    with patch("src.functions.bridge_inventory.cosmos_container", return_value=cm):
        yield mock_container


def _make_event(payload: dict, sequence_number: int = 1) -> MagicMock:
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


CSV_HEADER = (
    "Service Number,Status,Service Summary,Circuit ID,Service Type,"
    "Service Category,Service Speed,MRC,LOC A,Handoff A,Handoff Z,IP Block,"
    "A-B Number,MSA Number,Contract"
)
CSV_BODY = (
    "SVC-1002,Active,summary one,900768-INET-AFN,Dedicated Internet Access,"
    "Internet,100Mbps,$1100,addr one,1000T,,/30,A1-B1,MSA1,contract one\n"
    "SVC-1001,Active,summary two,900352-INET-AFN,Dedicated Internet Access,"
    "Internet,1Gbps,$1300,addr two,1000T,,/30,A1-B1,MSA1,contract two"
)
CSV_BYTES = (CSV_HEADER + "\n" + CSV_BODY + "\n").encode("utf-8")

BLOB_URL = (
    "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/acme/"
    "MeridianHealth_List_of_Services_September_2025.csv"
)

VALID_EVENT = {
    "tags": ["IngestInventory"],
    "document_id": "doc-1",
    "vendor_name": "ACME",
    "blob_path": BLOB_URL,
    "source_file_name": "MeridianHealth_List_of_Services_September_2025.csv",
    "file_type": "csv",
    "snapshot_date": "2025-09-01",
}


def _merge_calls(cursor):
    return [
        c
        for c in cursor.executemany.call_args_list
        if "MERGE INTO VENDOR_INVENTORY.SERVICE_INVENTORY" in str(c)
    ]


def _merge_rows(cursor):
    rows = []
    for call in _merge_calls(cursor):
        rows.extend(call.args[1])
    return rows


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_happy_path_merges_each_row(mock_conn, mock_download):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    assert mock_download.call_count == 1
    assert len(_merge_rows(cursor)) == 2


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_writes_records_in_a_single_batched_call(mock_conn, mock_download):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    assert cursor.execute.call_count == 0
    merge_calls = _merge_calls(cursor)
    assert len(merge_calls) == 1
    assert len(merge_calls[0].args[1]) == 2


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_merge_uses_circuit_and_snapshot_keys(mock_conn, mock_download):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    first = _merge_calls(cursor)[0]
    sql = first.args[0]
    params = first.args[1][0]
    assert "t.circuit_id = s.circuit_id" in sql
    assert "t.snapshot_date = s.snapshot_date" in sql
    assert params[0] == "900768-INET-AFN"
    assert params[1] == "2025-09-01"


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_idempotent_rerun_emits_same_merge(mock_conn, mock_download):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])
    first_run = len(_merge_rows(cursor))
    main([_make_event(VALID_EVENT)])
    second_run = len(_merge_rows(cursor)) - first_run

    assert first_run == 2
    assert second_run == 2


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_skips_events_without_tag(mock_conn, mock_download):
    from src.functions.bridge_inventory import main
    main([_make_event({"tags": ["SomethingElse"], "blob_path": BLOB_URL})])

    assert mock_conn.call_count == 0
    assert mock_download.call_count == 0


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_rejects_blob_url_outside_allowlist(mock_conn, mock_download):
    event = dict(VALID_EVENT)
    event["blob_path"] = (
        "https://evil.example.com/sa-inventory/incoming/csv/acme/x.csv"
    )

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    assert mock_download.call_count == 0
    assert mock_conn.call_count == 0


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_rejects_wrong_container_prefix(mock_conn, mock_download):
    event = dict(VALID_EVENT)
    event["blob_path"] = (
        "https://storage.blob.core.windows.net/other-container/x.csv"
    )

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    assert mock_download.call_count == 0
    assert mock_conn.call_count == 0


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_non_dict_payload_skipped(mock_conn, mock_download):
    from src.functions.bridge_inventory import main
    main([_make_event(["not", "a", "dict"])])

    assert mock_conn.call_count == 0
    assert mock_download.call_count == 0


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_per_event_error_isolation(mock_conn, mock_download):
    def _download(url):
        if "bad" in url:
            raise RuntimeError("download failed")
        return CSV_BYTES

    mock_download.side_effect = _download
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    bad_event = dict(VALID_EVENT)
    bad_event["blob_path"] = (
        "https://storage.blob.core.windows.net/sa-inventory/incoming/"
        "csv/acme/bad.csv"
    )

    from src.functions.bridge_inventory import main
    main([_make_event(bad_event), _make_event(VALID_EVENT, sequence_number=2)])

    assert len(_merge_rows(cursor)) == 2


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_no_valid_events_skips_connection(mock_conn, mock_download):
    mock_download.return_value = (CSV_HEADER + "\n").encode("utf-8")

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    assert mock_conn.call_count == 0


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_rejects_blob_url_missing_csv_subfolder(mock_conn, mock_download):
    event = dict(VALID_EVENT)
    event["blob_path"] = (
        "https://storage.blob.core.windows.net/sa-inventory/file.csv"
    )

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    assert mock_download.call_count == 0
    assert mock_conn.call_count == 0


@patch.dict("os.environ", {"INVENTORY_CONTAINER": ""})
@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_blank_container_falls_back_to_default(mock_conn, mock_download):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    assert mock_download.call_count == 1
    assert len(_merge_rows(cursor)) == 2


@patch.dict("os.environ", {"INVENTORY_CONTAINER": "custom-cc"})
@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_accepts_container_prefix_from_app_setting(mock_conn, mock_download):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    event = dict(VALID_EVENT)
    event["blob_path"] = (
        "https://storage.blob.core.windows.net/custom-cc/incoming/csv/acme/"
        "x.csv"
    )

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    assert mock_download.call_count == 1
    assert len(_merge_rows(cursor)) == 2


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_moves_blob_to_processed_after_write(mock_conn, mock_download, mock_move_blob):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    mock_move_blob.assert_called_once()
    src_url, dest_path = mock_move_blob.call_args[0]
    assert src_url == BLOB_URL
    assert dest_path == (
        "processed/csv/acme/MeridianHealth_List_of_Services_September_2025.csv"
    )


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_does_not_move_when_write_fails(mock_conn, mock_download, mock_move_blob):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    cursor.executemany.side_effect = RuntimeError("merge failed")
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    mock_move_blob.assert_not_called()


@patch("src.functions.bridge_inventory.send_event_with_tags")
@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
@patch.dict("os.environ", {
    "INVENTORY_BRIDGED_EH_SEND_CONNECTION": "Endpoint=sb://test.servicebus.windows.net/",
    "INVENTORY_BRIDGED_EH_NAME": "eh-sa-inventory-bridged",
})
def test_emits_inventory_bridged_after_snowflake_write(mock_conn, mock_download, mock_send):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    mock_send.assert_called_once()
    _conn_str, _hub_name, bridged = mock_send.call_args[0]
    assert "InventoryBridged" in bridged["tags"]
    assert bridged["document_id"] == "doc-1"
    assert bridged["vendor_name"] == "ACME"
    assert bridged["row_count"] == 2


@patch("src.functions.bridge_inventory.send_event_with_tags")
@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
@patch.dict("os.environ", {
    "INVENTORY_BRIDGED_EH_SEND_CONNECTION": "Endpoint=sb://test.servicebus.windows.net/",
    "INVENTORY_BRIDGED_EH_NAME": "eh-sa-inventory-bridged",
})
def test_does_not_emit_when_snowflake_write_fails(mock_conn, mock_download, mock_send):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    cursor.executemany.side_effect = RuntimeError("merge failed")
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    mock_send.assert_not_called()


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_writes_one_cosmos_doc_per_circuit_after_snowflake(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    assert mock_upsert_cosmos.upsert_item.call_count == 2


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_doc_has_correct_shape(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    first_call = mock_upsert_cosmos.upsert_item.call_args_list[0]
    doc = first_call[0][0]
    assert doc["id"] == doc["circuit_id"]
    assert doc["vendor_name"] == "ACME"
    assert doc["snapshot_date"] == "2025-09-01"
    assert "service_speed" in doc
    assert "mrc" in doc
    assert "a_location_address" in doc
    assert "ingested_at" in doc


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_doc_is_json_serializable_with_decimal_mrc(
    mock_conn, mock_download, mock_upsert_cosmos
):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    doc = mock_upsert_cosmos.upsert_item.call_args_list[0][0][0]
    json.dumps(doc)
    assert doc["mrc"] == 1100.0


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_id_is_the_document_id(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    circuit_ids = {
        call[0][0]["id"]
        for call in mock_upsert_cosmos.upsert_item.call_args_list
    }
    assert "900768-INET-AFN" in circuit_ids
    assert "900352-INET-AFN" in circuit_ids


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_write_failure_does_not_break_pipeline(mock_conn, mock_download, mock_upsert_cosmos):
    mock_upsert_cosmos.upsert_item.side_effect = Exception("Cosmos unavailable")
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    assert len(_merge_rows(cursor)) == 2


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_no_cosmos_circuit_writes_when_snowflake_fails(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    cursor.executemany.side_effect = RuntimeError("merge failed")
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    mock_upsert_cosmos.upsert_item.assert_not_called()


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_no_cosmos_circuit_writes_when_vendor_name_missing(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    event = dict(VALID_EVENT)
    event["vendor_name"] = ""

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    mock_upsert_cosmos.upsert_item.assert_not_called()


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_no_cosmos_circuit_writes_when_vendor_name_whitespace_only(
    mock_conn, mock_download, mock_upsert_cosmos
):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    event = dict(VALID_EVENT)
    event["vendor_name"] = "   "

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    mock_upsert_cosmos.upsert_item.assert_not_called()


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_doc_has_blob_lineage_fields(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    doc = mock_upsert_cosmos.upsert_item.call_args_list[0][0][0]
    assert doc["source_blob_path"] == BLOB_URL
    assert doc["processed_blob_path"] == BLOB_URL.replace("/incoming/csv/", "/processed/csv/")


def test_derive_processed_blob_url_replaces_incoming_with_processed():
    from src.functions.bridge_inventory import _derive_processed_blob_url
    url = "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/vendor/file.csv"
    assert _derive_processed_blob_url(url) == (
        "https://storage.blob.core.windows.net/sa-inventory/processed/csv/vendor/file.csv"
    )


def test_derive_processed_blob_url_returns_none_when_no_incoming_segment():
    from src.functions.bridge_inventory import _derive_processed_blob_url
    assert _derive_processed_blob_url(
        "https://storage.blob.core.windows.net/sa-inventory/processed/csv/f.csv"
    ) is None
    assert _derive_processed_blob_url("") is None


def test_clean_blob_url_strips_query_string():
    from src.functions.bridge_inventory import _clean_blob_url
    url = "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/v/f.csv?sv=2021&sig=abc"
    assert _clean_blob_url(url) == "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/v/f.csv"


def test_clean_blob_url_strips_fragment():
    from src.functions.bridge_inventory import _clean_blob_url
    url = "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/v/f.csv#section"
    assert _clean_blob_url(url) == "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/v/f.csv"


def test_clean_blob_url_leaves_plain_url_unchanged():
    from src.functions.bridge_inventory import _clean_blob_url
    url = "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/v/f.csv"
    assert _clean_blob_url(url) == url


def test_clean_blob_url_handles_empty():
    from src.functions.bridge_inventory import _clean_blob_url
    assert _clean_blob_url("") == ""


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_doc_strips_sas_token_from_blob_paths(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    blob_with_sas = BLOB_URL + "?sv=2021-08-06&sig=secret"
    event = dict(VALID_EVENT)
    event["blob_path"] = blob_with_sas

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    doc = mock_upsert_cosmos.upsert_item.call_args_list[0][0][0]
    assert "?" not in doc["source_blob_path"]
    assert "sig=" not in doc["source_blob_path"]
    assert doc["source_blob_path"] == BLOB_URL
    assert doc["processed_blob_path"] == BLOB_URL.replace("/incoming/csv/", "/processed/csv/")


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_skipped_when_existing_snapshot_is_newer(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    connection = MagicMock()
    connection.cursor.return_value = MagicMock()
    mock_conn.return_value = connection
    mock_upsert_cosmos.read_item.return_value = {"snapshot_date": "2025-12-01"}

    event = dict(VALID_EVENT)
    event["snapshot_date"] = "2025-09-01"

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    mock_upsert_cosmos.upsert_item.assert_not_called()


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_written_when_existing_snapshot_is_older(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    connection = MagicMock()
    connection.cursor.return_value = MagicMock()
    mock_conn.return_value = connection
    mock_upsert_cosmos.read_item.return_value = {"snapshot_date": "2025-06-01"}

    event = dict(VALID_EVENT)
    event["snapshot_date"] = "2025-09-01"

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    assert mock_upsert_cosmos.upsert_item.call_count == 2


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_written_when_no_existing_doc(mock_conn, mock_download, mock_upsert_cosmos):
    from azure.cosmos.exceptions import CosmosResourceNotFoundError
    mock_download.return_value = CSV_BYTES
    connection = MagicMock()
    connection.cursor.return_value = MagicMock()
    mock_conn.return_value = connection
    mock_upsert_cosmos.read_item.side_effect = CosmosResourceNotFoundError(
        status_code=404, message="not found"
    )

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_EVENT)])

    assert mock_upsert_cosmos.upsert_item.call_count == 2


@patch("src.functions.bridge_inventory.download_blob_bytes")
@patch("src.functions.bridge_inventory.get_snowflake_connection")
def test_cosmos_circuit_written_when_existing_snapshot_equals_incoming(mock_conn, mock_download, mock_upsert_cosmos):
    mock_download.return_value = CSV_BYTES
    connection = MagicMock()
    connection.cursor.return_value = MagicMock()
    mock_conn.return_value = connection
    mock_upsert_cosmos.read_item.return_value = {"snapshot_date": "2025-09-01"}

    event = dict(VALID_EVENT)
    event["snapshot_date"] = "2025-09-01"

    from src.functions.bridge_inventory import main
    main([_make_event(event)])

    assert mock_upsert_cosmos.upsert_item.call_count == 2


def test_parse_snapshot_date_parses_iso_date():
    from src.functions.bridge_inventory import _parse_snapshot_date
    from datetime import date
    assert _parse_snapshot_date("2025-12-01") == date(2025, 12, 1)


def test_parse_snapshot_date_returns_none_for_empty():
    from src.functions.bridge_inventory import _parse_snapshot_date
    assert _parse_snapshot_date("") is None


def test_parse_snapshot_date_returns_none_for_invalid():
    from src.functions.bridge_inventory import _parse_snapshot_date
    assert _parse_snapshot_date("not-a-date") is None
    assert _parse_snapshot_date("2025-13-01") is None
