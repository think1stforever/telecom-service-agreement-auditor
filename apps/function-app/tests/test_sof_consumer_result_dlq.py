import json
from unittest.mock import MagicMock, patch


def _make_event(payload, sequence_number=1):
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


ANALYSIS_HUB = "eh-sa-sof-analysis"
SOF_HUB = "eh-sa-service-order-form"

VALID_RESULT_EVENT = {
    "tags": ["sof_analysis_result"],
    "document_id": "doc-1",
    "vendor_name": "apex-fiber",
}


def _env(monkeypatch):
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", ANALYSIS_HUB)
    monkeypatch.setenv("SOF_EVENT_HUB_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)
    monkeypatch.setenv("SA_DLQ_EH_SEND_CONNECTION", "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=")
    monkeypatch.setenv("SA_DLQ_EH_NAME", "eh-sa-dlq")


@patch("src.functions.sof_consumer_result.send_to_dlq")
def test_unparseable_body_routes_to_dlq(mock_dlq, monkeypatch):
    _env(monkeypatch)

    bad_event = MagicMock()
    bad_event.get_body.return_value = b"{{bad json"
    bad_event.sequence_number = 2

    from src.functions.sof_consumer_result import main
    main([bad_event])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "sof_consumer_result"
    assert call_kwargs["sequence_number"] == 2


@patch("src.functions.sof_consumer_result.send_to_dlq")
def test_non_dict_payload_routes_to_dlq(mock_dlq, monkeypatch):
    _env(monkeypatch)

    from src.functions.sof_consumer_result import main
    main([_make_event([1, 2, 3], sequence_number=3)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "sof_consumer_result"


@patch("src.functions.sof_consumer_result.send_to_dlq")
def test_schema_violation_missing_document_id_routes_to_dlq(mock_dlq, monkeypatch):
    _env(monkeypatch)

    payload = {"tags": ["sof_analysis_result"]}

    from src.functions.sof_consumer_result import main
    main([_make_event(payload, sequence_number=4)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "schema_violation" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 4


@patch("src.functions.sof_consumer_result.send_event_with_tags")
@patch("src.functions.sof_consumer_result.send_to_dlq")
def test_valid_result_event_not_sent_to_dlq(mock_dlq, mock_send, monkeypatch):
    _env(monkeypatch)

    from src.functions.sof_consumer_result import main
    main([_make_event(VALID_RESULT_EVENT)])

    mock_dlq.assert_not_called()
    mock_send.assert_called_once()
