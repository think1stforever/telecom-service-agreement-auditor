import json
from unittest.mock import MagicMock, patch


def _make_event(payload: dict, sequence_number: int = 1) -> MagicMock:
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


@patch.dict("os.environ", {
    "SOF_ANALYSIS_EH_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_ANALYSIS_EH_NAME": "eh-sa-sof-analysis",
})
@patch("src.functions.sof_consumer.send_event_with_tags")
def test_forward_failure_is_logged_and_loop_continues(mock_send):
    mock_send.side_effect = RuntimeError("eventhub unavailable")

    event = _make_event({
        "tags": ["IngestSOF"],
        "document_id": "doc-1",
        "file_type": "pdf",
    })

    from src.functions.sof_consumer import main
    main([event])

    assert mock_send.call_count == 1


@patch.dict("os.environ", {
    "SOF_ANALYSIS_EH_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_ANALYSIS_EH_NAME": "eh-sa-sof-analysis",
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
})
@patch("src.functions.sof_consumer.send_event_with_tags")
def test_multiple_events_processed_independently(mock_send):
    pdf_event = _make_event({"tags": ["IngestSOF"], "document_id": "doc-pdf", "file_type": "pdf"})
    json_event = _make_event({"tags": ["IngestSOF"], "document_id": "doc-json", "file_type": "json"})

    from src.functions.sof_consumer import main
    main([pdf_event, json_event])

    assert mock_send.call_count == 2
    forwarded_tags = [call[0][2]["tags"] for call in mock_send.call_args_list]
    assert ["sof_analysis"] in forwarded_tags
    assert ["SOFExtracted"] in forwarded_tags


@patch("src.functions.sof_consumer.send_event_with_tags")
def test_event_without_tags_key_is_skipped(mock_send):
    event = _make_event({"document_id": "doc-no-tags", "file_type": "pdf"})

    from src.functions.sof_consumer import main
    main([event])

    assert mock_send.call_count == 0
