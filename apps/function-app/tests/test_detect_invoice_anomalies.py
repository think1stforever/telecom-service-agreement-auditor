import json
from unittest.mock import MagicMock, patch

import azure.functions as func


def _make_request(body: dict) -> func.HttpRequest:
    return func.HttpRequest(
        method="POST",
        url="/api/sa_sub_detect_invoice_anomalies",
        body=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        params={},
    )


@patch("src.functions.detect_invoice_anomalies.get_snowflake_connection")
def test_valid_invoice_calls_both_procedures(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = (json.dumps({"anomalies_found": 2}),)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request({"invoice_id": "INV-001"})

    from src.functions.detect_invoice_anomalies import main
    resp = main(req)

    assert resp.status_code == 200
    calls = cursor.execute.call_args_list
    assert any("sp_compare_invoice_to_contract" in str(c) for c in calls)
    assert any("sp_detect_anomalies" in str(c) for c in calls)


def test_missing_invoice_id_returns_400():
    req = _make_request({})

    from src.functions.detect_invoice_anomalies import main
    resp = main(req)

    assert resp.status_code == 400
    body = json.loads(resp.get_body())
    assert "invoice_id" in body.get("error", "")


@patch("src.functions.detect_invoice_anomalies.get_snowflake_connection")
def test_snowflake_error_returns_500(mock_conn):
    mock_conn.side_effect = Exception("Connection refused")

    req = _make_request({"invoice_id": "INV-001"})

    from src.functions.detect_invoice_anomalies import main
    resp = main(req)

    assert resp.status_code == 500
    body_text = resp.get_body().decode()
    body = json.loads(body_text)
    assert "error" in body
    assert "run_id" in body
    assert "Connection refused" not in body_text
