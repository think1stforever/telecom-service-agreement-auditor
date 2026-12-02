import json
from unittest.mock import MagicMock, patch

import pytest

from src.shared import di_extract
from src.shared.di_extract import DIError
from src.shared.pdf_extract import PdfKind
from src.functions import sof_analysis


def test_analyze_result_to_text_prefers_content():
    assert di_extract.analyze_result_to_text({"content": "hello world"}) == "hello world"


def test_analyze_result_to_text_falls_back_to_paragraphs():
    result = {"content": "", "paragraphs": [{"content": "line a"}, {"content": "line b"}]}
    assert di_extract.analyze_result_to_text(result) == "line a\nline b"


def test_analyze_result_to_text_empty_raises():
    with pytest.raises(DIError):
        di_extract.analyze_result_to_text({"content": "", "paragraphs": []})


def test_di_configured_false_when_unset(monkeypatch):
    monkeypatch.delenv("AZURE_DI_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_DI_API_KEY", raising=False)
    assert di_extract.di_configured() is False


def test_di_configured_true_when_set(monkeypatch):
    monkeypatch.setenv("AZURE_DI_ENDPOINT", "https://di.example/")
    monkeypatch.setenv("AZURE_DI_API_KEY", "k")
    assert di_extract.di_configured() is True


def test_poll_timeout_defaults_when_unset(monkeypatch):
    monkeypatch.delenv("AZURE_DI_POLL_TIMEOUT_SEC", raising=False)
    assert di_extract.load_di_config_from_env().poll_timeout_sec == 300.0


def test_poll_timeout_falls_back_on_invalid_value(monkeypatch):
    monkeypatch.setenv("AZURE_DI_POLL_TIMEOUT_SEC", "not-a-number")
    assert di_extract.load_di_config_from_env().poll_timeout_sec == 300.0


def test_poll_timeout_parses_valid_value(monkeypatch):
    monkeypatch.setenv("AZURE_DI_POLL_TIMEOUT_SEC", "120")
    assert di_extract.load_di_config_from_env().poll_timeout_sec == 120.0


def _fake_client(captured: dict) -> MagicMock:
    client = MagicMock()

    def create(**kwargs):
        captured.update(kwargs)
        resp = MagicMock()
        choice = MagicMock()
        choice.message.refusal = None
        choice.message.content = json.dumps({
            "so_id": "2025-10001",
            "provider": "Apex Fiber",
            "customer": "C",
            "total_mrc": 1.0,
            "services": [],
        })
        resp.choices = [choice]
        return resp

    client.chat.completions.create.side_effect = create
    return client


@patch("src.functions.sof_analysis._openai_client_and_deployment")
@patch("src.functions.sof_analysis.prepare_pdf")
@patch("src.functions.sof_analysis.analyze_result_to_text", return_value="DI layout text with tables")
@patch("src.functions.sof_analysis.analyze_pdf", return_value={"content": "x"})
@patch("src.functions.sof_analysis.di_configured", return_value=True)
def test_uses_document_intelligence_when_configured(
    _dicfg, mock_analyze, _to_text, mock_prepare, mock_client_dep
):
    captured: dict = {}
    mock_client_dep.return_value = (_fake_client(captured), "gpt-4o")

    result = sof_analysis._extract_sof(b"%PDF")

    assert result["so_id"] == "2025-10001"
    mock_analyze.assert_called_once()
    mock_prepare.assert_not_called()
    user_content = captured["messages"][1]["content"]
    assert isinstance(user_content, str)
    assert "DI layout text with tables" in user_content


@patch("src.functions.sof_analysis._openai_client_and_deployment")
@patch("src.functions.sof_analysis.analyze_pdf", side_effect=DIError("di_timeout", "boom"))
@patch("src.functions.sof_analysis.di_configured", return_value=True)
@patch("src.functions.sof_analysis.prepare_pdf", return_value=(PdfKind.TEXT_BASED, "small text", []))
def test_falls_back_to_direct_when_di_errors(mock_prepare, _dicfg, mock_analyze, mock_client_dep):
    captured: dict = {}
    mock_client_dep.return_value = (_fake_client(captured), "dp")

    sof_analysis._extract_sof(b"%PDF")

    mock_analyze.assert_called_once()
    mock_prepare.assert_called_once()


@patch("src.functions.sof_analysis._openai_client_and_deployment")
@patch("src.functions.sof_analysis.analyze_pdf")
@patch("src.functions.sof_analysis.di_configured", return_value=False)
@patch("src.functions.sof_analysis.prepare_pdf", return_value=(PdfKind.IMAGE_BASED, "ph", ["img"]))
def test_falls_back_to_direct_when_di_unconfigured(
    mock_prepare, _dicfg, mock_analyze, mock_client_dep
):
    captured: dict = {}
    mock_client_dep.return_value = (_fake_client(captured), "dp")

    sof_analysis._extract_sof(b"%PDF")

    mock_analyze.assert_not_called()
    mock_prepare.assert_called_once()
