"""PDF handling that mirrors out_func_invoice_analysis_consumer behavior.

Text-based PDFs are sent to the LLM as extracted page text; image-based
(scanned) PDFs are rendered to base64 PNG page images for vision analysis.
Ported from functions/out_func_invoice_analysis/app/pdf_sample.py so the SOF
analysis flow behaves identically.
"""
from __future__ import annotations

import base64
import io
import os
import re
from enum import Enum
from typing import Any, NoReturn

MAX_PDF_TEXT_CHARS = 200_000
PDF_MIN_EXTRACTED_CHARS = 80
PDF_MIN_CHARS_PER_PAGE = 12
PDF_VISION_MAX_PAGES_DEFAULT = 5
PDF_VISION_DPI_DEFAULT = 144
PDF_MIN_MEANINGFUL_TEXT_CHARS = 200

_PAGE_MARKER_RE = re.compile(r"(?m)^--- page \d+ ---$")


class PdfExtractionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class PdfKind(str, Enum):
    TEXT_BASED = "text_based"
    IMAGE_BASED = "image_based"


def _raise(code: str, message: str) -> NoReturn:
    raise PdfExtractionError(code, message)


def pdf_vision_enabled() -> bool:
    return os.environ.get("SOF_PDF_VISION_ENABLED", "1").strip().lower() not in {
        "0",
        "false",
        "no",
    }


def pdf_vision_max_pages() -> int:
    raw = os.environ.get("SOF_PDF_VISION_MAX_PAGES", str(PDF_VISION_MAX_PAGES_DEFAULT))
    try:
        return max(1, min(20, int(raw)))
    except ValueError:
        return PDF_VISION_MAX_PAGES_DEFAULT


def pdf_min_meaningful_text_chars() -> int:
    raw = os.environ.get("SOF_PDF_MIN_TEXT_CHARS", str(PDF_MIN_MEANINGFUL_TEXT_CHARS))
    try:
        return max(0, int(raw))
    except ValueError:
        return PDF_MIN_MEANINGFUL_TEXT_CHARS


def _meaningful_text_len(text: str) -> int:
    return len(_PAGE_MARKER_RE.sub("", text).strip())


def _page_text_and_char_count(page: Any) -> tuple[str, int]:
    text = (page.extract_text() or "").strip()
    char_count = len(page.chars) if page.chars else 0
    if not text and char_count:
        text = " ".join(c["text"] for c in page.chars if c.get("text")).strip()
    return text, char_count


def classify_pdf(blob: bytes) -> PdfKind:
    try:
        import pdfplumber
    except ImportError:
        _raise(
            "sof_pdf_extractor_missing",
            "pdfplumber is required for PDF analysis but is not installed.",
        )

    total_chars = 0
    pages_with_text = 0
    page_count = 0
    try:
        with pdfplumber.open(io.BytesIO(blob)) as pdf:
            for page in pdf.pages:
                page_count += 1
                text, char_count = _page_text_and_char_count(page)
                usable = max(len(text), char_count)
                total_chars += usable
                if usable >= PDF_MIN_CHARS_PER_PAGE:
                    pages_with_text += 1
    except Exception as exc:
        _raise(
            "sof_pdf_extractor_failed",
            f"PDF analysis failed: {type(exc).__name__}: {exc}",
        )

    if page_count == 0:
        return PdfKind.IMAGE_BASED
    if total_chars >= PDF_MIN_EXTRACTED_CHARS:
        return PdfKind.TEXT_BASED
    if pages_with_text >= max(1, page_count // 2):
        return PdfKind.TEXT_BASED
    return PdfKind.IMAGE_BASED


def extract_pdf_text(blob: bytes, *, max_chars: int | None = None) -> str:
    try:
        import pdfplumber
    except ImportError:
        _raise(
            "sof_pdf_extractor_missing",
            "pdfplumber is required for the PDF text path but is not installed.",
        )

    pages: list[str] = []
    try:
        with pdfplumber.open(io.BytesIO(blob)) as pdf:
            for idx, page in enumerate(pdf.pages, start=1):
                text, _ = _page_text_and_char_count(page)
                pages.append(f"--- page {idx} ---\n{text}")
    except PdfExtractionError:
        raise
    except Exception as exc:
        _raise(
            "sof_pdf_extractor_failed",
            f"PDF text extraction failed: {type(exc).__name__}: {exc}",
        )
    cap = max_chars if max_chars is not None else MAX_PDF_TEXT_CHARS
    body = "\n\n".join(pages)
    if len(body) > cap:
        body = body[:cap] + "\n[...truncated]"
    return body


def render_pdf_page_images_base64(blob: bytes, *, max_pages: int | None = None) -> list[str]:
    try:
        import fitz
    except ImportError:
        _raise(
            "sof_pdf_vision_missing",
            "PyMuPDF (pymupdf) is required for image-based PDF vision but is not installed.",
        )

    cap = max_pages if max_pages is not None else pdf_vision_max_pages()
    scale = PDF_VISION_DPI_DEFAULT / 72.0
    matrix = fitz.Matrix(scale, scale)
    images: list[str] = []
    try:
        with fitz.open(stream=blob, filetype="pdf") as doc:
            for idx in range(min(len(doc), cap)):
                pix = doc[idx].get_pixmap(matrix=matrix, alpha=False)
                png = pix.tobytes("png")
                images.append(base64.b64encode(png).decode("ascii"))
    except PdfExtractionError:
        raise
    except Exception as exc:
        _raise(
            "sof_pdf_vision_failed",
            f"PDF page rendering failed: {type(exc).__name__}: {exc}",
        )
    if not images:
        _raise("sof_pdf_vision_failed", "PDF has no renderable pages.")
    return images


def prepare_pdf(blob: bytes) -> tuple[PdfKind, str, list[str]]:
    kind = classify_pdf(blob)

    if kind is PdfKind.TEXT_BASED:
        text = extract_pdf_text(blob)
        if not pdf_vision_enabled() or _meaningful_text_len(text) >= pdf_min_meaningful_text_chars():
            return kind, text, []
        try:
            images = render_pdf_page_images_base64(blob)
        except PdfExtractionError:
            return kind, text, []
        return PdfKind.IMAGE_BASED, text, images

    if not pdf_vision_enabled():
        return kind, "[image-based PDF: vision disabled, no text available]", []

    images = render_pdf_page_images_base64(blob)
    placeholder = f"[image-based PDF: {len(images)} page image(s) attached for vision analysis]"
    return kind, placeholder, images
