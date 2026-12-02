import json
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import azure.functions as func
from azure.cosmos.exceptions import CosmosResourceNotFoundError
from snowflake.connector.errors import ProgrammingError

from src.functions.func_main import (
    ANOMALY_QUERY_LIMIT,
    UI_SUPPRESSED_ANOMALY_TYPES,
    historical_anomalies,
    main,
)
from src.functions.historical_line_items import mask_scope_ref


def _make_request(
    method: str,
    path: str,
    body: bytes = b"",
    params: dict = None,
    headers: dict = None,
) -> func.HttpRequest:
    return func.HttpRequest(
        method=method,
        url=f"https://func-telecom-audit-dev.azurewebsites.net/api/{path}",
        body=body,
        headers={"Content-Type": "application/json", **(headers or {})},
        params=params or {},
        route_params={"path": path},
    )


def _token_claims(account_scope_key: str = "account-a", vendor_scope_key: str = "vendor-a") -> dict:
    return {
        "sub": "reviewer-1",
        "roles": ["service-agreements-finance-review-owner"],
        "sa_account_scope_key": account_scope_key,
        "sa_vendor_scope_key": vendor_scope_key,
    }


def test_get_health_returns_200():
    req = _make_request("GET", "health")
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert body["status"] == "ok"
    assert body["service"] == "sa"


@patch("src.functions.func_main.get_azure_credential")
@patch("src.functions.func_main.require_env")
def test_post_contracts_sas_returns_url(mock_env, mock_cred):
    mock_env.side_effect = lambda k: {
        "BLOB_ACCOUNT_NAME": "testaccount",
        "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
    }[k]

    credential = MagicMock()
    mock_cred.return_value = credential

    with patch("src.functions.func_main.BlobServiceClient") as mock_blob_svc, \
         patch("src.functions.func_main.generate_container_sas") as mock_sas:
        mock_blob_svc.return_value.get_user_delegation_key.return_value = MagicMock()
        mock_sas.return_value = "sv=2023&sig=fakesig"

        req = _make_request("POST", "orderforms/sas")
        resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert "sas_url" in body
    assert "testaccount" in body["sas_url"]


def _sas_env(key):
    return {
        "BLOB_ACCOUNT_NAME": "testaccount",
        "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
    }[key]


@patch("src.functions.func_main.get_azure_credential")
@patch("src.functions.func_main.require_env")
def test_orderforms_sas_url_has_account_container_and_token(mock_env, mock_cred):
    mock_env.side_effect = _sas_env
    mock_cred.return_value = MagicMock()

    with patch("src.functions.func_main.BlobServiceClient") as mock_blob_svc, \
         patch("src.functions.func_main.generate_container_sas") as mock_sas:
        mock_blob_svc.return_value.get_user_delegation_key.return_value = MagicMock()
        mock_sas.return_value = "sv=2023&sig=fakesig"

        resp = main(_make_request("POST", "orderforms/sas"))

    assert resp.status_code == 200
    sas_url = json.loads(resp.get_body())["sas_url"]
    assert sas_url == (
        "https://testaccount.blob.core.windows.net/sa-orderforms?sv=2023&sig=fakesig"
    )


@patch("src.functions.func_main.get_azure_credential")
@patch("src.functions.func_main.require_env")
def test_orderforms_sas_grants_write_and_create_only(mock_env, mock_cred):
    mock_env.side_effect = _sas_env
    mock_cred.return_value = MagicMock()

    with patch("src.functions.func_main.BlobServiceClient") as mock_blob_svc, \
         patch("src.functions.func_main.generate_container_sas") as mock_sas:
        mock_blob_svc.return_value.get_user_delegation_key.return_value = MagicMock()
        mock_sas.return_value = "sig"

        main(_make_request("POST", "orderforms/sas"))

    kwargs = mock_sas.call_args.kwargs
    assert kwargs["account_name"] == "testaccount"
    assert kwargs["container_name"] == "sa-orderforms"
    permission = kwargs["permission"]
    assert permission.write is True
    assert permission.create is True
    assert permission.read is False
    assert permission.delete is False
    assert kwargs["expiry"] > kwargs["start"]


@patch("src.functions.func_main.get_azure_credential")
@patch("src.functions.func_main.require_env")
def test_orderforms_sas_uses_one_hour_user_delegation_key(mock_env, mock_cred):
    mock_env.side_effect = _sas_env
    mock_cred.return_value = MagicMock()

    with patch("src.functions.func_main.BlobServiceClient") as mock_blob_svc, \
         patch("src.functions.func_main.generate_container_sas") as mock_sas:
        delegation_key = MagicMock()
        mock_blob_svc.return_value.get_user_delegation_key.return_value = delegation_key
        mock_sas.return_value = "sig"

        main(_make_request("POST", "orderforms/sas"))

    get_udk = mock_blob_svc.return_value.get_user_delegation_key
    get_udk.assert_called_once()
    start_arg, expiry_arg = get_udk.call_args.args
    assert (expiry_arg - start_arg) == timedelta(hours=1)
    assert mock_sas.call_args.kwargs["user_delegation_key"] is delegation_key


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_anomalies_queries_table(mock_conn):
    cursor = MagicMock()
    cursor.description = [("anomaly_id",), ("invoice_id",), ("severity",)]
    cursor.fetchall.return_value = [
        ("a1", "inv1", "high"),
    ]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "anomalies", params={"invoice_id": "inv1"})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert isinstance(body, list)
    assert len(body) == 1
    assert body[0]["anomaly_id"] == "a1"


def test_historical_route_is_disabled_without_feature_flag(monkeypatch):
    monkeypatch.delenv("SA_HIST_ENABLED", raising=False)
    req = _make_request("GET", "historical-anomalies")

    with patch("src.functions.func_main.get_snowflake_connection") as mock_conn:
        resp = historical_anomalies(req)

    assert resp.status_code == 404
    mock_conn.assert_not_called()


def test_anonymous_wildcard_dispatches_historical_route(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    req = _make_request("GET", "historical-anomalies")

    with patch("src.functions.func_main.get_snowflake_connection") as mock_conn:
        resp = main(req)

    assert resp.status_code == 401
    mock_conn.assert_not_called()


def test_historical_route_requires_verified_scoped_principal(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    req = _make_request("GET", "historical-anomalies")

    with patch("src.functions.func_main.get_snowflake_connection") as mock_conn:
        resp = historical_anomalies(req)

    assert resp.status_code == 401
    mock_conn.assert_not_called()


def test_historical_route_rejects_spoofed_platform_principal_without_signed_bearer_token(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    req = _make_request(
        "GET",
        "historical-anomalies",
        headers={"x-ms-client-principal": "spoofed"},
    )

    with patch("src.functions.func_main.get_snowflake_connection") as mock_conn:
        resp = historical_anomalies(req)

    assert resp.status_code == 401
    mock_conn.assert_not_called()


def test_historical_route_rejects_conflicting_scope_claims(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    claims = {
        "sub": "reviewer-1",
        "roles": ["service-agreements-finance-review-owner"],
        "sa_account_scope_key": ["account-a", "account-b"],
        "sa_vendor_scope_key": "vendor-a",
    }

    with patch("src.functions.func_main.validate_aad_access_token", return_value=claims), \
         patch("src.functions.func_main.get_snowflake_connection") as mock_conn:
        resp = historical_anomalies(
            _make_request(
                "GET",
                "historical-anomalies",
                headers={"Authorization": "Bearer signed-token"},
            )
        )

    assert resp.status_code == 401
    mock_conn.assert_not_called()


@patch("src.functions.func_main.get_snowflake_connection")
def test_historical_route_queries_only_claimed_scope(mock_conn, monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")
    cursor = MagicMock()
    cursor.description = [("FINDING_ID",)]
    cursor.fetchall.return_value = []
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request(
        "GET",
        "historical-anomalies",
        headers={"Authorization": "Bearer signed-token"},
    )
    with patch("src.functions.func_main.validate_aad_access_token", return_value=_token_claims()):
        resp = main(req)

    assert resp.status_code == 200
    assert json.loads(resp.get_body()) == []
    public_query, public_params = cursor.execute.call_args_list[0].args
    legacy_query, legacy_params = cursor.execute.call_args_list[1].args
    assert "SA_HIST_FINDING_PUBLIC" in public_query
    assert "SELECT *" not in public_query
    assert public_params == (mask_scope_ref("account-a"), mask_scope_ref("vendor-a"), 100)
    assert "SA_HIST_FINDING" in legacy_query
    assert "SELECT *" not in legacy_query
    assert legacy_params == ("account-a", "vendor-a", 100)


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_anomalies_by_invoice_number_uses_subquery(mock_conn):
    cursor = MagicMock()
    cursor.description = [("anomaly_id",), ("invoice_id",), ("severity",)]
    cursor.fetchall.return_value = [("a2", "inv2", "medium")]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "anomalies", params={"invoice_number": "INV-12345"})
    resp = main(req)

    assert resp.status_code == 200
    executed_query = cursor.execute.call_args[0][0]
    assert "INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT" in executed_query
    assert "invoice_number = %s" in executed_query
    assert "ORDER BY ingested_at DESC LIMIT 1" in executed_query
    assert cursor.execute.call_args[0][1] == ("INV-12345",) + UI_SUPPRESSED_ANOMALY_TYPES


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_anomalies_invoice_number_takes_priority_over_invoice_id(mock_conn):
    cursor = MagicMock()
    cursor.description = [("anomaly_id",)]
    cursor.fetchall.return_value = []
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request(
        "GET", "anomalies",
        params={"invoice_number": "INV-999", "invoice_id": "should-be-ignored"},
    )
    main(req)

    executed_query = cursor.execute.call_args[0][0]
    assert "LLM_INVOICE_EXTRACT" in executed_query
    assert cursor.execute.call_args[0][1] == ("INV-999",) + UI_SUPPRESSED_ANOMALY_TYPES


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_anomalies_strips_whitespace_from_invoice_number(mock_conn):
    cursor = MagicMock()
    cursor.description = [("anomaly_id",)]
    cursor.fetchall.return_value = []
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "anomalies", params={"invoice_number": "  INV-123  "})
    main(req)

    assert cursor.execute.call_args[0][1] == ("INV-123",) + UI_SUPPRESSED_ANOMALY_TYPES


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_anomalies_suppresses_rule10_type(mock_conn):
    cursor = MagicMock()
    cursor.description = [("anomaly_id",)]
    cursor.fetchall.return_value = []
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    main(_make_request("GET", "anomalies", params={"invoice_id": "inv1"}))

    executed_query, executed_params = cursor.execute.call_args[0]
    assert "MISSING_CONTRACTED_CHARGE" in UI_SUPPRESSED_ANOMALY_TYPES
    assert "anomaly_type NOT IN" in executed_query
    assert f"LIMIT {ANOMALY_QUERY_LIMIT}" in executed_query
    assert ANOMALY_QUERY_LIMIT > 100
    for suppressed_type in UI_SUPPRESSED_ANOMALY_TYPES:
        assert suppressed_type in executed_params


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_anomalies_suppresses_price_variance_but_keeps_sof(mock_conn):
    cursor = MagicMock()
    cursor.description = [("anomaly_id",)]
    cursor.fetchall.return_value = []
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    main(_make_request("GET", "anomalies", params={"invoice_id": "inv1"}))

    executed_query, executed_params = cursor.execute.call_args[0]
    assert "PRICE_VARIANCE" in UI_SUPPRESSED_ANOMALY_TYPES
    assert "PRICE_VARIANCE_SOF" not in UI_SUPPRESSED_ANOMALY_TYPES
    placeholders = ", ".join(["%s"] * len(UI_SUPPRESSED_ANOMALY_TYPES))
    assert f"anomaly_type NOT IN ({placeholders})" in executed_query
    assert "PRICE_VARIANCE" in executed_params


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_invoice_charges_by_invoice_number_returns_line_rows(mock_conn):
    cursor = MagicMock()
    cursor.description = [
        ("CHARGE_ID",), ("INVOICE_ID",), ("LINE_INDEX",), ("CIRCUIT_ID",),
        ("PRODUCT_TYPE",), ("DESCRIPTION",),
        ("INVOICED_AMOUNT",), ("CONTRACTED_AMOUNT",), ("DELTA_PCT",), ("MATCH_STATUS",),
        ("SO_TOTAL_MRC",),
        ("ANOMALY_ID",), ("ANOMALY_TYPE",), ("SEVERITY",),
        ("ANOMALY_STATUS",), ("ANOMALY_DESCRIPTION",), ("DETECTED_AT",),
    ]
    cursor.fetchall.return_value = [
        (
            "chg1", "inv1", 0, "900030-INET-AFN",
            "INET", "Internet 1G",
            100.0, 90.0, 11.11, "OVERBILLED",
            90.0,
            "a1", "RATE_VARIANCE", "high",
            "open", "Rate exceeds SOF", "2026-01-01T00:00:00Z",
        ),
    ]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "invoice-charges", params={"invoice_number": "INV-12345"})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert isinstance(body, list)
    assert len(body) == 1
    assert body[0]["CHARGE_ID"] == "chg1"
    assert body[0]["CONTRACTED_AMOUNT"] == 90.0
    assert body[0]["DELTA_PCT"] == 11.11
    assert body[0]["MATCH_STATUS"] == "OVERBILLED"
    assert body[0]["ANOMALY_ID"] == "a1"

    executed_query = cursor.execute.call_args[0][0]
    assert "SA_INVOICE_CHARGE" in executed_query
    assert "INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT" in executed_query
    assert cursor.execute.call_args[0][1] == UI_SUPPRESSED_ANOMALY_TYPES + ("INV-12345",)


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_invoice_charges_excludes_suppressed_types_in_subquery(mock_conn):
    cursor = MagicMock()
    cursor.description = [("CHARGE_ID",), ("INVOICE_ID",)]
    cursor.fetchall.return_value = [("chg1", "inv1")]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    main(_make_request("GET", "invoice-charges", params={"invoice_number": "INV-12345"}))

    executed_query, executed_params = cursor.execute.call_args[0]
    placeholders = ", ".join(["%s"] * len(UI_SUPPRESSED_ANOMALY_TYPES))
    anomaly_subquery_filter = (
        f"WHERE charge_id IS NOT NULL AND anomaly_type NOT IN ({placeholders}) QUALIFY"
    )
    assert anomaly_subquery_filter in executed_query
    assert executed_params == UI_SUPPRESSED_ANOMALY_TYPES + ("INV-12345",)


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_invoice_charges_by_invoice_id_returns_200(mock_conn):
    cursor = MagicMock()
    cursor.description = [("CHARGE_ID",), ("INVOICE_ID",)]
    cursor.fetchall.return_value = [("chg1", "inv1")]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "invoice-charges", params={"invoice_id": "inv1"})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert isinstance(body, list)
    assert body[0]["INVOICE_ID"] == "inv1"
    assert cursor.execute.call_args[0][1] == UI_SUPPRESSED_ANOMALY_TYPES + ("inv1",)


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_invoice_charges_prefers_invoice_number_when_both_supplied(mock_conn):
    cursor = MagicMock()
    cursor.description = [("CHARGE_ID",), ("INVOICE_ID",)]
    cursor.fetchall.return_value = [("chg1", "inv1")]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request(
        "GET", "invoice-charges",
        params={"invoice_number": "INV-999", "invoice_id": "should-be-ignored"},
    )
    resp = main(req)

    assert resp.status_code == 200
    executed_query = cursor.execute.call_args[0][0]
    assert "INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT" in executed_query
    assert cursor.execute.call_args[0][1] == UI_SUPPRESSED_ANOMALY_TYPES + ("INV-999",)


def test_get_invoice_charges_requires_invoice_identifier():
    req = _make_request("GET", "invoice-charges")
    resp = main(req)

    assert resp.status_code == 400
    body = json.loads(resp.get_body())
    assert "invoice_number or invoice_id is required" in body["error"]
    assert "run_id" in body


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_invoice_charges_returns_structured_500_on_snowflake_error(mock_conn):
    cursor = MagicMock()
    cursor.execute.side_effect = ProgrammingError(
        msg="SQL compilation error: invalid identifier 'SO.IS_CURRENT'"
    )
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "invoice-charges", params={"invoice_id": "inv1"})
    resp = main(req)

    assert resp.status_code == 500
    body = json.loads(resp.get_body())
    assert "error" in body
    assert "run_id" in body
    cursor.close.assert_called_once()
    connection.close.assert_called_once()


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_cost_history_by_invoice_number_returns_trend_and_averages(mock_conn):
    cursor = MagicMock()
    # First execute resolves the anchor month via fetchone; the monthly and
    # averages queries then use fetchall.
    cursor.fetchone.return_value = (date(2025, 10, 1),)
    cursor.fetchall.side_effect = [
        [("2025-08", 4500.0), ("2025-09", 4600.0)],
        [("CID-1", 4600.0, 4550.0), ("CID-2", 1500.0, 1500.0)],
    ]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "cost-history", params={"invoice_number": "INV-12345"})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert body["invoiceNumber"] == "INV-12345"
    assert body["monthlyTotals"] == [
        {"month": "2025-08", "total": 4500.0},
        {"month": "2025-09", "total": 4600.0},
    ]
    assert body["circuitAverages"][0] == {
        "circuit_id": "CID-1",
        "avg_12_month_cost": 4600.0,
        "last_month_cost": 4550.0,
    }
    # previousCost = second-to-last month total (today-anchored monthlyTotals,
    # out of scope); avg = mean of monthly totals.
    assert body["previousCost"] == 4500.0
    assert body["avg12MonthCost"] == 4550.0
    assert body["invoiceId"] is None

    # Call 0 resolves the anchor month from the reviewed invoice's invoice_date.
    anchor_query, anchor_params = cursor.execute.call_args_list[0].args
    assert "DATE_TRUNC('month', invoice_date)" in anchor_query
    assert anchor_params == ("INV-12345",)

    # Call 1 = monthly totals (today-anchored; feeds the out-of-scope card).
    monthly_query, monthly_params = cursor.execute.call_args_list[1].args
    assert "SA_INVOICE_CHARGE" in monthly_query
    assert "INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT" in monthly_query
    # target_circuits is embedded twice; the today-anchored query binds no anchor.
    assert monthly_params == ("INV-12345", "INV-12345")
    assert (
        "DATEADD('month', -11, DATE_TRUNC('month', CURRENT_TIMESTAMP()))"
        in monthly_query
    )

    # Call 2 = per-circuit averages (the per-row columns; invoice-anchored).
    averages_query, averages_params = cursor.execute.call_args_list[2].args
    # target_circuits twice + the anchor month bound twice (lower + upper).
    assert averages_params == (
        "INV-12345", "INV-12345", date(2025, 10, 1), date(2025, 10, 1),
    )
    assert "DATEADD('month', -12, %s)" in averages_query
    assert "CURRENT_TIMESTAMP()" not in averages_query
    # Endpoint contract is recurring-only: both aggregates must filter to MRC.
    assert "sic.charge_type = 'MRC'" in monthly_query
    assert "sic.charge_type = 'MRC'" in averages_query
    # SA_INVOICE_CHARGE is versioned: both aggregates must exclude superseded rows.
    assert "sic.is_current = TRUE" in monthly_query
    assert "sic.is_current = TRUE" in averages_query
    # circuitAverages must total each (circuit, month) before averaging so a
    # circuit with multiple MRC lines in one month is not double-weighted.
    assert (
        "GROUP BY sic.circuit_id, TO_CHAR(le.invoice_date, 'YYYY-MM')"
        in averages_query
    )
    # Both aggregates must bucket by the invoice's own invoice_date, not by
    # extract ingested_at.
    assert "TO_CHAR(le.ingested_at" not in monthly_query
    assert "TO_CHAR(le.ingested_at" not in averages_query
    assert "TO_CHAR(le.invoice_date, 'YYYY-MM')" in monthly_query
    assert "TO_CHAR(le.invoice_date, 'YYYY-MM')" in averages_query


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_cost_history_by_invoice_id_returns_empty_defaults(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = (date(2026, 1, 1),)
    cursor.fetchall.side_effect = [[], []]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "cost-history", params={"invoice_id": "inv1"})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert body["invoiceNumber"] is None
    assert body["invoiceId"] == "inv1"
    assert body["monthlyTotals"] == []
    assert body["circuitAverages"] == []
    assert body["avg12MonthCost"] == 0.0
    assert body["previousCost"] == 0.0
    # Anchor query binds the identifier once; monthly (today-anchored) binds it
    # twice; averages (invoice-anchored) binds it twice plus the anchor month.
    assert cursor.execute.call_args_list[0].args[1] == ("inv1",)
    assert cursor.execute.call_args_list[1].args[1] == ("inv1", "inv1")
    assert cursor.execute.call_args_list[2].args[1] == (
        "inv1", "inv1", date(2026, 1, 1), date(2026, 1, 1),
    )


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_cost_history_single_month_has_zero_previous_cost(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = (date(2026, 9, 1),)
    cursor.fetchall.side_effect = [
        [("2026-09", 5000.0)],
        [("CID-1", 5000.0, 5000.0)],
    ]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "cost-history", params={"invoice_number": "INV-1"})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    # One month of history => no prior month, so previous cost/total are 0.0.
    # (monthlyTotals/previousCost are today-anchored, out of scope here.)
    assert len(body["monthlyTotals"]) == 1
    assert body["previousCost"] == 0.0
    assert body["previousTotal"] == 0.0
    assert body["avg12MonthCost"] == 5000.0


def test_get_cost_history_requires_invoice_identifier():
    req = _make_request("GET", "cost-history")
    resp = main(req)

    assert resp.status_code == 400
    body = json.loads(resp.get_body())
    assert "invoice_number or invoice_id is required" in body["error"]
    assert "run_id" in body


@patch("src.functions.func_main.get_snowflake_connection")
def test_get_cost_history_returns_structured_500_on_snowflake_error(mock_conn):
    cursor = MagicMock()
    cursor.execute.side_effect = ProgrammingError(msg="SQL compilation error")
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "cost-history", params={"invoice_id": "inv1"})
    resp = main(req)

    assert resp.status_code == 500
    body = json.loads(resp.get_body())
    assert "error" in body
    assert "run_id" in body
    cursor.close.assert_called_once()
    connection.close.assert_called_once()


@patch("src.functions.func_main.cosmos_container")
def test_get_service_orders_queries_by_circuit_id(mock_cosmos):
    container = MagicMock()
    container.query_items.return_value = [{"id": "900030-INET-AFN", "vendor_name": "Apex Fiber"}]
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx

    req = _make_request("GET", "service-orders", params={"circuit_id": "900030-INET-AFN"})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert body[0]["id"] == "900030-INET-AFN"
    query = container.query_items.call_args.kwargs["query"]
    assert "c.id = @circuit_id" in query
    assert container.query_items.call_args.kwargs["enable_cross_partition_query"] is True


@patch("src.functions.func_main.cosmos_container")
def test_get_service_orders_reads_point_when_vendor_and_circuit_supplied(mock_cosmos):
    container = MagicMock()
    container.read_item.return_value = {"id": "900030-INET-AFN", "vendor_name": "Apex Fiber"}
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx

    req = _make_request(
        "GET",
        "service-orders",
        params={"circuit_id": "900030-INET-AFN", "vendor_name": "Apex Fiber"},
    )
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert body["id"] == "900030-INET-AFN"
    container.read_item.assert_called_once_with(
        item="900030-INET-AFN",
        partition_key="Apex Fiber",
    )


@patch("src.functions.func_main.cosmos_container")
def test_get_service_orders_queries_by_vendor_name(mock_cosmos):
    container = MagicMock()
    container.query_items.return_value = [{"id": "900030-INET-AFN", "vendor_name": "Apex Fiber"}]
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx

    req = _make_request("GET", "service-orders", params={"vendor_name": "Apex Fiber"})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert len(body) == 1
    kwargs = container.query_items.call_args.kwargs
    assert "c.vendor_name = @vendor_name" in kwargs["query"]
    assert kwargs["partition_key"] == "Apex Fiber"


def test_get_service_orders_requires_filter():
    req = _make_request("GET", "service-orders")
    resp = main(req)

    assert resp.status_code == 400
    body = json.loads(resp.get_body())
    assert "circuit_id or vendor_name" in body["error"]
    assert "run_id" in body


@patch("src.functions.func_main.cosmos_container")
def test_get_service_orders_point_read_not_found_includes_run_id(mock_cosmos):
    container = MagicMock()
    container.read_item.side_effect = CosmosResourceNotFoundError()
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx

    req = _make_request(
        "GET",
        "service-orders",
        params={"circuit_id": "missing", "vendor_name": "Apex Fiber"},
    )
    resp = main(req)

    assert resp.status_code == 404
    body = json.loads(resp.get_body())
    assert body["error"] == "Service order not found"
    assert "run_id" in body


@patch("src.functions.func_main.cosmos_container")
def test_get_service_orders_cross_partition_not_found_includes_run_id(mock_cosmos):
    container = MagicMock()
    container.query_items.return_value = []
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx

    req = _make_request("GET", "service-orders", params={"circuit_id": "missing"})
    resp = main(req)

    assert resp.status_code == 404
    body = json.loads(resp.get_body())
    assert body["error"] == "Service order not found"
    assert "run_id" in body


def _service_order_pdf_doc():
    return {
        "id": "900030-INET-AFN",
        "circuit_id": "900030-INET-AFN",
        "vendor_name": "Apex Fiber",
        "url_attachments": {
            "pdf": "https://testacct.blob.core.windows.net/sa-orderforms/processed/pdf/apex-fiber/doc.pdf"
        },
    }


def test_get_service_order_pdf_requires_circuit_and_vendor():
    resp = main(_make_request("GET", "service-orders/pdf", params={"circuit_id": "900030-INET-AFN"}))

    assert resp.status_code == 400
    body = json.loads(resp.get_body())
    assert "circuit_id and vendor_name" in body["error"]
    assert "run_id" in body


@patch.dict("os.environ", {"BLOB_ACCOUNT_NAME": "testacct"})
@patch("src.functions.func_main.download_blob_bytes")
@patch("src.functions.func_main.cosmos_container")
def test_get_service_order_pdf_streams_pdf(mock_cosmos, mock_download):
    container = MagicMock()
    container.read_item.return_value = _service_order_pdf_doc()
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx
    mock_download.return_value = b"%PDF-1.4 fake"

    resp = main(
        _make_request(
            "GET",
            "service-orders/pdf",
            params={"circuit_id": "900030-INET-AFN", "vendor_name": "Apex Fiber"},
        )
    )

    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    assert resp.headers["Content-Disposition"] == 'inline; filename="SOF-900030-INET-AFN.pdf"'
    assert resp.get_body() == b"%PDF-1.4 fake"
    mock_download.assert_called_once_with(
        "https://testacct.blob.core.windows.net/sa-orderforms/processed/pdf/apex-fiber/doc.pdf"
    )
    container.read_item.assert_called_once_with(
        item="900030-INET-AFN",
        partition_key="Apex Fiber",
    )


@patch.dict("os.environ", {"BLOB_ACCOUNT_NAME": "testacct"})
@patch("src.functions.func_main.download_blob_bytes")
@patch("src.functions.func_main.cosmos_container")
def test_get_service_order_pdf_sanitizes_filename(mock_cosmos, mock_download):
    container = MagicMock()
    container.read_item.return_value = _service_order_pdf_doc()
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx
    mock_download.return_value = b"%PDF-1.4 fake"

    resp = main(
        _make_request(
            "GET",
            "service-orders/pdf",
            params={"circuit_id": 'C-1"\r\nSet-Cookie: x', "vendor_name": "Apex Fiber"},
        )
    )

    assert resp.status_code == 200
    disposition = resp.headers["Content-Disposition"]
    assert "\r" not in disposition and "\n" not in disposition
    assert '"' not in disposition.split("filename=")[1].strip('"')
    assert disposition == 'inline; filename="SOF-C-1Set-Cookiex.pdf"'


@patch("src.functions.func_main.cosmos_container")
def test_get_service_order_pdf_404_when_document_missing(mock_cosmos):
    container = MagicMock()
    container.read_item.side_effect = CosmosResourceNotFoundError()
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx

    resp = main(
        _make_request(
            "GET",
            "service-orders/pdf",
            params={"circuit_id": "missing", "vendor_name": "Apex Fiber"},
        )
    )

    assert resp.status_code == 404
    assert "run_id" in json.loads(resp.get_body())


@patch("src.functions.func_main.cosmos_container")
def test_get_service_order_pdf_404_when_no_pdf_attachment(mock_cosmos):
    container = MagicMock()
    doc = _service_order_pdf_doc()
    doc["url_attachments"] = {}
    container.read_item.return_value = doc
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx

    resp = main(
        _make_request(
            "GET",
            "service-orders/pdf",
            params={"circuit_id": "900030-INET-AFN", "vendor_name": "Apex Fiber"},
        )
    )

    assert resp.status_code == 404


@patch.dict("os.environ", {"BLOB_ACCOUNT_NAME": "testacct"})
@patch("src.functions.func_main.download_blob_bytes")
@patch("src.functions.func_main.cosmos_container")
def test_get_service_order_pdf_rejects_foreign_blob_host(mock_cosmos, mock_download):
    container = MagicMock()
    doc = _service_order_pdf_doc()
    doc["url_attachments"] = {"pdf": "https://evil.example.com/sa-orderforms/doc.pdf"}
    container.read_item.return_value = doc
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx

    resp = main(
        _make_request(
            "GET",
            "service-orders/pdf",
            params={"circuit_id": "900030-INET-AFN", "vendor_name": "Apex Fiber"},
        )
    )

    assert resp.status_code == 404
    mock_download.assert_not_called()


@patch.dict("os.environ", {"BLOB_ACCOUNT_NAME": "testacct"})
@patch("src.functions.func_main.download_blob_bytes")
@patch("src.functions.func_main.cosmos_container")
def test_get_service_order_pdf_rejects_foreign_storage_account(mock_cosmos, mock_download):
    container = MagicMock()
    doc = _service_order_pdf_doc()
    doc["url_attachments"] = {"pdf": "https://otheracct.blob.core.windows.net/sa-orderforms/doc.pdf"}
    container.read_item.return_value = doc
    ctx = MagicMock()
    ctx.__enter__.return_value = container
    ctx.__exit__.return_value = False
    mock_cosmos.return_value = ctx

    resp = main(
        _make_request(
            "GET",
            "service-orders/pdf",
            params={"circuit_id": "900030-INET-AFN", "vendor_name": "Apex Fiber"},
        )
    )

    assert resp.status_code == 404
    mock_download.assert_not_called()


def test_unknown_path_returns_404():
    req = _make_request("GET", "nonexistent/path")
    resp = main(req)

    assert resp.status_code == 404
    body = json.loads(resp.get_body())
    assert "error" in body


def _bulk_anomalies_request(payload) -> func.HttpRequest:
    return _make_request("POST", "anomalies", body=json.dumps(payload).encode("utf-8"))


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_happy_path_aggregates_counts(mock_conn):
    cursor = MagicMock()
    cursor.fetchall.return_value = [("1001005", 2), ("1001006", 0)]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    resp = main(_bulk_anomalies_request({"invoice_numbers": ["1001005", "1001006"]}))

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert body["1001005"] == {"has_anomaly": True, "count": 2}
    assert body["1001006"] == {"has_anomaly": False, "count": 0}


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_defaults_missing_invoices_to_no_anomaly(mock_conn):
    cursor = MagicMock()
    cursor.fetchall.return_value = [("1001005", 3)]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    resp = main(_bulk_anomalies_request({"invoice_numbers": ["1001005", "0000000"]}))

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert body["1001005"] == {"has_anomaly": True, "count": 3}
    assert body["0000000"] == {"has_anomaly": False, "count": 0}


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_dedupes_and_runs_single_query(mock_conn):
    cursor = MagicMock()
    cursor.fetchall.return_value = [("1001005", 1)]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    resp = main(_bulk_anomalies_request({"invoice_numbers": ["1001005", "1001005", "1001006"]}))

    assert resp.status_code == 200
    assert cursor.execute.call_count == 1
    params = cursor.execute.call_args[0][1]
    assert list(params) == ["1001005", "1001006", *UI_SUPPRESSED_ANOMALY_TYPES]
    executed_query = cursor.execute.call_args[0][0]
    assert "IN (%s, %s)" in executed_query


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_uses_latest_extract_per_invoice_number(mock_conn):
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    main(_bulk_anomalies_request({"invoice_numbers": ["1001005"]}))

    executed_query = cursor.execute.call_args[0][0]
    assert "INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT" in executed_query
    assert "ROW_NUMBER() OVER (PARTITION BY invoice_number ORDER BY ingested_at DESC)" in executed_query


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_excludes_suppressed_types_from_count(mock_conn):
    cursor = MagicMock()
    cursor.fetchall.return_value = [("1001005", 0)]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    main(_bulk_anomalies_request({"invoice_numbers": ["1001005"]}))

    executed_query, executed_params = cursor.execute.call_args[0]
    join_clause = "LEFT JOIN ANOMALIES a ON a.invoice_id = le.invoice_id AND a.anomaly_type NOT IN"
    assert join_clause in executed_query
    assert list(executed_params) == ["1001005", *UI_SUPPRESSED_ANOMALY_TYPES]


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_empty_array_returns_400(mock_conn):
    resp = main(_bulk_anomalies_request({"invoice_numbers": []}))

    assert resp.status_code == 400
    mock_conn.assert_not_called()


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_missing_key_returns_400(mock_conn):
    resp = main(_bulk_anomalies_request({"not_invoice_numbers": ["1"]}))

    assert resp.status_code == 400
    mock_conn.assert_not_called()


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_non_array_body_returns_400(mock_conn):
    resp = main(_bulk_anomalies_request({"invoice_numbers": "1001005"}))

    assert resp.status_code == 400
    mock_conn.assert_not_called()


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_non_json_body_returns_400(mock_conn):
    req = _make_request("POST", "anomalies", body=b"not-json")
    resp = main(req)

    assert resp.status_code == 400
    mock_conn.assert_not_called()


@patch("src.functions.func_main.get_snowflake_connection")
def test_bulk_anomalies_rejects_more_than_500_numbers(mock_conn):
    payload = {"invoice_numbers": [str(n) for n in range(501)]}
    resp = main(_bulk_anomalies_request(payload))

    assert resp.status_code == 400
    mock_conn.assert_not_called()


# Regression: bucketing cost-history by extract ingested_at instead of by the
# invoice's own invoice_date collapses every historical charge into whichever
# month the backfill ran. In dev, one circuit's Last-Month showed $21,600
# (18 x $1,200 monthly charges summed) because all 18 invoices were ingested
# in the same month. Both aggregates must bucket by invoice_date, and the
# window must be anchored to the reviewed invoice's own month.
@patch("src.functions.func_main.get_snowflake_connection")
def test_cost_history_buckets_by_invoice_date_not_ingest_month(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = (date(2026, 2, 1),)
    cursor.fetchall.side_effect = [[], []]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "cost-history", params={"invoice_number": "INV-1"})
    resp = main(req)

    assert resp.status_code == 200
    all_sql = [call.args[0] for call in cursor.execute.call_args_list]
    # Three queries: anchor resolution, monthly totals, per-circuit averages.
    assert len(all_sql) == 3
    anchor_sql = [sql for sql in all_sql if "DATE_TRUNC('month', invoice_date)" in sql]
    assert len(anchor_sql) == 1, "expected one anchor-resolution query"
    aggregate_sql = [sql for sql in all_sql if "SUM(sic.invoiced_amount)" in sql]
    assert len(aggregate_sql) == 2, "expected monthly + averages queries"
    for sql in aggregate_sql:
        assert "TO_CHAR(le.ingested_at" not in sql, (
            "must not bucket months by extract ingested_at; backfilled "
            "invoices share one ingest month and would inflate last-month"
        )
        assert "TO_CHAR(le.invoice_date, 'YYYY-MM')" in sql, (
            "must bucket by the invoice's own invoice_date"
        )
        # The latest_invoice_extract dedupe CTE must be scoped to the invoice_ids
        # that actually appear in SA_INVOICE_CHARGE for the target circuits;
        # otherwise it collapses the entire extract table on every request as
        # LLM_INVOICE_EXTRACT grows.
        assert (
            "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
            "WHERE invoice_id IN ("
            "SELECT DISTINCT invoice_id FROM SA_INVOICE_CHARGE"
            in sql
        )
        # invoice_date is nullable on LLM_INVOICE_EXTRACT. Two nullability
        # concerns: (1) MAX_BY(invoice_date, ingested_at) alone could return
        # null if the latest ingested row has a null date -- so restrict the
        # MAX_BY ordering to non-null rows; (2) if EVERY extract row for an
        # invoice has null invoice_date, we must not silently drop it, so
        # fall back to CAST(MAX(ingested_at) AS DATE).
        assert (
            "MAX_BY(invoice_date, "
            "CASE WHEN invoice_date IS NOT NULL THEN ingested_at END)"
            in sql
        )
        assert "CAST(MAX(ingested_at) AS DATE)" in sql

    # Per-row columns (circuitAverages) are invoice-anchored: [anchor-12, anchor).
    # "Last month" is thus the month before the invoice, never a later month's
    # charge (e.g. an April termination fee surfacing on a February review).
    averages_sql = next(s for s in aggregate_sql if "GROUP BY sic.circuit_id" in s)
    assert "DATEADD('month', -12, %s)" in averages_sql
    assert "CURRENT_TIMESTAMP()" not in averages_sql, (
        "per-row averages must anchor to the invoice's month, not to today"
    )
    # monthlyTotals feeds the out-of-scope Previous Month card and stays on the
    # original today-anchored trailing-12-month window.
    monthly_sql = next(s for s in aggregate_sql if "GROUP BY sic.circuit_id" not in s)
    assert (
        "DATEADD('month', -11, DATE_TRUNC('month', CURRENT_TIMESTAMP()))"
        in monthly_sql
    )


# Regression: "last month" and "12-mo avg" must be relative to the invoice being
# reviewed, not to today. Reviewing a February invoice should look back from
# February -- so the window binds the reviewed invoice's own month, and when the
# invoice has no invoice_date the endpoint falls back to the current month
# rather than erroring or binding null.
@patch("src.functions.func_main.get_snowflake_connection")
def test_cost_history_falls_back_to_current_month_when_invoice_date_missing(mock_conn):
    cursor = MagicMock()
    cursor.fetchone.return_value = (None,)
    cursor.fetchall.side_effect = [[], []]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    req = _make_request("GET", "cost-history", params={"invoice_number": "INV-1"})
    resp = main(req)

    assert resp.status_code == 200
    # averages_query (call 2) is invoice-anchored and binds the fallback anchor.
    averages_params = cursor.execute.call_args_list[2].args[1]
    assert averages_params[0] == "INV-1"
    assert averages_params[1] == "INV-1"
    anchor_lower, anchor_upper = averages_params[2], averages_params[3]
    assert isinstance(anchor_lower, date)
    assert anchor_lower == anchor_upper
    # Fallback anchor is the first day of the current month, never null.
    assert anchor_lower.day == 1
