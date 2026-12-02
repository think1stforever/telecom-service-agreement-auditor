import json
from unittest.mock import MagicMock, patch


def _make_event(payload, sequence_number=1):
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


USAC_HUB = "eh-sa-usac"

VALID_USAC_EVENT = {
    "tags": ["IngestUSAC"],
    "document_id": "doc-usac-1",
    "blob_path": "https://sttelecomauditdev01.blob.core.windows.net/sa-usac/incoming/2024 Apex Fiber.csv",
    "source_file_name": "2024 Apex Fiber.csv",
    "file_type": "csv",
}


def _env(monkeypatch):
    monkeypatch.setenv("USAC_EVENT_HUB_NAME", USAC_HUB)
    monkeypatch.setenv("USAC_CONTAINER", "sa-usac")
    monkeypatch.setenv("BLOB_ACCOUNT_NAME", "sttelecomauditdev01")
    monkeypatch.setenv(
        "SA_DLQ_EH_SEND_CONNECTION",
        "Endpoint=sb://x/;SharedAccessKeyName=s;SharedAccessKey=k=",
    )
    monkeypatch.setenv("SA_DLQ_EH_NAME", "eh-sa-dlq")


@patch("src.functions.bridge_usac.send_to_dlq")
def test_unparseable_body_routes_to_dlq(mock_dlq, monkeypatch):
    _env(monkeypatch)

    bad_event = MagicMock()
    bad_event.get_body.return_value = b"{{bad json"
    bad_event.sequence_number = 2

    from src.functions.bridge_usac import main
    main([bad_event])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "bridge_usac"
    assert call_kwargs["sequence_number"] == 2


@patch("src.functions.bridge_usac.send_to_dlq")
def test_non_dict_payload_routes_to_dlq(mock_dlq, monkeypatch):
    _env(monkeypatch)

    from src.functions.bridge_usac import main
    main([_make_event([1, 2, 3], sequence_number=3)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "bridge_usac"


@patch("src.functions.bridge_usac.send_to_dlq")
def test_schema_violation_missing_blob_path_routes_to_dlq(
    mock_dlq, monkeypatch
):
    _env(monkeypatch)

    payload = {"tags": ["IngestUSAC"], "document_id": "doc-usac-1"}

    from src.functions.bridge_usac import main
    main([_make_event(payload, sequence_number=4)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "schema_violation" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 4


@patch("src.functions.bridge_usac.send_to_dlq")
@patch("src.functions.bridge_usac._prepare_event")
def test_prepare_failure_routes_to_dlq(
    mock_prepare, mock_dlq, monkeypatch
):
    _env(monkeypatch)
    mock_prepare.side_effect = ValueError("blob download failed")

    from src.functions.bridge_usac import main
    main([_make_event(VALID_USAC_EVENT, sequence_number=5)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "prepare_failed" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 5


@patch("src.functions.bridge_usac.send_to_dlq")
def test_invalid_blob_host_routes_to_dlq(mock_dlq, monkeypatch):
    _env(monkeypatch)

    payload = {
        **VALID_USAC_EVENT,
        "blob_path": "https://malicious.blob.core.windows.net/sa-usac/incoming/file.csv",
    }

    from src.functions.bridge_usac import main
    main([_make_event(payload, sequence_number=6)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert "prepare_failed" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 6
