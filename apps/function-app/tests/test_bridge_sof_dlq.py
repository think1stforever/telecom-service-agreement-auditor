import json
from unittest.mock import MagicMock, patch


def _make_event(payload, sequence_number=1):
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


SOF_HUB = "eh-sa-service-order-form"

VALID_EXTRACTED = {
    "tags": ["SOFExtracted"],
    "so_id": "S-001",
    "document_id": "doc-1",
    "provider": "Apex Fiber Networks LLC",
    "customer": "Meridian Health System",
    "total_mrc": 1000.0,
    "total_nrc": 0.0,
    "services": [],
}


@patch("src.functions.bridge_sof.send_to_dlq")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_missing_so_id_routes_to_dlq(mock_conn, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)

    payload = {**VALID_EXTRACTED, "so_id": None}

    from src.functions.bridge_sof import main
    main([_make_event(payload, sequence_number=11)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "sof"
    assert call_kwargs["original_hub"] == SOF_HUB
    assert call_kwargs["sequence_number"] == 11
    assert "so_id" in call_kwargs["failure_reason"]
    mock_conn.assert_not_called()


@patch("src.functions.bridge_sof.send_to_dlq")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_missing_provider_routes_to_dlq(mock_conn, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)

    payload = {**VALID_EXTRACTED, "provider": None}

    from src.functions.bridge_sof import main
    main([_make_event(payload, sequence_number=12)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "provider" in call_kwargs["failure_reason"]
    mock_conn.assert_not_called()


@patch("src.functions.bridge_sof.send_to_dlq")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_missing_customer_routes_to_dlq(mock_conn, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)

    payload = {**VALID_EXTRACTED, "customer": ""}

    from src.functions.bridge_sof import main
    main([_make_event(payload, sequence_number=13)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "customer" in call_kwargs["failure_reason"]
    mock_conn.assert_not_called()


@patch("src.functions.bridge_sof.send_to_dlq")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_schema_invalid_event_not_written_to_snowflake(mock_conn, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)

    payload = {**VALID_EXTRACTED, "so_id": None, "provider": None}

    from src.functions.bridge_sof import main
    main([_make_event(payload)])

    assert mock_conn.call_count == 0


@patch("src.functions.bridge_sof.send_to_dlq")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_schema_violation_missing_document_id_routes_to_dlq(mock_conn, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)

    payload = {"tags": ["SOFExtracted"]}

    from src.functions.bridge_sof import main
    main([_make_event(payload, sequence_number=20)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "schema_violation" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 20
    mock_conn.assert_not_called()


@patch("src.functions.bridge_sof.send_to_dlq")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_valid_sofextracted_not_sent_to_dlq(mock_conn, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)

    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(VALID_EXTRACTED)])

    mock_dlq.assert_not_called()


@patch("src.functions.bridge_sof.send_to_dlq")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_unparseable_body_routes_to_dlq(mock_conn, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)

    event = MagicMock()
    event.get_body.return_value = b"not-json{"
    event.sequence_number = 30

    from src.functions.bridge_sof import main
    main([event])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "unparseable_body" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 30
    assert call_kwargs["original_payload"] == "not-json{"
    mock_conn.assert_not_called()


@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.send_to_dlq")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_blob_download_error_routes_to_dlq(mock_conn, mock_dlq, mock_download, monkeypatch):
    monkeypatch.setenv("SOF_EVENT_HUB_NAME", SOF_HUB)
    mock_download.side_effect = Exception("blob fetch failed")

    payload = {
        "tags": ["SOFExtracted"],
        "document_id": "doc-9",
        "result_blob_url": (
            "https://x.blob.core.windows.net/sa-orderforms/results/doc-9.json"
        ),
    }

    from src.functions.bridge_sof import main
    main([_make_event(payload, sequence_number=40)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "blob_download_error" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 40
    assert call_kwargs["original_payload"]["document_id"] == "doc-9"
    mock_conn.assert_not_called()
