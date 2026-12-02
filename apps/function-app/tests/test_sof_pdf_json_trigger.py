import json
from unittest.mock import MagicMock, patch


def _make_blob(name: str, content: bytes) -> MagicMock:
    blob = MagicMock()
    blob.name = name
    blob.read.return_value = content
    blob.uri = (
        f"https://teststorageaccount.blob.core.windows.net/{name}"
    )
    return blob


@patch.dict("os.environ", {
    "SOF_ANALYSIS_EH_SEND_CONNECTION": "Endpoint=sb://x/;SharedAccessKeyName=k;SharedAccessKey=fake",
    "SOF_ANALYSIS_EH_NAME": "eh-sa-sof-analysis",
})
@patch("src.functions.sof_pdf_json_trigger.send_event_with_tags")
def test_valid_json_publishes_to_event_hub(mock_send):
    payload = {
        "tags": ["sof_analysis_result"],
        "document_id": "doc-1",
        "vendor_name": "apex-fiber",
        "services": [{"service_family": "Ethernet", "mrc": 500}],
    }
    blob = _make_blob(
        "sa-orderforms/processed/pdf-json/apex-fiber/doc-1.json",
        json.dumps(payload).encode("utf-8"),
    )

    from src.functions.sof_pdf_json_trigger import main
    main(blob)

    assert mock_send.call_count == 1
    published = mock_send.call_args[0][2]
    assert published["tags"] == ["sof_analysis_result"]
    assert published["document_id"] == "doc-1"
    assert published["vendor_name"] == "apex-fiber"
    assert published["result_blob_path"] == "sa-orderforms/processed/pdf-json/apex-fiber/doc-1.json"
    assert "result_blob_url" in published
    # Full extraction content should NOT be in the event
    assert "services" not in published


@patch("src.functions.sof_pdf_json_trigger.send_event_with_tags")
def test_invalid_json_does_not_publish(mock_send):
    blob = _make_blob(
        "sa-orderforms/processed/pdf-json/apex-fiber/bad.json",
        b"not valid json {{{",
    )

    from src.functions.sof_pdf_json_trigger import main
    main(blob)

    assert mock_send.call_count == 0


@patch("src.functions.sof_pdf_json_trigger.send_event_with_tags")
def test_non_dict_payload_does_not_publish(mock_send):
    blob = _make_blob(
        "sa-orderforms/processed/pdf-json/apex-fiber/array.json",
        json.dumps([1, 2, 3]).encode("utf-8"),
    )

    from src.functions.sof_pdf_json_trigger import main
    main(blob)

    assert mock_send.call_count == 0


@patch("src.functions.sof_pdf_json_trigger.send_event_with_tags")
def test_missing_tag_does_not_publish(mock_send):
    payload = {"tags": ["other_tag"], "document_id": "doc-1", "vendor_name": "apex-fiber"}
    blob = _make_blob(
        "sa-orderforms/processed/pdf-json/apex-fiber/doc-1.json",
        json.dumps(payload).encode("utf-8"),
    )

    from src.functions.sof_pdf_json_trigger import main
    main(blob)

    assert mock_send.call_count == 0


@patch("src.functions.sof_pdf_json_trigger.send_event_with_tags")
def test_missing_required_fields_does_not_publish(mock_send):
    payload = {"tags": ["sof_analysis_result"]}
    blob = _make_blob(
        "sa-orderforms/processed/pdf-json/unknown/unknown.json",
        json.dumps(payload).encode("utf-8"),
    )

    from src.functions.sof_pdf_json_trigger import main
    main(blob)

    assert mock_send.call_count == 0
