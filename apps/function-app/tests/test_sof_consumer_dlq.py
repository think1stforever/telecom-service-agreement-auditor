import json
from unittest.mock import MagicMock, patch


def _make_event(payload, sequence_number=1):
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


SOF_HUB = "eh-sa-service-order-form"


@patch("src.functions.sof_consumer.send_to_dlq")
def test_unparseable_body_routes_to_dlq(mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)
    monkeypatch.setenv("SOF_EVENT_HUB_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SOF_ANALYSIS_EH_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", "eh-sa-sof-analysis")

    bad_event = MagicMock()
    bad_event.get_body.return_value = b"not valid json {{{"
    bad_event.sequence_number = 7

    from src.functions.sof_consumer import main
    main([bad_event])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "sof"
    assert call_kwargs["original_hub"] == SOF_HUB
    assert call_kwargs["sequence_number"] == 7
    assert "failure_reason" in call_kwargs


@patch("src.functions.sof_consumer.send_to_dlq")
def test_non_dict_payload_routes_to_dlq(mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)
    monkeypatch.setenv("SOF_EVENT_HUB_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SOF_ANALYSIS_EH_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", "eh-sa-sof-analysis")

    from src.functions.sof_consumer import main
    main([_make_event(["list", "not", "dict"], sequence_number=3)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "sof"
    assert call_kwargs["sequence_number"] == 3


@patch("src.functions.sof_consumer.send_event_with_tags")
@patch("src.functions.sof_consumer.send_to_dlq")
def test_schema_violation_missing_document_id_routes_to_dlq(mock_dlq, mock_send, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)
    monkeypatch.setenv("SOF_EVENT_HUB_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SOF_ANALYSIS_EH_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", "eh-sa-sof-analysis")

    payload = {"tags": ["IngestSOF"]}

    from src.functions.sof_consumer import main
    main([_make_event(payload, sequence_number=9)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "sof"
    assert "schema_violation" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 9
    mock_send.assert_not_called()


@patch("src.functions.sof_consumer.send_event_with_tags")
@patch("src.functions.sof_consumer.send_to_dlq")
def test_valid_ingestsof_event_not_sent_to_dlq(mock_dlq, mock_send, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)
    monkeypatch.setenv("SOF_EVENT_HUB_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SOF_ANALYSIS_EH_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", "eh-sa-sof-analysis")

    payload = {
        "tags": ["IngestSOF"],
        "document_id": "doc-1",
        "file_type": "csv",
        "blob_path": "https://x.blob.core.windows.net/c/f.csv",
        "vendor_name": "apex-fiber",
    }

    from src.functions.sof_consumer import main
    main([_make_event(payload)])

    mock_dlq.assert_not_called()
