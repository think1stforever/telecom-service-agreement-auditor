import json
import os
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def enable_snapshot():
    with patch.dict(os.environ, {"INVENTORY_COSMOS_SNAPSHOT_ENABLED": "true"}):
        yield


def _make_event(payload, sequence_number=1):
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


VALID_PAYLOAD = {
    "tags": ["InventoryBridged"],
    "document_id": "doc-abc",
    "vendor_name": "ACME",
    "blob_path": (
        "https://storage.blob.core.windows.net/sa-inventory/incoming/csv/acme/x.csv"
    ),
    "source_file_name": "x.csv",
    "snapshot_date": "2025-09-01",
    "row_count": 5,
    "ingested_at": "2025-09-01T00:00:00+00:00",
}


@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_happy_path_upserts_cosmos_document(mock_upsert):
    from src.functions.bridge_inventory_cosmos import main

    main([_make_event(VALID_PAYLOAD)])

    mock_upsert.assert_called_once()
    container_name, doc = mock_upsert.call_args[0]
    assert container_name == "inventory"
    assert doc["id"] == "doc-abc"
    assert doc["document_id"] == "doc-abc"
    assert doc["vendor_name"] == "ACME"
    assert doc["row_count"] == 5
    assert doc["status"] == "processed"


@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_id_field_equals_document_id(mock_upsert):
    from src.functions.bridge_inventory_cosmos import main

    main([_make_event(VALID_PAYLOAD)])

    _, doc = mock_upsert.call_args[0]
    assert doc["id"] == doc["document_id"]


@patch("src.functions.bridge_inventory_cosmos.send_to_dlq")
@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_skips_events_without_inventory_bridged_tag(mock_upsert, mock_dlq):
    from src.functions.bridge_inventory_cosmos import main

    payload = {**VALID_PAYLOAD, "tags": ["SomethingElse"]}
    main([_make_event(payload)])

    mock_upsert.assert_not_called()
    mock_dlq.assert_not_called()


@patch("src.functions.bridge_inventory_cosmos.send_to_dlq")
@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_missing_document_id_routes_to_dlq(mock_upsert, mock_dlq):
    from src.functions.bridge_inventory_cosmos import main

    payload = {k: v for k, v in VALID_PAYLOAD.items() if k != "document_id"}
    main([_make_event(payload)])

    mock_upsert.assert_not_called()
    mock_dlq.assert_called_once()
    assert "missing" in mock_dlq.call_args[1]["failure_reason"]


@patch("src.functions.bridge_inventory_cosmos.send_to_dlq")
@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_missing_vendor_name_routes_to_dlq(mock_upsert, mock_dlq):
    from src.functions.bridge_inventory_cosmos import main

    payload = {k: v for k, v in VALID_PAYLOAD.items() if k != "vendor_name"}
    main([_make_event(payload)])

    mock_upsert.assert_not_called()
    mock_dlq.assert_called_once()
    assert "missing" in mock_dlq.call_args[1]["failure_reason"]


@patch("src.functions.bridge_inventory_cosmos.send_to_dlq")
@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_unparseable_body_routes_to_dlq(mock_upsert, mock_dlq):
    from src.functions.bridge_inventory_cosmos import main

    event = MagicMock()
    event.get_body.return_value = b"not valid json {{{"
    event.sequence_number = 1
    main([event])

    mock_upsert.assert_not_called()
    mock_dlq.assert_called_once()
    assert "unparseable" in mock_dlq.call_args[1]["failure_reason"]


@patch("src.functions.bridge_inventory_cosmos.send_to_dlq")
@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_non_dict_payload_routes_to_dlq(mock_upsert, mock_dlq):
    from src.functions.bridge_inventory_cosmos import main

    main([_make_event(["not", "a", "dict"])])

    mock_upsert.assert_not_called()
    mock_dlq.assert_called_once()
    assert "non_dict" in mock_dlq.call_args[1]["failure_reason"]


@patch("src.functions.bridge_inventory_cosmos.send_to_dlq")
@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_cosmos_write_failure_routes_to_dlq(mock_upsert, mock_dlq):
    mock_upsert.side_effect = Exception("Cosmos unavailable")

    from src.functions.bridge_inventory_cosmos import main

    main([_make_event(VALID_PAYLOAD)])

    mock_dlq.assert_called_once()
    assert "cosmos_write_failed" in mock_dlq.call_args[1]["failure_reason"]


@patch("src.functions.bridge_inventory_cosmos.send_to_dlq")
@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_cosmos_failure_does_not_raise(mock_upsert, mock_dlq):
    mock_upsert.side_effect = Exception("Cosmos unavailable")

    from src.functions.bridge_inventory_cosmos import main

    main([_make_event(VALID_PAYLOAD)])


@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_blob_path_and_snapshot_date_preserved_in_doc(mock_upsert):
    from src.functions.bridge_inventory_cosmos import main

    main([_make_event(VALID_PAYLOAD)])

    _, doc = mock_upsert.call_args[0]
    assert doc["blob_path"] == VALID_PAYLOAD["blob_path"]
    assert doc["snapshot_date"] == "2025-09-01"
    assert doc["source_file_name"] == "x.csv"


@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_snapshot_write_skipped_when_feature_disabled(mock_upsert):
    with patch.dict(os.environ, {"INVENTORY_COSMOS_SNAPSHOT_ENABLED": "false"}):
        from src.functions.bridge_inventory_cosmos import main
        main([_make_event(VALID_PAYLOAD)])

    mock_upsert.assert_not_called()


@patch("src.functions.bridge_inventory_cosmos.upsert_cosmos_document")
def test_snapshot_write_skipped_when_env_var_absent(mock_upsert):
    env = {k: v for k, v in os.environ.items() if k != "INVENTORY_COSMOS_SNAPSHOT_ENABLED"}
    with patch.dict(os.environ, env, clear=True):
        from src.functions.bridge_inventory_cosmos import main
        main([_make_event(VALID_PAYLOAD)])

    mock_upsert.assert_not_called()
