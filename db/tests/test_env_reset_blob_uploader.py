from admin.env_reset import blob_uploader


def test_account_url_derives_from_account_ignoring_env_override(monkeypatch):
    monkeypatch.setenv(
        "INGEST_BLOB_ACCOUNT_URL", "https://sttelecomauditprod01.blob.core.windows.net"
    )
    uploader = blob_uploader.BlobUploader("sttelecomauditdev01")
    assert uploader._service.account_name == "sttelecomauditdev01"
    assert "sttelecomauditprod01" not in uploader._service.url
