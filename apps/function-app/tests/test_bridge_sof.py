import json
from unittest.mock import MagicMock, patch


def _make_event(payload: dict, sequence_number: int = 1) -> MagicMock:
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


VALID_EXTRACTED = {
    "tags": ["SOFExtracted"],
    "so_id": "2025-10001",
    "document_id": "doc-1",
    "contract_id": "APEX-MSA-001",
    "provider": "Apex Fiber Networks LLC",
    "customer": "Meridian Health System",
    "order_type": "New",
    "effective_date": "2022-10-04",
    "term_months": 60,
    "ethernet_mrc": 12500.00,
    "ethernet_nrc": 250000.00,
    "internet_mrc": 15000.00,
    "internet_nrc": 0,
    "total_mrc": 27500.00,
    "total_nrc": 250000.00,
    "services": [
        {
            "service_family": "Ethernet",
            "product_type": "E-Line",
            "bandwidth_mbps": 1000,
            "mrc": 12500.00,
            "nrc": 250000.00,
            "location_a": {"raw_address": "123 Main St, Portland, OR 97201"},
            "location_z": {"raw_address": "456 Oak Ave, Seattle, WA 98101"},
        }
    ],
}

# Pointer-only event (what bridge_sof actually receives from Event Hub)
POINTER_EVENT = {
    "tags": ["SOFExtracted"],
    "document_id": "doc-1",
    "vendor_name": "apex-fiber",
    "result_blob_url": (
        "https://teststorageaccount.blob.core.windows.net"
        "/sa-orderforms/processed/pdf-json/apex-fiber/doc-1.json"
    ),
    "result_blob_path": "sa-orderforms/processed/pdf-json/apex-fiber/doc-1.json",
}


@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_happy_path_downloads_blob_and_merges(mock_conn, mock_download):
    mock_download.return_value = json.dumps(VALID_EXTRACTED).encode("utf-8")

    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(POINTER_EVENT)])

    assert mock_download.call_count == 1
    calls = cursor.execute.call_args_list
    merge_calls = [c for c in calls if "MERGE INTO SA_SERVICE_ORDER" in str(c)]
    assert len(merge_calls) >= 1
    insert_calls = [c for c in calls if "INSERT INTO SA_ORDER_SERVICE" in str(c)]
    assert len(insert_calls) == 1


@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_legacy_inline_payload_no_download(mock_conn, mock_download):
    """Legacy events without result_blob_url are processed directly."""
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(VALID_EXTRACTED)])

    assert mock_download.call_count == 0
    calls = cursor.execute.call_args_list
    merge_calls = [c for c in calls if "MERGE INTO SA_SERVICE_ORDER" in str(c)]
    assert len(merge_calls) >= 1


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_skips_events_without_sofextracted_tag(mock_conn):
    from src.functions.bridge_sof import main
    main([_make_event({"tags": ["IngestSOF"], "so_id": "x"})])

    assert mock_conn.call_count == 0


@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_repost_deletes_service_lines_before_insert(mock_conn, mock_download):
    mock_download.return_value = json.dumps(VALID_EXTRACTED).encode("utf-8")

    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(POINTER_EVENT)])

    calls = cursor.execute.call_args_list
    delete_idx = next((i for i, c in enumerate(calls) if "DELETE FROM SA_ORDER_SERVICE" in str(c)), None)
    insert_idx = next((i for i, c in enumerate(calls) if "INSERT INTO SA_ORDER_SERVICE" in str(c)), None)
    assert delete_idx is not None
    assert insert_idx is not None
    assert delete_idx < insert_idx


@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_validation_passed_true_when_totals_reconcile(mock_conn, mock_download):
    mock_download.return_value = json.dumps(VALID_EXTRACTED).encode("utf-8")

    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(POINTER_EVENT)])

    merge_call = next(c for c in cursor.execute.call_args_list if "MERGE INTO SA_SERVICE_ORDER" in str(c))
    params = merge_call[0][1]
    assert True in params


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_missing_so_id_skipped(mock_conn):
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    bad = {**VALID_EXTRACTED, "so_id": None}

    from src.functions.bridge_sof import main
    main([_make_event(bad)])

    merge_calls = [c for c in cursor.execute.call_args_list if "MERGE INTO SA_SERVICE_ORDER" in str(c)]
    assert len(merge_calls) == 0


@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_blob_download_failure_skips_event(mock_conn, mock_download):
    """If blob download fails, event is skipped (not written to Snowflake)."""
    mock_download.side_effect = Exception("blob not found")

    from src.functions.bridge_sof import main
    main([_make_event(POINTER_EVENT)])

    # Snowflake connection should never be opened
    assert mock_conn.call_count == 0


@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_rejected_blob_url_skips_event(mock_conn, mock_download):
    """URLs not matching the allowlist are rejected."""
    bad_url_event = {
        **POINTER_EVENT,
        "result_blob_url": "https://evil.example.com/sa-orderforms/x.json",
    }

    from src.functions.bridge_sof import main
    main([_make_event(bad_url_event)])

    assert mock_download.call_count == 0
    assert mock_conn.call_count == 0


@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_trace_context_preserved_after_hydration(mock_conn, mock_download):
    """_trace and pointer metadata survive blob hydration."""
    mock_download.return_value = json.dumps(VALID_EXTRACTED).encode("utf-8")

    pointer_with_trace = {
        **POINTER_EVENT,
        "_trace": {"traceparent": "00-abc-def-01"},
    }

    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(pointer_with_trace)])

    # Verify trace and pointer metadata are in the raw_extraction JSON
    merge_call = next(
        c for c in cursor.execute.call_args_list
        if "MERGE INTO SA_SERVICE_ORDER" in str(c)
    )
    params = merge_call[0][1]
    # raw_extraction is the PARSE_JSON param in USING clause (index 1)
    raw_json = json.loads(params[1])  # USING (SELECT %s AS so_id, PARSE_JSON(%s) AS raw_ext)
    assert raw_json["_trace"] == {"traceparent": "00-abc-def-01"}
    assert "result_blob_url" in raw_json
    assert "result_blob_path" in raw_json


@patch("src.functions.bridge_sof.move_blob")
@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_pdf_moved_to_processed_after_success(mock_conn, mock_download, mock_move):
    """PDF is moved from incoming/pdf/ to processed/pdf/ after Snowflake write."""
    extracted_with_blob = {
        **VALID_EXTRACTED,
        "blob_path": (
            "https://teststorageaccount.blob.core.windows.net"
            "/sa-orderforms/incoming/pdf/apex-fiber/file.pdf"
        ),
    }
    mock_download.return_value = json.dumps(extracted_with_blob).encode("utf-8")

    pointer_with_blob = {
        **POINTER_EVENT,
        "blob_path": (
            "https://teststorageaccount.blob.core.windows.net"
            "/sa-orderforms/incoming/pdf/apex-fiber/file.pdf"
        ),
    }

    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(pointer_with_blob)])

    mock_move.assert_called_once_with(
        "https://teststorageaccount.blob.core.windows.net"
        "/sa-orderforms/incoming/pdf/apex-fiber/file.pdf",
        "processed/pdf/apex-fiber/file.pdf",
    )


@patch("src.functions.bridge_sof.move_blob")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_pdf_not_moved_on_write_failure(mock_conn, mock_move):
    """PDF stays in incoming/ if Snowflake write fails."""
    payload_with_blob = {
        **VALID_EXTRACTED,
        "blob_path": (
            "https://teststorageaccount.blob.core.windows.net"
            "/sa-orderforms/incoming/pdf/apex-fiber/file.pdf"
        ),
    }

    cursor = MagicMock()
    cursor.execute.side_effect = RuntimeError("Snowflake error")
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(payload_with_blob)])

    mock_move.assert_not_called()


@patch("src.functions.bridge_sof.move_blob")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_pdf_move_failure_does_not_break_pipeline(mock_conn, mock_move):
    """If move fails, pipeline still succeeds (data is in Snowflake)."""
    mock_move.side_effect = Exception("blob move failed")

    payload_with_blob = {
        **VALID_EXTRACTED,
        "blob_path": (
            "https://teststorageaccount.blob.core.windows.net"
            "/sa-orderforms/incoming/pdf/apex-fiber/file.pdf"
        ),
    }

    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    # Should not raise - move failure is logged but non-fatal
    main([_make_event(payload_with_blob)])


@patch("src.functions.bridge_sof.move_blob")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_pdf_move_rejects_disallowed_url(mock_conn, mock_move):
    """blob_path that fails the SSRF allowlist is not moved."""
    payload_bad_url = {
        **VALID_EXTRACTED,
        "blob_path": "https://evil.example.com/sa-orderforms/incoming/pdf/x/file.pdf",
    }

    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(payload_bad_url)])

    mock_move.assert_not_called()


@patch("src.shared.sof_cosmos_writer.upsert_cosmos_document")
@patch("src.functions.bridge_sof.download_blob_bytes")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_bridge_sof_no_longer_writes_service_orders_cosmos(mock_conn, mock_download, mock_upsert):
    mock_download.return_value = json.dumps(VALID_EXTRACTED).encode("utf-8")
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection
    from src.functions.bridge_sof import main
    main([_make_event(POINTER_EVENT)])
    assert any("MERGE INTO SA_SERVICE_ORDER" in str(c) for c in cursor.execute.call_args_list)
    mock_upsert.assert_not_called()
