from unittest.mock import patch


def _payload(blob_path):
    return {"document_id": "doc-1", "blob_path": blob_path}


@patch("src.functions.bridge_usac.move_blob")
@patch("src.functions.bridge_usac._is_allowed_blob_url", return_value=True)
def test_move_to_processed_flattens_email_id_subfolder(mock_allowed, mock_move, monkeypatch):
    monkeypatch.setenv("BLOB_ACCOUNT_NAME", "sttelecomauditdev01")
    monkeypatch.setenv("USAC_CONTAINER", "sa-usac")

    from src.functions.bridge_usac import _move_to_processed

    _move_to_processed(
        _payload("https://sttelecomauditdev01.blob.core.windows.net/sa-usac/incoming/AAMkEmail123/2025 Apex Fiber.xlsx")
    )

    mock_move.assert_called_once()
    dest_path = mock_move.call_args[0][1]
    # Must be flat under processed/ with a timestamp prefix -- no emailID folder
    assert dest_path.startswith("processed/")
    assert "AAMkEmail123" not in dest_path
    assert dest_path.endswith("_2025 Apex Fiber.xlsx")


@patch("src.functions.bridge_usac.move_blob")
@patch("src.functions.bridge_usac._is_allowed_blob_url", return_value=True)
def test_move_to_processed_handles_flat_incoming_path(mock_allowed, mock_move, monkeypatch):
    monkeypatch.setenv("BLOB_ACCOUNT_NAME", "sttelecomauditdev01")
    monkeypatch.setenv("USAC_CONTAINER", "sa-usac")

    from src.functions.bridge_usac import _move_to_processed

    _move_to_processed(
        _payload("https://sttelecomauditdev01.blob.core.windows.net/sa-usac/incoming/2025 Carrier B.xlsx")
    )

    mock_move.assert_called_once()
    dest_path = mock_move.call_args[0][1]
    assert dest_path.startswith("processed/")
    assert dest_path.endswith("_2025 Carrier B.xlsx")


@patch("src.functions.bridge_usac.move_blob")
def test_move_to_processed_skips_missing_blob_path(mock_move):
    from src.functions.bridge_usac import _move_to_processed

    _move_to_processed({"document_id": "doc-1"})
    mock_move.assert_not_called()


@patch("src.functions.bridge_usac.move_blob")
@patch("src.functions.bridge_usac._is_allowed_blob_url", return_value=False)
def test_move_to_processed_skips_disallowed_url(mock_allowed, mock_move):
    from src.functions.bridge_usac import _move_to_processed

    _move_to_processed(
        _payload("https://evil.blob.core.windows.net/sa-usac/incoming/file.xlsx")
    )
    mock_move.assert_not_called()
