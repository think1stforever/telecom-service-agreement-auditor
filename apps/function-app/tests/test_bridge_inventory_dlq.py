import json
from unittest.mock import MagicMock, patch


def _make_event(payload, sequence_number=1):
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


INVENTORY_HUB = "eh-sa-inventory"

VALID_INVENTORY_EVENT = {
    "tags": ["IngestInventory"],
    "document_id": "doc-inv-1",
    "blob_path": "https://teststorage.blob.core.windows.net/sa-inventory/incoming/csv/apex-fiber/file.csv",
    "vendor_name": "apex-fiber",
    "file_type": "csv",
}


def _env(monkeypatch):
    monkeypatch.setenv("INVENTORY_EVENT_HUB_NAME", INVENTORY_HUB)
    monkeypatch.setenv("SA_DLQ_EH_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SA_DLQ_EH_NAME", "eh-sa-dlq")


@patch("src.functions.bridge_inventory.send_to_dlq")
def test_unparseable_body_routes_to_dlq(mock_dlq, monkeypatch):
    _env(monkeypatch)

    bad_event = MagicMock()
    bad_event.get_body.return_value = b"{{bad json"
    bad_event.sequence_number = 2

    from src.functions.bridge_inventory import main
    main([bad_event])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "bridge_inventory"
    assert call_kwargs["sequence_number"] == 2


@patch("src.functions.bridge_inventory.send_to_dlq")
def test_non_dict_payload_routes_to_dlq(mock_dlq, monkeypatch):
    _env(monkeypatch)

    from src.functions.bridge_inventory import main
    main([_make_event([1, 2, 3], sequence_number=3)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "bridge_inventory"


@patch("src.functions.bridge_inventory.send_to_dlq")
def test_schema_violation_missing_blob_path_routes_to_dlq(mock_dlq, monkeypatch):
    _env(monkeypatch)

    payload = {"tags": ["IngestInventory"], "document_id": "doc-inv-1"}

    from src.functions.bridge_inventory import main
    main([_make_event(payload, sequence_number=4)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "schema_violation" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 4


@patch("src.functions.bridge_inventory.send_to_dlq")
@patch("src.functions.bridge_inventory._prepare_event")
def test_prepare_failure_routes_to_dlq(mock_prepare, mock_dlq, monkeypatch):
    _env(monkeypatch)
    mock_prepare.side_effect = ValueError("blob download failed")

    from src.functions.bridge_inventory import main
    main([_make_event(VALID_INVENTORY_EVENT, sequence_number=5)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "prepare_failed" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 5
