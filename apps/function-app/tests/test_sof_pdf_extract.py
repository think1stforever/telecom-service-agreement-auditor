import json
from unittest.mock import MagicMock, patch

from src.shared import pdf_extract
from src.shared.pdf_extract import PdfKind
from src.functions import sof_analysis


def test_prepare_pdf_text_based_returns_text_no_images():
    meaningful = "--- page 1 ---\nSO 2025-10001 " + ("rate location service detail " * 10)
    with patch.object(pdf_extract, "classify_pdf", return_value=PdfKind.TEXT_BASED), \
         patch.object(pdf_extract, "extract_pdf_text", return_value=meaningful), \
         patch.object(pdf_extract, "render_pdf_page_images_base64") as mock_render:
        kind, text, images = pdf_extract.prepare_pdf(b"%PDF")

    assert kind is PdfKind.TEXT_BASED
    assert "2025-10001" in text
    assert images == []
    mock_render.assert_not_called()


def test_prepare_pdf_thin_text_layer_falls_back_to_vision():
    thin = "--- page 1 ---\nJane Doe / Authorized Signatory\nJanuary 1, 2020"
    with patch.object(pdf_extract, "classify_pdf", return_value=PdfKind.TEXT_BASED), \
         patch.object(pdf_extract, "extract_pdf_text", return_value=thin), \
         patch.object(pdf_extract, "render_pdf_page_images_base64", return_value=["aW1n"]):
        kind, text, images = pdf_extract.prepare_pdf(b"%PDF")

    assert kind is PdfKind.IMAGE_BASED
    assert images == ["aW1n"]
    assert "Jane Doe" in text


@patch.dict("os.environ", {"SOF_PDF_VISION_ENABLED": "0"})
def test_prepare_pdf_thin_text_vision_disabled_returns_text():
    with patch.object(pdf_extract, "classify_pdf", return_value=PdfKind.TEXT_BASED), \
         patch.object(pdf_extract, "extract_pdf_text", return_value="--- page 1 ---\nshort"), \
         patch.object(pdf_extract, "render_pdf_page_images_base64") as mock_render:
        kind, text, images = pdf_extract.prepare_pdf(b"%PDF")

    assert kind is PdfKind.TEXT_BASED
    assert images == []
    mock_render.assert_not_called()


def test_prepare_pdf_thin_text_render_failure_returns_text_only():
    with patch.object(pdf_extract, "classify_pdf", return_value=PdfKind.TEXT_BASED), \
         patch.object(pdf_extract, "extract_pdf_text", return_value="--- page 1 ---\nshort"), \
         patch.object(
             pdf_extract,
             "render_pdf_page_images_base64",
             side_effect=pdf_extract.PdfExtractionError("sof_pdf_vision_failed", "boom"),
         ):
        kind, text, images = pdf_extract.prepare_pdf(b"%PDF")

    assert kind is PdfKind.TEXT_BASED
    assert images == []
    assert "short" in text


def test_prepare_pdf_image_based_renders_images():
    with patch.object(pdf_extract, "classify_pdf", return_value=PdfKind.IMAGE_BASED), \
         patch.object(pdf_extract, "render_pdf_page_images_base64", return_value=["aGVsbG8="]):
        kind, text, images = pdf_extract.prepare_pdf(b"%PDF")

    assert kind is PdfKind.IMAGE_BASED
    assert images == ["aGVsbG8="]
    assert "image-based" in text.lower()


@patch.dict("os.environ", {"SOF_PDF_VISION_ENABLED": "0"})
def test_prepare_pdf_image_based_vision_disabled_skips_images():
    with patch.object(pdf_extract, "classify_pdf", return_value=PdfKind.IMAGE_BASED):
        kind, text, images = pdf_extract.prepare_pdf(b"%PDF")

    assert kind is PdfKind.IMAGE_BASED
    assert images == []


def _fake_client(captured: dict) -> MagicMock:
    client = MagicMock()

    def create(**kwargs):
        captured.update(kwargs)
        resp = MagicMock()
        choice = MagicMock()
        choice.message.refusal = None
        choice.message.content = json.dumps({
            "so_id": "2025-10001",
            "provider": "Apex Fiber Networks LLC",
            "customer": "Meridian Health",
            "total_mrc": 76675.0,
            "services": [],
        })
        resp.choices = [choice]
        return resp

    client.chat.completions.create.side_effect = create
    return client


@patch("src.functions.sof_analysis._openai_client_and_deployment")
@patch("src.functions.sof_analysis.prepare_pdf")
@patch("src.functions.sof_analysis.di_configured", return_value=False)
def test_extract_sof_text_pdf_sends_extracted_text(_dicfg, mock_prepare, mock_client_dep):
    captured: dict = {}
    mock_client_dep.return_value = (_fake_client(captured), "gpt-4o")
    mock_prepare.return_value = (PdfKind.TEXT_BASED, "--- page 1 ---\nSO line data", [])

    result = sof_analysis._extract_sof(b"%PDF")

    assert result["so_id"] == "2025-10001"
    user_content = captured["messages"][1]["content"]
    assert isinstance(user_content, str)
    assert "SO line data" in user_content
    assert captured["response_format"]["json_schema"]["name"] == "sof_extraction"
    assert captured["response_format"]["json_schema"]["strict"] is True


@patch("src.functions.sof_analysis._openai_client_and_deployment")
@patch("src.functions.sof_analysis.prepare_pdf")
@patch("src.functions.sof_analysis.di_configured", return_value=False)
def test_extract_sof_image_pdf_sends_vision_blocks(_dicfg, mock_prepare, mock_client_dep):
    captured: dict = {}
    mock_client_dep.return_value = (_fake_client(captured), "gpt-4o")
    mock_prepare.return_value = (PdfKind.IMAGE_BASED, "[image-based PDF: 2 page image(s)]", ["aGVsbG8=", "d29ybGQ="])

    sof_analysis._extract_sof(b"%PDF")

    user_content = captured["messages"][1]["content"]
    assert isinstance(user_content, list)
    image_blocks = [b for b in user_content if b.get("type") == "image_url"]
    assert len(image_blocks) == 2
    assert image_blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert image_blocks[0]["image_url"]["detail"] == "high"


@patch("src.functions.sof_analysis._openai_client_and_deployment")
@patch("src.functions.sof_analysis.prepare_pdf")
@patch("src.functions.sof_analysis.di_configured", return_value=False)
def test_extract_sof_refusal_raises(_dicfg, mock_prepare, mock_client_dep):
    mock_prepare.return_value = (PdfKind.TEXT_BASED, "text", [])
    client = MagicMock()
    resp = MagicMock()
    choice = MagicMock()
    choice.message.refusal = "blocked"
    choice.message.content = None
    resp.choices = [choice]
    client.chat.completions.create.return_value = resp
    mock_client_dep.return_value = (client, "dp")

    try:
        sof_analysis._extract_sof(b"%PDF")
        assert False, "expected RuntimeError"
    except RuntimeError as exc:
        assert "refused" in str(exc).lower()
