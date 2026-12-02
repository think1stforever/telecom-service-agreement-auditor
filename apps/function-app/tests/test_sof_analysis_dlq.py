import json
from unittest.mock import MagicMock, patch


def _make_event(payload, sequence_number=1):
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


ANALYSIS_HUB = "eh-sa-sof-analysis"
VALID_ANALYSIS_EVENT = {
    "tags": ["sof_analysis"],
    "document_id": "doc-1",
    "vendor_name": "apex-fiber",
    "blob_path": "https://teststorageaccount.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/file.pdf",
}


@patch("src.functions.sof_analysis.send_to_dlq")
@patch("src.functions.sof_analysis.download_blob_bytes")
def test_blob_download_error_routes_to_dlq(mock_download, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", ANALYSIS_HUB)
    mock_download.side_effect = Exception("blob not found")

    from src.functions.sof_analysis import main
    main([_make_event(VALID_ANALYSIS_EVENT, sequence_number=5)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "sof_analysis"
    assert call_kwargs["original_hub"] == ANALYSIS_HUB
    assert call_kwargs["sequence_number"] == 5
    assert "blob not found" in call_kwargs["failure_reason"]


@patch("src.functions.sof_analysis.send_to_dlq")
@patch("src.functions.sof_analysis.download_blob_bytes")
@patch("src.functions.sof_analysis._extract_sof")
def test_llm_failure_routes_to_dlq(mock_extract, mock_download, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", ANALYSIS_HUB)
    mock_download.return_value = b"%PDF fake"
    mock_extract.side_effect = RuntimeError("LLM quota exceeded")

    from src.functions.sof_analysis import main
    main([_make_event(VALID_ANALYSIS_EVENT, sequence_number=9)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "sof_analysis"
    assert "LLM quota exceeded" in call_kwargs["failure_reason"]


@patch("src.functions.sof_analysis.send_to_dlq")
@patch("src.functions.sof_analysis.download_blob_bytes")
@patch("src.functions.sof_analysis._extract_sof")
@patch("src.functions.sof_analysis._publish_result")
def test_successful_analysis_not_sent_to_dlq(mock_publish, mock_extract, mock_download, mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", ANALYSIS_HUB)
    mock_download.return_value = b"%PDF fake"
    mock_extract.return_value = {"so_id": "S-001", "services": []}
    mock_publish.return_value = "processed/pdf-json/apex-fiber/doc-1.json"

    from src.functions.sof_analysis import main
    main([_make_event(VALID_ANALYSIS_EVENT)])

    mock_dlq.assert_not_called()


@patch("src.functions.sof_analysis.send_to_dlq")
def test_unparseable_body_routes_to_dlq(mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", ANALYSIS_HUB)

    bad_event = MagicMock()
    bad_event.get_body.return_value = b"{{bad json"
    bad_event.sequence_number = 2

    from src.functions.sof_analysis import main
    main([bad_event])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["sequence_number"] == 2


@patch("src.functions.sof_analysis.send_to_dlq")
def test_non_dict_payload_routes_to_dlq(mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", ANALYSIS_HUB)

    from src.functions.sof_analysis import main
    main([_make_event([1, 2, 3], sequence_number=4)])

    mock_dlq.assert_called_once()


@patch("src.functions.sof_analysis.send_to_dlq")
def test_schema_violation_missing_blob_path_routes_to_dlq(mock_dlq, monkeypatch):
    monkeypatch.setenv("SOF_ANALYSIS_EH_NAME", ANALYSIS_HUB)

    payload = {"tags": ["sof_analysis"], "document_id": "doc-1"}

    from src.functions.sof_analysis import main
    main([_make_event(payload, sequence_number=6)])

    mock_dlq.assert_called_once()
    call_kwargs = mock_dlq.call_args[1]
    assert call_kwargs["source_pipeline"] == "sof_analysis"
    assert "schema_violation" in call_kwargs["failure_reason"]
    assert call_kwargs["sequence_number"] == 6
