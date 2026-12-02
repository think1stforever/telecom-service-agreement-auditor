import json
from unittest.mock import MagicMock, patch

import azure.functions as func
from azure.core.exceptions import ResourceExistsError

from src.functions.upload_orderform import (
    main,
    sanitize_vendor_name,
    build_orderform_blob_path,
)


def _make_request(body=b"%PDF-1.4 fake", params=None, content_type="application/pdf"):
    return func.HttpRequest(
        method="POST",
        url="https://func-telecom-audit-dev.azurewebsites.net/api/sa_sub_upload_orderform",
        body=body,
        headers={"Content-Type": content_type},
        params=params or {},
    )


def test_sanitize_vendor_name_slugifies():
    assert sanitize_vendor_name("Apex Fiber") == "apex-fiber"


def test_sanitize_vendor_name_strips_path_traversal():
    assert sanitize_vendor_name("../../etc") == "etc"
    assert "/" not in (sanitize_vendor_name("a/b/c") or "")
    assert ".." not in (sanitize_vendor_name("..") or "")


def test_sanitize_vendor_name_empty_returns_none():
    assert sanitize_vendor_name("") is None
    assert sanitize_vendor_name("   ") is None
    assert sanitize_vendor_name(None) is None


def test_sanitize_vendor_name_rejects_double_dot():
    assert sanitize_vendor_name("a..b") is None
    assert sanitize_vendor_name("..") is None
    assert sanitize_vendor_name("apex..fiber") is None


def test_build_orderform_blob_path_uses_incoming_pdf_vendor():
    assert build_orderform_blob_path("apex-fiber", "so.pdf") == "incoming/pdf/apex-fiber/so.pdf"


def test_build_orderform_blob_path_strips_filename_directories():
    assert (
        build_orderform_blob_path("apex-fiber", "../../evil.pdf")
        == "incoming/pdf/apex-fiber/evil.pdf"
    )
    assert (
        build_orderform_blob_path("apex-fiber", "a\\b\\evil.pdf")
        == "incoming/pdf/apex-fiber/evil.pdf"
    )


@patch("src.functions.upload_orderform.require_env")
def test_upload_happy_path_returns_201_and_writes_blob(mock_env):
    mock_env.side_effect = lambda k: {
        "BLOB_ACCOUNT_NAME": "acct",
        "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
    }[k]

    with patch("src.functions.upload_orderform.get_blob_service_client") as mock_get:
        blob_client = MagicMock()
        mock_get.return_value.get_container_client.return_value.get_blob_client.return_value = (
            blob_client
        )

        resp = main(
            _make_request(params={"vendor_name": "Apex Fiber", "file_name": "so-1.pdf"})
        )

    assert resp.status_code == 201
    body = json.loads(resp.get_body())
    assert body["blob_path"] == "incoming/pdf/apex-fiber/so-1.pdf"
    assert body["vendor_name"] == "apex-fiber"
    blob_client.upload_blob.assert_called_once()
    assert blob_client.upload_blob.call_args.kwargs["overwrite"] is False


@patch("src.functions.upload_orderform.require_env")
def test_upload_allows_pdf_content_type_with_parameters(mock_env):
    mock_env.side_effect = lambda k: {
        "BLOB_ACCOUNT_NAME": "acct",
        "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
    }[k]

    with patch("src.functions.upload_orderform.get_blob_service_client") as mock_get:
        mock_get.return_value.get_container_client.return_value.get_blob_client.return_value = (
            MagicMock()
        )
        resp = main(
            _make_request(
                params={"vendor_name": "apex", "file_name": "so.pdf"},
                content_type="application/pdf; charset=utf-8",
            )
        )

    assert resp.status_code == 201


def test_upload_rejects_lookalike_content_type_returns_415():
    resp = main(
        _make_request(
            params={"vendor_name": "apex", "file_name": "so.pdf"},
            content_type="application/pdfx",
        )
    )
    assert resp.status_code == 415


@patch("src.functions.upload_orderform.require_env")
def test_upload_existing_blob_returns_409(mock_env):
    mock_env.side_effect = lambda k: {
        "BLOB_ACCOUNT_NAME": "acct",
        "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
    }[k]

    with patch("src.functions.upload_orderform.get_blob_service_client") as mock_get:
        blob_client = MagicMock()
        blob_client.upload_blob.side_effect = ResourceExistsError("exists")
        mock_get.return_value.get_container_client.return_value.get_blob_client.return_value = (
            blob_client
        )

        resp = main(
            _make_request(params={"vendor_name": "apex", "file_name": "so.pdf"})
        )

    assert resp.status_code == 409


def test_upload_missing_vendor_returns_400():
    resp = main(_make_request(params={"file_name": "so.pdf"}))
    assert resp.status_code == 400


def test_upload_non_pdf_filename_returns_400():
    resp = main(_make_request(params={"vendor_name": "apex", "file_name": "so.txt"}))
    assert resp.status_code == 400


def test_upload_wrong_content_type_returns_415():
    resp = main(
        _make_request(
            params={"vendor_name": "apex", "file_name": "so.pdf"},
            content_type="text/plain",
        )
    )
    assert resp.status_code == 415


def test_upload_empty_body_returns_400():
    resp = main(
        _make_request(body=b"", params={"vendor_name": "apex", "file_name": "so.pdf"})
    )
    assert resp.status_code == 400
