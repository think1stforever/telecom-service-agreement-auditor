import json
from unittest.mock import MagicMock, patch

import pytest


def _make_event(payload: dict, sequence_number: int = 1) -> MagicMock:
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = sequence_number
    return event


VALIDATION_PASSED_INDEX = 17


def _extracted(**overrides) -> dict:
    payload = {
        "tags": ["SOFExtracted"],
        "so_id": "2025-10001",
        "document_id": "doc-1",
        "provider": "Apex Fiber Networks LLC",
        "customer": "Meridian Health System",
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
    payload.update(overrides)
    return payload


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_invalid_json_event_never_opens_connection(mock_conn):
    event = MagicMock()
    event.get_body.return_value = b"not json at all"
    event.sequence_number = 7

    from src.functions.bridge_sof import main
    main([event])

    assert mock_conn.call_count == 0


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_totals_mismatch_sets_validation_passed_false(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(_extracted(total_mrc=1.00, total_nrc=2.00))])

    merge_call = next(c for c in cursor.execute.call_args_list if "MERGE INTO SA_SERVICE_ORDER" in str(c))
    params = merge_call[0][1]
    assert params[VALIDATION_PASSED_INDEX] is False


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_validation_uses_service_sums_when_rollups_absent(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    payload = _extracted(
        ethernet_mrc=0, ethernet_nrc=0, internet_mrc=0, internet_nrc=0,
        total_mrc=200.00, total_nrc=50.00,
        services=[
            {"service_family": "Ethernet", "mrc": 150.00, "nrc": 30.00,
             "location_a": {"raw_address": "1 A St"}},
            {"service_family": "Internet", "mrc": 50.00, "nrc": 20.00,
             "location_a": {"raw_address": "2 B St"}},
        ],
    )

    from src.functions.bridge_sof import main
    main([_make_event(payload)])

    merge_call = next(c for c in cursor.execute.call_args_list if "MERGE INTO SA_SERVICE_ORDER" in str(c))
    params = merge_call[0][1]
    assert params[VALIDATION_PASSED_INDEX] is True


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_validation_false_when_no_rollups_and_no_services(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    payload = _extracted(
        ethernet_mrc=0, ethernet_nrc=0, internet_mrc=0, internet_nrc=0,
        total_mrc=200.00, total_nrc=50.00, services=[],
    )

    from src.functions.bridge_sof import main
    main([_make_event(payload)])

    merge_call = next(c for c in cursor.execute.call_args_list if "MERGE INTO SA_SERVICE_ORDER" in str(c))
    params = merge_call[0][1]
    assert params[VALIDATION_PASSED_INDEX] is False


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_service_without_location_a_is_skipped(mock_conn):
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    service = {"service_family": "Ethernet", "product_type": "E-Line", "bandwidth_mbps": 1000}

    from src.functions.bridge_sof import main
    main([_make_event(_extracted(services=[service]))])

    location_merges = [c for c in cursor.execute.call_args_list if "MERGE INTO SA_LOCATION" in str(c)]
    assert location_merges == []

    service_inserts = [c for c in cursor.execute.call_args_list if "INSERT INTO SA_ORDER_SERVICE" in str(c)]
    assert service_inserts == []


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_service_with_location_a_only_inserts_null_location_z(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-a",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    service = {
        "service_family": "Ethernet",
        "product_type": "E-Line",
        "bandwidth_mbps": 1000,
        "location_a": {"raw_address": "1 A St"},
    }

    from src.functions.bridge_sof import main
    main([_make_event(_extracted(services=[service]))])

    service_insert = next(c for c in cursor.execute.call_args_list if "INSERT INTO SA_ORDER_SERVICE" in str(c))
    params = service_insert[0][1]
    assert params[-2] == "loc-id-a"
    assert params[-1] is None


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_location_lookup_miss_falls_back_to_generated_id(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = None
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(_extracted())])

    service_insert = next(c for c in cursor.execute.call_args_list if "INSERT INTO SA_ORDER_SERVICE" in str(c))
    params = service_insert[0][1]
    assert params[-1] is not None
    assert params[-2] is not None


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_multiple_services_insert_one_row_each(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    service = {
        "service_family": "Ethernet",
        "product_type": "E-Line",
        "bandwidth_mbps": 1000,
        "location_a": {"raw_address": "123 Main St"},
    }

    from src.functions.bridge_sof import main
    main([_make_event(_extracted(services=[service, dict(service), dict(service)]))])

    inserts = [c for c in cursor.execute.call_args_list if "INSERT INTO SA_ORDER_SERVICE" in str(c)]
    assert len(inserts) == 3


@patch("src.functions.bridge_sof.log_error")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_snowflake_write_error_is_logged_and_skipped(mock_conn, mock_log_error):
    cursor = MagicMock()
    cursor.execute.side_effect = RuntimeError("NULL result in a non-nullable column 'PROVIDER'")
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(_extracted())])

    logged = [c.args[0] for c in mock_log_error.call_args_list]
    assert "sof_bridge_write_error" in logged
    error_kwargs = next(c.kwargs for c in mock_log_error.call_args_list if c.args[0] == "sof_bridge_write_error")
    assert "PROVIDER" in error_kwargs["error"]
    assert error_kwargs["error_type"] == "RuntimeError"


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_missing_provider_skips_without_merge(mock_conn):
    cursor = MagicMock()
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(_extracted(provider=None))])

    merges = [c for c in cursor.execute.call_args_list if "MERGE INTO SA_SERVICE_ORDER" in str(c)]
    assert merges == []


@patch("src.functions.bridge_sof.log_error")
@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_connection_error_is_logged_and_raised(mock_conn, mock_log_error):
    mock_conn.side_effect = RuntimeError("could not authenticate")

    from src.functions.bridge_sof import main
    with pytest.raises(RuntimeError, match="could not authenticate"):
        main([_make_event(_extracted())])

    logged = [c.args[0] for c in mock_log_error.call_args_list]
    assert "sof_bridge_connection_error" in logged


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_null_confidence_scores_uses_empty_object(mock_conn):
    """Regression: PARSE_JSON('null') is invalid in Snowflake VALUES clause."""
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    # Service with confidence_scores explicitly None
    payload = _extracted(services=[
        {
            "service_family": "Ethernet",
            "product_type": "E-Line",
            "bandwidth_mbps": 1000,
            "mrc": 12500.00,
            "nrc": 250000.00,
            "confidence_scores": None,
            "location_a": {"raw_address": "123 Main St, Portland, OR 97201"},
        }
    ])

    from src.functions.bridge_sof import main
    main([_make_event(payload)])

    insert_calls = [
        c for c in cursor.execute.call_args_list
        if "INSERT INTO SA_ORDER_SERVICE" in str(c)
    ]
    assert len(insert_calls) == 1
    # The PARSE_JSON param should be '{}', not 'null'
    params = insert_calls[0][0][1]
    confidence_param = params[14]  # confidence_scores is 15th param (0-indexed)
    assert confidence_param == "{}", f"Expected '{{}}', got {confidence_param!r}"


@patch("src.functions.bridge_sof.get_snowflake_connection")
def test_parse_json_not_in_values_clause(mock_conn):
    """Regression: PARSE_JSON is invalid in Snowflake VALUES clause.

    Fix: MERGE moves PARSE_JSON into USING subquery as 'raw_ext' alias,
    then references s.raw_ext in both UPDATE SET and VALUES.
    SA_ORDER_SERVICE uses INSERT...SELECT with PARSE_JSON.
    """
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    from src.functions.bridge_sof import main
    main([_make_event(_extracted())])

    sql_stmts = [c[0][0] for c in cursor.execute.call_args_list]

    # MERGE: PARSE_JSON must be in the USING clause, NOT in VALUES
    merge_sql = next(s for s in sql_stmts if "MERGE INTO SA_SERVICE_ORDER" in s)
    using_clause = merge_sql.split("WHEN MATCHED")[0]
    assert "PARSE_JSON" in using_clause, \
        "PARSE_JSON should be in the USING clause"
    values_clause = merge_sql.split("WHEN NOT MATCHED")[1]
    assert "PARSE_JSON" not in values_clause, \
        "PARSE_JSON must not appear in WHEN NOT MATCHED VALUES"

    # INSERT INTO SA_ORDER_SERVICE must use SELECT, not VALUES
    insert_sql = next(s for s in sql_stmts if "INSERT INTO SA_ORDER_SERVICE" in s)
    assert "SELECT" in insert_sql, \
        "SA_ORDER_SERVICE INSERT should use SELECT, not VALUES"
    assert "VALUES" not in insert_sql, \
        "SA_ORDER_SERVICE INSERT must not use VALUES with PARSE_JSON"
