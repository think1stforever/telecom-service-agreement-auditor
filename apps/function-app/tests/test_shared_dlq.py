from unittest.mock import patch


DLQ_CONN = (
    "Endpoint=sb://test.servicebus.windows.net/;"
    "SharedAccessKeyName=send;SharedAccessKey=key="
)


@patch("src.shared.send_event_with_tags")
def test_send_to_dlq_builds_envelope(mock_send, monkeypatch):
    monkeypatch.setenv("SA_DLQ_EH_SEND_CONNECTION", DLQ_CONN)
    monkeypatch.setenv("SA_DLQ_EH_NAME", "eh-sa-dlq")

    from src.shared import send_to_dlq

    original = {
        "tags": ["IngestSOF"],
        "document_id": "doc-1",
        "blob_path": "https://x.blob.core.windows.net/c/f.pdf",
    }
    send_to_dlq(
        original_payload=original,
        source_pipeline="sof",
        original_hub="eh-sa-service-order-form",
        failure_reason="unparseable body",
        sequence_number=42,
    )

    assert mock_send.call_count == 1
    conn, hub, envelope = mock_send.call_args[0]
    assert conn == DLQ_CONN
    assert hub == "eh-sa-dlq"
    assert envelope["tags"] == ["sa_dlq"]
    assert envelope["source_pipeline"] == "sof"
    assert envelope["original_hub"] == "eh-sa-service-order-form"
    assert envelope["failure_reason"] == "unparseable body"
    assert envelope["sequence_number"] == 42
    assert envelope["original_payload"] == original


@patch("src.shared.send_event_with_tags")
def test_send_to_dlq_accepts_none_sequence_number(mock_send, monkeypatch):
    monkeypatch.setenv("SA_DLQ_EH_SEND_CONNECTION", DLQ_CONN)
    monkeypatch.setenv("SA_DLQ_EH_NAME", "eh-sa-dlq")

    from src.shared import send_to_dlq

    send_to_dlq(
        original_payload={"tags": ["IngestSOF"]},
        source_pipeline="sof",
        original_hub="eh-sa-service-order-form",
        failure_reason="invalid type",
        sequence_number=None,
    )

    _, _, envelope = mock_send.call_args[0]
    assert envelope["sequence_number"] is None


@patch("src.shared.log_error")
def test_send_to_dlq_logs_error_when_not_configured(mock_log_error, monkeypatch):
    monkeypatch.delenv("SA_DLQ_EH_SEND_CONNECTION", raising=False)
    monkeypatch.delenv("SA_DLQ_EH_NAME", raising=False)

    from src.shared import send_to_dlq

    send_to_dlq(
        original_payload={"tags": ["IngestSOF"]},
        source_pipeline="sof",
        original_hub="eh-sa-service-order-form",
        failure_reason="parse error",
        sequence_number=1,
    )

    assert mock_log_error.call_count == 1


@patch("src.shared.send_event_with_tags")
@patch("src.shared.log_error")
def test_send_to_dlq_logs_error_on_send_failure(mock_log_error, mock_send, monkeypatch):
    monkeypatch.setenv("SA_DLQ_EH_SEND_CONNECTION", DLQ_CONN)
    monkeypatch.setenv("SA_DLQ_EH_NAME", "eh-sa-dlq")
    mock_send.side_effect = Exception("eventhub unavailable")

    from src.shared import send_to_dlq

    send_to_dlq(
        original_payload={"tags": ["IngestSOF"]},
        source_pipeline="sof",
        original_hub="eh-sa-service-order-form",
        failure_reason="parse error",
        sequence_number=1,
    )

    assert mock_log_error.call_count == 1
    args, kwargs = mock_log_error.call_args
    assert args[0] == "dlq_send_failed"
    assert kwargs["event"] == "dlq_send_failed"
    assert kwargs["source_pipeline"] == "sof"
    assert kwargs["original_hub"] == "eh-sa-service-order-form"
    assert kwargs["failure_reason"] == "parse error"
    assert kwargs["sequence_number"] == 1
    assert kwargs["dlq_hub"] == "eh-sa-dlq"


@patch("src.shared.send_event_with_tags")
@patch("src.shared.log_info")
def test_send_to_dlq_emits_dlq_event_sent_on_success(mock_log_info, mock_send, monkeypatch):
    monkeypatch.setenv("SA_DLQ_EH_SEND_CONNECTION", DLQ_CONN)
    monkeypatch.setenv("SA_DLQ_EH_NAME", "eh-sa-dlq")

    from src.shared import send_to_dlq

    send_to_dlq(
        original_payload={"tags": ["IngestSOF"], "vendor_name": "Acme"},
        source_pipeline="sof",
        original_hub="eh-sa-service-order-form",
        failure_reason="schema_violation: missing document_id",
        sequence_number=7,
    )

    assert mock_log_info.call_count == 1
    args, kwargs = mock_log_info.call_args
    assert args[0] == "dlq_event_sent"
    assert kwargs["event"] == "dlq_event_sent"
    assert kwargs["source_pipeline"] == "sof"
    assert kwargs["original_hub"] == "eh-sa-service-order-form"
    assert kwargs["failure_reason"] == "schema_violation: missing document_id"
    assert kwargs["sequence_number"] == 7
    assert kwargs["dlq_hub"] == "eh-sa-dlq"


@patch("src.shared.send_event_with_tags")
@patch("src.shared.log_info")
def test_send_to_dlq_does_not_emit_success_log_on_failure(mock_log_info, mock_send, monkeypatch):
    monkeypatch.setenv("SA_DLQ_EH_SEND_CONNECTION", DLQ_CONN)
    monkeypatch.setenv("SA_DLQ_EH_NAME", "eh-sa-dlq")
    mock_send.side_effect = Exception("eventhub unavailable")

    from src.shared import send_to_dlq

    send_to_dlq(
        original_payload={"tags": ["IngestSOF"]},
        source_pipeline="sof",
        original_hub="eh-sa-service-order-form",
        failure_reason="parse error",
        sequence_number=1,
    )

    assert mock_log_info.call_count == 0
