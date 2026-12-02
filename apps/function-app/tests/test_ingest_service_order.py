import json
from unittest.mock import MagicMock, patch

import azure.functions as func

from src.functions.ingest_service_order import main


def _make_request(body: dict) -> func.HttpRequest:
    return func.HttpRequest(
        method="POST",
        url="/api/ingest-service-order",
        body=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )


VALID_SO_BODY = {
    "so_id": "2025-10001",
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


@patch("src.functions.ingest_service_order.get_snowflake_connection")
def test_happy_path_returns_201(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request(VALID_SO_BODY)
    resp = main(req)

    assert resp.status_code == 201
    body = json.loads(resp.get_body())
    assert body["so_id"] == "2025-10001"
    assert body["services_created"] == 1


@patch("src.functions.ingest_service_order.get_snowflake_connection")
def test_mrc_reconciliation_failure_returns_422(mock_conn):
    bad_body = {**VALID_SO_BODY, "total_mrc": 99999.00}

    req = _make_request(bad_body)
    resp = main(req)

    assert resp.status_code == 422
    body = json.loads(resp.get_body())
    assert "Reconciliation failed" in body["error"]
    assert any("total_mrc" in d["field"] for d in body["details"])


def test_missing_required_field_returns_400():
    body = {
        "provider": "Apex Fiber Networks LLC",
        "customer": "Meridian Health System",
        "total_mrc": 27500.00,
    }

    req = _make_request(body)
    resp = main(req)

    assert resp.status_code == 400
    error_body = json.loads(resp.get_body())
    assert "so_id" in error_body["fields"]


def test_null_required_field_returns_400():
    body = {**VALID_SO_BODY, "total_mrc": None}

    req = _make_request(body)
    resp = main(req)

    assert resp.status_code == 400
    error_body = json.loads(resp.get_body())
    assert "total_mrc" in error_body["fields"]


def test_empty_string_required_field_returns_400():
    body = {**VALID_SO_BODY, "so_id": ""}

    req = _make_request(body)
    resp = main(req)

    assert resp.status_code == 400
    error_body = json.loads(resp.get_body())
    assert "so_id" in error_body["fields"]


@patch("src.functions.ingest_service_order.get_snowflake_connection")
def test_duplicate_so_merge_idempotent(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request(VALID_SO_BODY)
    resp = main(req)

    assert resp.status_code == 201
    merge_calls = [c for c in cursor.execute.call_args_list if "MERGE" in str(c)]
    assert len(merge_calls) >= 1


@patch("src.functions.ingest_service_order.get_snowflake_connection")
def test_repost_deletes_existing_service_lines_before_insert(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request(VALID_SO_BODY)
    main(req)

    calls = cursor.execute.call_args_list
    delete_idx = next(
        (i for i, c in enumerate(calls) if "DELETE FROM SA_ORDER_SERVICE" in str(c)),
        None,
    )
    insert_idx = next(
        (i for i, c in enumerate(calls) if "INSERT INTO SA_ORDER_SERVICE" in str(c)),
        None,
    )

    assert delete_idx is not None, "expected DELETE on SA_ORDER_SERVICE for idempotent repost"
    assert insert_idx is not None
    assert delete_idx < insert_idx, "DELETE must precede INSERT to avoid duplicates"


def _service_insert_call(cursor):
    return next(
        c for c in cursor.execute.call_args_list
        if "INSERT INTO SA_ORDER_SERVICE" in str(c)
    )


@patch("src.functions.ingest_service_order.get_snowflake_connection")
def test_service_insert_uses_select_not_values_for_parse_json(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    main(_make_request(VALID_SO_BODY))

    insert_sql = _service_insert_call(cursor).args[0]
    assert "PARSE_JSON" in insert_sql
    assert "SELECT" in insert_sql
    assert "VALUES" not in insert_sql


@patch("src.functions.ingest_service_order.get_snowflake_connection")
def test_service_with_confidence_scores_returns_201(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    body = json.loads(json.dumps(VALID_SO_BODY))
    body["services"][0]["confidence_scores"] = {"mrc": 0.95, "bandwidth_mbps": 0.99}

    resp = main(_make_request(body))

    assert resp.status_code == 201
    params = _service_insert_call(cursor).args[1]
    assert json.dumps({"mrc": 0.95, "bandwidth_mbps": 0.99}) in params


@patch("src.functions.ingest_service_order.get_snowflake_connection")
def test_service_without_confidence_scores_uses_empty_json_not_null_string(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    body = json.loads(json.dumps(VALID_SO_BODY))
    body["services"][0].pop("confidence_scores", None)

    resp = main(_make_request(body))

    assert resp.status_code == 201
    params = _service_insert_call(cursor).args[1]
    assert "{}" in params
    assert "null" not in params
