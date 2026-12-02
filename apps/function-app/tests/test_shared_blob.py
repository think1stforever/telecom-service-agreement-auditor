from unittest.mock import MagicMock, patch

import pytest

SOURCE_URL = (
    "https://teststorageaccount.blob.core.windows.net"
    "/sa-orderforms/incoming/pdf/apex-fiber/file.pdf"
)
DEST_PATH = "processed/pdf/apex-fiber/file.pdf"


def _wire_clients(blob_service_cls):
    """Build a mocked BlobServiceClient with separate source/dest blob clients."""
    source_client = MagicMock(name="source_client")
    dest_client = MagicMock(name="dest_client")
    container_client = MagicMock(name="container_client")

    def get_blob_client(blob_name):
        if blob_name == "incoming/pdf/apex-fiber/file.pdf":
            return source_client
        return dest_client

    container_client.get_blob_client.side_effect = get_blob_client
    blob_service = MagicMock(name="blob_service")
    blob_service.get_container_client.return_value = container_client
    blob_service_cls.return_value = blob_service
    return source_client, dest_client


@patch("src.shared.get_azure_credential")
@patch("src.shared.BlobServiceClient")
def test_move_blob_downloads_uploads_then_deletes(blob_service_cls, _cred):
    source_client, dest_client = _wire_clients(blob_service_cls)
    source_client.download_blob.return_value.readall.return_value = b"PDF-BYTES"

    from src.shared import move_blob
    move_blob(SOURCE_URL, DEST_PATH)

    source_client.download_blob.assert_called_once()
    dest_client.upload_blob.assert_called_once_with(b"PDF-BYTES", overwrite=True)
    source_client.delete_blob.assert_called_once()


@patch("src.shared.get_azure_credential")
@patch("src.shared.BlobServiceClient")
def test_move_blob_does_not_delete_source_on_upload_failure(blob_service_cls, _cred):
    source_client, dest_client = _wire_clients(blob_service_cls)
    source_client.download_blob.return_value.readall.return_value = b"PDF-BYTES"
    dest_client.upload_blob.side_effect = RuntimeError("upload failed")

    from src.shared import move_blob
    with pytest.raises(RuntimeError):
        move_blob(SOURCE_URL, DEST_PATH)

    source_client.delete_blob.assert_not_called()


@patch("src.shared.get_azure_credential")
@patch("src.shared.BlobServiceClient")
def test_move_blob_noop_when_source_equals_dest(blob_service_cls, _cred):
    same_dest = "incoming/pdf/apex-fiber/file.pdf"

    from src.shared import move_blob
    move_blob(SOURCE_URL, same_dest)

    # No client should be constructed at all
    blob_service_cls.assert_not_called()


def test_move_blob_rejects_unparseable_url():
    from src.shared import move_blob
    with pytest.raises(ValueError):
        move_blob("https://teststorageaccount.blob.core.windows.net/onlycontainer", DEST_PATH)
