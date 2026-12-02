import json
from unittest.mock import MagicMock, patch


def _make_event(payload, sequence_number=1):
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


VALID_PAYLOAD = {
    "tags": ["SOFExtracted"],
    "document_id": "doc-1",
    "vendor_name": "apex-fiber",
    "blob_path": "https://acct.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/doc-1.pdf",
    "canonical_service_orders": [
        {
            "circuit_id": "900030-INET-AFN",
            "negotiated_price": 1100.0,
            "service_type": "Dedicated Internet Access",
            "address": "123 Main St, Portland, OR 97201",
            "vendor_name": "Apex Fiber Networks LLC",
            "effective_date": "2024-01-01",
        }
    ],
}


@patch("src.functions.bridge_service_orders_cosmos.write_service_orders_to_cosmos")
def test_happy_path_writes_service_orders(mock_write, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", "eh-sa-service-order-form")
    mock_write.return_value = 1

    from src.functions.bridge_service_orders_cosmos import main
    main([_make_event(VALID_PAYLOAD)])

    mock_write.assert_called_once()
    assert mock_write.call_args.args[0]["canonical_service_orders"][0]["circuit_id"] == "900030-INET-AFN"


@patch("src.functions.bridge_service_orders_cosmos.write_service_orders_to_cosmos")
@patch("src.functions.bridge_service_orders_cosmos.download_blob_bytes")
def test_pointer_event_hydrates_result_json(mock_download, mock_write, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", "eh-sa-service-order-form")
    hydrated = {
        **VALID_PAYLOAD,
        "source_system": "contract_store",
        "source_blob_etag": '"0xABC"',
    }
    mock_download.return_value = json.dumps(hydrated).encode("utf-8")
    mock_write.return_value = 1

    pointer = {
        "tags": ["SOFExtracted"],
        "document_id": "doc-1",
        "vendor_name": "apex-fiber",
        "result_blob_url": (
            "https://acct.blob.core.windows.net/sa-orderforms/"
            "processed/pdf-json/apex-fiber/doc-1.json"
        ),
    }

    from src.functions.bridge_service_orders_cosmos import main
    main([_make_event(pointer)])

    mock_download.assert_called_once_with(pointer["result_blob_url"])
    written = mock_write.call_args.args[0]
    assert written["source_system"] == "contract_store"
    assert written["source_blob_etag"] == '"0xABC"'
    assert written["result_blob_url"] == pointer["result_blob_url"]


@patch("src.functions.bridge_service_orders_cosmos.send_to_dlq")
@patch("src.functions.bridge_service_orders_cosmos.write_service_orders_to_cosmos")
def test_missing_required_fields_route_to_dlq(mock_write, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", "eh-sa-service-order-form")
    mock_write.side_effect = ValueError("missing_required_field: circuit_id")

    from src.functions.bridge_service_orders_cosmos import main
    main([_make_event(VALID_PAYLOAD, sequence_number=7)])

    mock_dlq.assert_called_once()
    assert mock_dlq.call_args.kwargs["source_pipeline"] == "bridge_service_orders_cosmos"
    assert mock_dlq.call_args.kwargs["sequence_number"] == 7
    assert "missing_required_field: circuit_id" in mock_dlq.call_args.kwargs["failure_reason"]


@patch("src.functions.bridge_service_orders_cosmos.send_to_dlq")
@patch("src.functions.bridge_service_orders_cosmos.write_service_orders_to_cosmos")
def test_cosmos_write_failure_routes_to_dlq(mock_write, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", "eh-sa-service-order-form")
    mock_write.side_effect = RuntimeError("Cosmos unavailable")

    from src.functions.bridge_service_orders_cosmos import main
    main([_make_event(VALID_PAYLOAD, sequence_number=8)])

    mock_dlq.assert_called_once()
    assert "cosmos_write_failed" in mock_dlq.call_args.kwargs["failure_reason"]


@patch("src.functions.bridge_service_orders_cosmos.send_to_dlq")
@patch("src.functions.bridge_service_orders_cosmos.write_service_orders_to_cosmos")
def test_unparseable_body_routes_to_dlq(mock_write, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", "eh-sa-service-order-form")
    event = MagicMock()
    event.get_body.return_value = b"not-json{"
    event.sequence_number = 9

    from src.functions.bridge_service_orders_cosmos import main
    main([event])

    mock_write.assert_not_called()
    mock_dlq.assert_called_once()
    assert "unparseable_body" in mock_dlq.call_args.kwargs["failure_reason"]


@patch("src.functions.bridge_service_orders_cosmos.send_to_dlq")
@patch("src.functions.bridge_service_orders_cosmos.write_service_orders_to_cosmos")
def test_non_dict_payload_routes_to_dlq(mock_write, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", "eh-sa-service-order-form")

    from src.functions.bridge_service_orders_cosmos import main
    main([_make_event(["not", "a", "dict"])])

    mock_write.assert_not_called()
    mock_dlq.assert_called_once()
    assert "non_dict_payload" in mock_dlq.call_args.kwargs["failure_reason"]
