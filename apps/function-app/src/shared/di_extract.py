"""Azure Document Intelligence client, ported from
out_func_invoice_analysis/app/di_client.py so the SOF analysis flow uses DI for
large/complex PDFs exactly like the invoice-analysis consumer.

Uses the prebuilt-layout model (table-aware) via the async analyze + poll REST
flow, configured from the same AZURE_DI_* environment variables / Key Vault
secrets as the consumer.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any

import requests


class DIError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class DIConfig:
    endpoint: str
    api_key: str
    api_version: str = "2024-11-30"
    model: str = "prebuilt-layout"
    poll_timeout_sec: float = 300.0
    poll_interval_sec: float = 2.0


def _float_from_env(env_var: str, default: float) -> float:
    raw = (os.environ.get(env_var) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def load_di_config_from_env() -> DIConfig:
    endpoint = (os.environ.get("AZURE_DI_ENDPOINT") or "").strip()
    api_key = (os.environ.get("AZURE_DI_API_KEY") or os.environ.get("AZURE_DI_KEY") or "").strip()
    api_version = (os.environ.get("AZURE_DI_API_VERSION") or "2024-11-30").strip()
    model = (os.environ.get("AZURE_DI_MODEL") or os.environ.get("AZURE_MODEL") or "prebuilt-layout").strip()
    poll_timeout = _float_from_env("AZURE_DI_POLL_TIMEOUT_SEC", 300.0)
    return DIConfig(
        endpoint=endpoint,
        api_key=api_key,
        api_version=api_version,
        model=model,
        poll_timeout_sec=poll_timeout,
    )


def di_configured() -> bool:
    config = load_di_config_from_env()
    return bool(config.endpoint and config.api_key)


def analyze_pdf(pdf_bytes: bytes, *, config: DIConfig, http_session: requests.Session | None = None) -> dict[str, Any]:
    if not config.endpoint or not config.api_key:
        raise DIError("di_config_missing", "AZURE_DI_ENDPOINT and AZURE_DI_API_KEY are required.")

    session = http_session or requests.Session()
    endpoint = config.endpoint.rstrip("/")
    url = (
        f"{endpoint}/documentintelligence/documentModels/{config.model}:analyze"
        f"?api-version={config.api_version}"
    )
    headers = {
        "Content-Type": "application/pdf",
        "Ocp-Apim-Subscription-Key": config.api_key,
    }
    try:
        submit = session.post(url, data=pdf_bytes, headers=headers, timeout=60)
    except requests.RequestException as exc:
        raise DIError("di_submit_failed", f"Document Intelligence submit request failed: {exc}") from exc
    if submit.status_code != 202:
        raise DIError(
            "di_submit_failed",
            f"Document Intelligence submit failed with status {submit.status_code}: {submit.text[:500]}",
        )
    operation_url = submit.headers.get("Operation-Location") or submit.headers.get("operation-location")
    if not operation_url:
        raise DIError("di_submit_failed", "Document Intelligence response missing Operation-Location header.")

    deadline = time.monotonic() + config.poll_timeout_sec
    poll_headers = {"Ocp-Apim-Subscription-Key": config.api_key}
    while time.monotonic() < deadline:
        time.sleep(config.poll_interval_sec)
        try:
            poll = session.get(operation_url, headers=poll_headers, timeout=30)
        except requests.RequestException as exc:
            raise DIError("di_poll_failed", f"Document Intelligence poll request failed: {exc}") from exc
        if poll.status_code != 200:
            raise DIError(
                "di_poll_failed",
                f"Document Intelligence poll failed with status {poll.status_code}: {poll.text[:500]}",
            )
        try:
            payload = poll.json()
        except ValueError as exc:
            raise DIError("di_poll_failed", "Document Intelligence poll returned invalid JSON.") from exc
        status = payload.get("status")
        if status == "succeeded":
            analyze_result = payload.get("analyzeResult")
            if not isinstance(analyze_result, dict):
                raise DIError("di_invalid_response", "Document Intelligence succeeded but analyzeResult is missing.")
            return analyze_result
        if status == "failed":
            raise DIError("di_analysis_failed", "Document Intelligence analysis failed.")

    raise DIError("di_timeout", f"Document Intelligence timed out after {int(config.poll_timeout_sec)}s.")


def analyze_result_to_text(analyze_result: dict[str, Any]) -> str:
    content = analyze_result.get("content")
    if isinstance(content, str) and content.strip():
        return content
    paragraphs = analyze_result.get("paragraphs")
    if isinstance(paragraphs, list):
        parts = [p.get("content", "") for p in paragraphs if isinstance(p, dict)]
        joined = "\n".join(part for part in parts if part)
        if joined.strip():
            return joined
    raise DIError("di_invalid_response", "Document Intelligence result contained no readable text.")
