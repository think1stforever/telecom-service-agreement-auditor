import json
from unittest.mock import MagicMock, patch


def _make_event(payload: dict, sequence_number: int = 1) -> MagicMock:
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.sof_consumer_result.send_event_with_tags")
def test_result_forwarded_as_extracted(mock_send):
    # Event Hub message contains only a pointer
    pointer_event = {
        "tags": ["sof_analysis_result"],
        "document_id": "doc-1",
        "vendor_name": "apex-fiber",
        "result_blob_url": (
            "https://teststorageaccount.blob.core.windows.net"
            "/sa-orderforms/processed/pdf-json/apex-fiber/doc-1.json"
        ),
        "result_blob_path": "sa-orderforms/processed/pdf-json/apex-fiber/doc-1.json",
    }
    event = _make_event(pointer_event)

    from src.functions.sof_consumer_result import main
    main([event])

    assert mock_send.call_count == 1
    forwarded = mock_send.call_args[0][2]
    assert forwarded["tags"] == ["SOFExtracted"]
    # Pointer fields are preserved for bridge_sof to download
    assert forwarded["result_blob_url"] == pointer_event["result_blob_url"]
    assert forwarded["result_blob_path"] == pointer_event["result_blob_path"]
    assert forwarded["document_id"] == "doc-1"
    # Full extraction content is NOT in the event
    assert "services" not in forwarded


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.sof_consumer_result.send_event_with_tags")
def test_legacy_inline_payload_still_works(mock_send):
    """Legacy events without result_blob_url are forwarded directly."""
    event = _make_event({
        "tags": ["sof_analysis_result"],
        "document_id": "doc-1",
        "so_id": "2025-10001",
        "total_mrc": 27500.00,
        "services": [],
    })

    from src.functions.sof_consumer_result import main
    main([event])

    assert mock_send.call_count == 1
    forwarded = mock_send.call_args[0][2]
    assert forwarded["tags"] == ["SOFExtracted"]
    assert forwarded["so_id"] == "2025-10001"


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.sof_consumer_result.send_event_with_tags")
def test_skips_events_without_result_tag(mock_send):
    event = _make_event({"tags": ["sof_analysis"], "document_id": "doc-2"})

    from src.functions.sof_consumer_result import main
    main([event])

    assert mock_send.call_count == 0


@patch.dict("os.environ", {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.sof_consumer_result.send_event_with_tags")
def test_invalid_json_skipped(mock_send):
    event = MagicMock()
    event.get_body.return_value = b"not json"
    event.sequence_number = 7

    from src.functions.sof_consumer_result import main
    main([event])

    assert mock_send.call_count == 0
