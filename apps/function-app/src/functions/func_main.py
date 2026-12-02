import json
import uuid
from datetime import datetime, timedelta, timezone

import azure.functions as func
from azure.cosmos.exceptions import CosmosResourceNotFoundError
from azure.storage.blob import BlobServiceClient, generate_container_sas, ContainerSasPermissions
from snowflake.connector.errors import Error as SnowflakeError

from src.functions.historical_line_items import normalize_identity
from src.functions.historical_orchestration import (
    HISTORICAL_CONTENT_TYPE,
    historical_enabled,
    query_historical_findings,
)
from src.shared import (
    AadTokenValidationError,
    ConfigError,
    cosmos_container,
    download_blob_bytes,
    get_snowflake_connection,
    get_azure_credential,
    require_env,
    log_info,
    log_error,
    start_producer_span,
    validate_aad_access_token,
)

bp = func.Blueprint()
HISTORICAL_REVIEW_ROLE = "service-agreements-finance-review-owner"

UI_SUPPRESSED_ANOMALY_TYPES = ("MISSING_CONTRACTED_CHARGE", "PRICE_VARIANCE")
ANOMALY_QUERY_LIMIT = 1000


@bp.function_name(name="sa_func_main")
@bp.route(route="sa_func_main/{*path}", methods=["GET", "POST"], auth_level=func.AuthLevel.ANONYMOUS)
def main(req: func.HttpRequest) -> func.HttpResponse:
    run_id = str(uuid.uuid4())
    method = req.method.upper()
    path = req.route_params.get("path", "").strip("/")

    if not path:
        url_parts = req.url.split("?")[0].rstrip("/").split("/")
        path = "/".join(url_parts[-2:]) if len(url_parts) >= 2 else ""

    with start_producer_span("sa_func_main", attributes={"http.method": method, "sa.path": path, "sa.run_id": run_id}):
        log_info("sa_func_main: request received", run_id=run_id, method=method, path=path)

        if method == "GET" and path == "health":
            return func.HttpResponse(
                json.dumps({"status": "ok", "service": "sa"}),
                status_code=200,
                mimetype="application/json",
            )

        if method == "POST" and path == "orderforms/sas":
            return _mint_sas(run_id)

        if method == "POST" and path == "anomalies":
            return _query_anomalies_bulk(req, run_id)

        if method == "GET" and path == "anomalies":
            return _query_anomalies(req, run_id)

        if method == "GET" and path == "invoice-charges":
            return _query_invoice_charges(req, run_id)

        if method == "GET" and path == "cost-history":
            return _query_invoice_cost_history(req, run_id)

        if method == "GET" and path == "service-orders":
            return _query_service_orders(req, run_id)

        if method == "GET" and path == "service-orders/pdf":
            return _stream_service_order_pdf(req, run_id)

        if method == "GET" and path == "historical-anomalies":
            return _query_historical_anomalies(req, run_id)

        log_error("sa_func_main: route not found", run_id=run_id, method=method, path=path)
        return func.HttpResponse(
            json.dumps({"error": "Not found"}),
            status_code=404,
            mimetype="application/json",
        )


def historical_anomalies(req: func.HttpRequest) -> func.HttpResponse:
    run_id = str(uuid.uuid4())
    return _query_historical_anomalies(req, run_id)


def _verified_historical_scope(req: func.HttpRequest) -> tuple[str, str] | None:
    claims = validate_aad_access_token(req.headers.get("Authorization", ""))
    if not isinstance(claims, dict) or not (claims.get("sub") or claims.get("oid")):
        return None
    claim_values: dict[str, list[str]] = {}
    for claim_type, claim_value in claims.items():
        normalized_type = normalize_identity(claim_type)
        values = claim_value if isinstance(claim_value, (list, tuple)) else (claim_value,)
        for value in values:
            if normalized_type and value is not None:
                claim_values.setdefault(normalized_type, []).append(str(value))
    roles = {
        normalize_identity(value)
        for value in claim_values.get("roles", []) + claim_values.get("role", [])
    }
    if normalize_identity(HISTORICAL_REVIEW_ROLE) not in roles:
        return None

    def single_scope(claim_type: str) -> str:
        values = {normalize_identity(value) for value in claim_values.get(claim_type, ())}
        return next(iter(values)) if len(values) == 1 else ""

    account_scope = single_scope("sa-account-scope-key")
    vendor_scope = single_scope("sa-vendor-scope-key")
    if not account_scope or not vendor_scope or len(account_scope) > 256 or len(vendor_scope) > 256:
        return None
    return account_scope, vendor_scope


def _query_historical_anomalies(req: func.HttpRequest, run_id: str) -> func.HttpResponse:
    if not historical_enabled():
        return _error("Not found", 404, run_id)
    try:
        scope = _verified_historical_scope(req)
    except AadTokenValidationError:
        return _error("Unauthorized", 401, run_id)
    except ConfigError as exc:
        log_error("historical_auth_configuration_failed", run_id=run_id, exc=exc)
        return _error("Historical authentication is not configured", 500, run_id)
    if scope is None:
        return _error("Unauthorized", 401, run_id)
    try:
        limit = int((req.params.get("limit") or "100").strip())
    except (TypeError, ValueError):
        return _error("limit must be an integer", 400, run_id)
    if limit < 1 or limit > 100:
        return _error("limit must be between 1 and 100", 400, run_id)

    connection = None
    try:
        connection = get_snowflake_connection()
        projected = query_historical_findings(
            connection,
            account_scope_key=scope[0],
            vendor_scope_key=scope[1],
            limit=limit,
        )
        log_info("historical_anomalies_queried", run_id=run_id, result_count=len(projected))
        return func.HttpResponse(
            json.dumps(projected, default=str),
            status_code=200,
            mimetype=HISTORICAL_CONTENT_TYPE,
        )
    except Exception as exc:
        log_error("historical_anomalies_query_failed", run_id=run_id, exc=exc)
        return _error("Failed to query historical anomalies", 500, run_id)
    finally:
        if connection is not None:
            connection.close()


def _mint_sas(run_id: str) -> func.HttpResponse:
    account_name = require_env("BLOB_ACCOUNT_NAME")
    container = require_env("SA_ORDERFORMS_CONTAINER")

    credential = get_azure_credential()
    blob_service = BlobServiceClient(
        account_url=f"https://{account_name}.blob.core.windows.net",
        credential=credential,
    )

    start_time = datetime.now(timezone.utc)
    expiry_time = start_time + timedelta(hours=1)

    user_delegation_key = blob_service.get_user_delegation_key(start_time, expiry_time)

    sas_token = generate_container_sas(
        account_name=account_name,
        container_name=container,
        user_delegation_key=user_delegation_key,
        permission=ContainerSasPermissions(write=True, create=True),
        expiry=expiry_time,
        start=start_time,
    )

    sas_url = f"https://{account_name}.blob.core.windows.net/{container}?{sas_token}"

    log_info("sas_minted", run_id=run_id, container=container)

    return func.HttpResponse(
        json.dumps({"sas_url": sas_url}),
        status_code=200,
        mimetype="application/json",
    )


def _query_anomalies(req: func.HttpRequest, run_id: str) -> func.HttpResponse:
    invoice_number = (req.params.get("invoice_number") or "").strip()
    invoice_id = (req.params.get("invoice_id") or "").strip()
    so_id = (req.params.get("so_id") or "").strip()
    status = (req.params.get("status") or "").strip()
    severity = (req.params.get("severity") or "").strip()

    conditions = []
    params = []

    if invoice_number:
        conditions.append(
            "invoice_id = ("
            "SELECT invoice_id FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
            "WHERE invoice_number = %s ORDER BY ingested_at DESC LIMIT 1)"
        )
        params.append(invoice_number)
    elif invoice_id:
        conditions.append("invoice_id = %s")
        params.append(invoice_id)
    if so_id:
        conditions.append("so_id = %s")
        params.append(so_id)
    if status:
        conditions.append("status = %s")
        params.append(status)
    if severity:
        conditions.append("severity = %s")
        params.append(severity)

    if UI_SUPPRESSED_ANOMALY_TYPES:
        suppressed = ", ".join(["%s"] * len(UI_SUPPRESSED_ANOMALY_TYPES))
        conditions.append(f"anomaly_type NOT IN ({suppressed})")
        params.extend(UI_SUPPRESSED_ANOMALY_TYPES)

    query = "SELECT * FROM ANOMALIES"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += f" ORDER BY detected_at DESC LIMIT {ANOMALY_QUERY_LIMIT}"

    conn = get_snowflake_connection()
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(query, tuple(params) if params else None)
            columns = [desc[0] for desc in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            cursor.close()
    finally:
        conn.close()

    log_info("anomalies_queried", run_id=run_id, result_count=len(rows))

    return func.HttpResponse(
        json.dumps(rows, default=str),
        status_code=200,
        mimetype="application/json",
    )


MAX_BULK_INVOICE_NUMBERS = 500


def _query_anomalies_bulk(req: func.HttpRequest, run_id: str) -> func.HttpResponse:
    try:
        body = req.get_json()
    except ValueError:
        return _error("Request body must be valid JSON", 400, run_id)

    if not isinstance(body, dict) or not isinstance(body.get("invoice_numbers"), list):
        return _error("invoice_numbers must be a non-empty array", 400, run_id)

    invoice_numbers = [str(number).strip() for number in body["invoice_numbers"]]
    invoice_numbers = [number for number in invoice_numbers if number]
    invoice_numbers = list(dict.fromkeys(invoice_numbers))

    if not invoice_numbers:
        return _error("invoice_numbers must be a non-empty array", 400, run_id)

    if len(invoice_numbers) > MAX_BULK_INVOICE_NUMBERS:
        return _error(
            f"invoice_numbers exceeds the maximum of {MAX_BULK_INVOICE_NUMBERS} per request",
            400,
            run_id,
        )

    results = {number: {"has_anomaly": False, "count": 0} for number in invoice_numbers}

    placeholders = ", ".join(["%s"] * len(invoice_numbers))
    query_params = list(invoice_numbers)
    suppressed_filter = ""
    if UI_SUPPRESSED_ANOMALY_TYPES:
        suppressed = ", ".join(["%s"] * len(UI_SUPPRESSED_ANOMALY_TYPES))
        suppressed_filter = f" AND a.anomaly_type NOT IN ({suppressed})"
        query_params.extend(UI_SUPPRESSED_ANOMALY_TYPES)
    query = (
        "WITH latest_extract AS ("
        "SELECT invoice_number, invoice_id "
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
        f"WHERE invoice_number IN ({placeholders}) "
        "QUALIFY ROW_NUMBER() OVER (PARTITION BY invoice_number ORDER BY ingested_at DESC) = 1"
        ") "
        "SELECT le.invoice_number, COUNT(a.anomaly_id) AS anomaly_count "
        "FROM latest_extract le "
        f"LEFT JOIN ANOMALIES a ON a.invoice_id = le.invoice_id{suppressed_filter} "
        "GROUP BY le.invoice_number"
    )

    conn = get_snowflake_connection()
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(query, tuple(query_params))
            rows = cursor.fetchall()
        finally:
            cursor.close()
    finally:
        conn.close()

    for invoice_number, anomaly_count in rows:
        count = int(anomaly_count or 0)
        results[str(invoice_number)] = {"has_anomaly": count > 0, "count": count}

    log_info(
        "anomalies_bulk_queried",
        run_id=run_id,
        requested=len(invoice_numbers),
        matched=len(rows),
    )

    return func.HttpResponse(
        json.dumps(results),
        status_code=200,
        mimetype="application/json",
    )


def _query_invoice_charges(req: func.HttpRequest, run_id: str) -> func.HttpResponse:
    invoice_number = (req.params.get("invoice_number") or "").strip()
    invoice_id = (req.params.get("invoice_id") or "").strip()

    if not invoice_number and not invoice_id:
        return _error("invoice_number or invoice_id is required", 400, run_id)

    if invoice_number:
        invoice_filter = (
            "sic.invoice_id = ("
            "SELECT invoice_id FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
            "WHERE invoice_number = %s ORDER BY ingested_at DESC LIMIT 1)"
        )
        invoice_params = (invoice_number,)
    else:
        invoice_filter = "sic.invoice_id = %s"
        invoice_params = (invoice_id,)

    anomaly_type_filter = ""
    suppressed_params = ()
    if UI_SUPPRESSED_ANOMALY_TYPES:
        suppressed = ", ".join(["%s"] * len(UI_SUPPRESSED_ANOMALY_TYPES))
        anomaly_type_filter = f"AND anomaly_type NOT IN ({suppressed}) "
        suppressed_params = tuple(UI_SUPPRESSED_ANOMALY_TYPES)

    params = suppressed_params + invoice_params

    query = (
        "SELECT "
        "sic.charge_id, sic.invoice_id, sic.line_index, sic.circuit_id, "
        "sic.product_type, sic.description, "
        "sic.invoiced_amount, sic.contracted_amount, sic.delta_pct, sic.match_status, "
        "so.total_mrc AS so_total_mrc, "
        "a.anomaly_id, a.anomaly_type, a.severity, "
        "a.status AS anomaly_status, a.description AS anomaly_description, a.detected_at "
        "FROM SA_INVOICE_CHARGE sic "
        "LEFT JOIN SA_SERVICE_ORDER so "
        "ON so.so_id = sic.so_id AND so.is_current = TRUE "
        "LEFT JOIN ("
        "SELECT charge_id, anomaly_id, anomaly_type, severity, status, description, detected_at "
        "FROM ANOMALIES "
        "WHERE charge_id IS NOT NULL "
        + anomaly_type_filter +
        "QUALIFY ROW_NUMBER() OVER (PARTITION BY charge_id ORDER BY detected_at DESC) = 1"
        ") a ON a.charge_id = sic.charge_id "
        "WHERE sic.is_current = TRUE "
        "  AND " + invoice_filter + " "
        "ORDER BY sic.line_index"
    )

    conn = None
    cursor = None
    try:
        conn = get_snowflake_connection()
        cursor = conn.cursor()
        cursor.execute(query, params)
        columns = [desc[0] for desc in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    except SnowflakeError as exc:
        log_error("invoice_charges_query_failed", run_id=run_id, error=str(exc))
        return _error("Failed to query invoice charges", 500, run_id)
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None:
            conn.close()

    log_info("invoice_charges_queried", run_id=run_id, result_count=len(rows))

    return func.HttpResponse(
        json.dumps(rows, default=str),
        status_code=200,
        mimetype="application/json",
    )


def _query_invoice_cost_history(req: func.HttpRequest, run_id: str) -> func.HttpResponse:
    """Return 12-month recurring-cost context for one invoice's circuits.

    Inputs: ``invoice_number`` (preferred) or ``invoice_id`` query param.
    Output: ``{invoiceNumber, invoiceId, monthlyTotals[], circuitAverages[],
    previousCost, previousTax, previousTotal, avg12MonthCost, avg12MonthTax,
    avg12MonthTotal}`` where ``monthlyTotals`` powers the trend chart and
    ``circuitAverages`` powers each line's "vs last month" / "vs 12-mo avg"
    columns. Only recurring charges (``charge_type = 'MRC'``) are counted, so
    NRC/usage/adjustment lines never inflate the figures. Per-circuit values
    are aggregated to a (circuit, month) total first, then averaged, so a
    circuit with multiple MRC lines in one month is not double-weighted.

    The ``circuitAverages`` block (the per-line "vs last month" / "vs 12-mo avg"
    columns) is anchored to the REVIEWED invoice's own month: it covers the 12
    months immediately preceding that month, so "last month" is the month before
    the invoice and the 12-month average excludes the invoice's own month. When
    the invoice has no usable ``invoice_date`` that window falls back to the
    current month. ``monthlyTotals``/``previousCost``/``avg12MonthCost`` stay on
    the today-anchored trailing-12-month window; they feed a separately-owned
    summary card and are out of scope here. ``invoiceNumber`` and ``invoiceId``
    each echo only the identifier the caller supplied; the other is ``null``.
    Tax is not tracked in SA_INVOICE_CHARGE, so every ``*Tax`` field is 0.
    """
    invoice_number = (req.params.get("invoice_number") or "").strip()
    invoice_id = (req.params.get("invoice_id") or "").strip()

    if not invoice_number and not invoice_id:
        return _error("invoice_number or invoice_id is required", 400, run_id)

    if invoice_number:
        target_circuits = (
            "SELECT circuit_id FROM SA_INVOICE_CHARGE "
            "WHERE is_current = TRUE AND charge_type = 'MRC' AND invoice_id = ("
            "SELECT invoice_id FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
            "WHERE invoice_number = %s ORDER BY ingested_at DESC LIMIT 1)"
        )
        params = (invoice_number,)
    else:
        target_circuits = (
            "SELECT circuit_id FROM SA_INVOICE_CHARGE "
            "WHERE is_current = TRUE AND charge_type = 'MRC' AND invoice_id = %s"
        )
        params = (invoice_id,)

    recurring_charge_filter = "sic.charge_type = 'MRC'"
    # SA_INVOICE_CHARGE is SCD-Type-2 versioned; only current rows are live, so
    # exclude superseded versions to avoid double-counting (mirrors /invoice-charges).
    current_version_filter = "sic.is_current = TRUE"
    # Bucket by the invoice's own invoice_date, not by when the extract was
    # ingested. Backfilled invoices (12 months loaded in one ETL run) share the
    # same ingested_at bucket, which would collapse every historical charge into
    # one giant SUM and make MAX_BY return that inflated value as "last month".
    billing_month_expr = "le.invoice_date"
    # Per-row "Last Month" / "12-Mo Avg" columns (circuitAverages) anchor to the
    # REVIEWED invoice's own month, not to today. A reviewer opening a February
    # invoice expects "last month" to mean the prior January -- not whatever the
    # newest month in the table happens to be. Without this, a later invoice's
    # charge (e.g. an April early-termination fee) would surface as "last month"
    # on a February review.
    if invoice_number:
        anchor_query = (
            "SELECT DATE_TRUNC('month', invoice_date) "
            "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
            "WHERE invoice_number = %s AND invoice_date IS NOT NULL "
            "ORDER BY ingested_at DESC LIMIT 1"
        )
    else:
        anchor_query = (
            "SELECT DATE_TRUNC('month', invoice_date) "
            "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
            "WHERE invoice_id = %s AND invoice_date IS NOT NULL "
            "ORDER BY ingested_at DESC LIMIT 1"
        )
    # circuitAverages window: 12 months ending at the month immediately before
    # the reviewed invoice's month: [anchor - 12 months, anchor). MAX_BY over
    # this range is the most recent month strictly before the invoice ("last
    # month"), and AVG is a baseline that excludes the invoice's own month.
    invoice_anchored_window = (
        billing_month_expr + " >= DATEADD('month', -12, %s) "
        "AND " + billing_month_expr + " < %s"
    )
    # monthlyTotals / previousCost feed the separately-owned "Previous Month"
    # card and trend chart, which are out of scope for this change. Keep them on
    # the original today-anchored trailing-12-month window so that data path is
    # byte-for-byte unchanged.
    today_anchored_window = (
        billing_month_expr + " >= "
        "DATEADD('month', -11, DATE_TRUNC('month', CURRENT_TIMESTAMP()))"
    )
    # LLM_INVOICE_EXTRACT is keyed on invoice_extract_id, not invoice_id, so a
    # single invoice can (in principle) have multiple extract rows. Collapse to
    # one row per invoice_id so charges aren't fanned out if the extract table
    # later grows re-extract attempts. Scope the collapse to only the
    # invoice_ids that appear in SA_INVOICE_CHARGE for the target circuits so
    # we don't scan the entire extract table on every request.
    #
    # invoice_date is nullable. Prefer the latest non-null invoice_date; the
    # CASE inside MAX_BY hides null-dated rows from the "which is newest"
    # ranking (Snowflake's MAX_BY(x, y) skips rows where y is null). If every
    # extract row for an invoice has a null invoice_date, MAX_BY returns null
    # and we fall back to CAST(MAX(ingested_at) AS DATE) so the invoice still
    # participates in monthly totals -- just bucketed by ingest date. This
    # gracefully degrades instead of silently dropping the invoice.
    latest_invoice_extract = (
        "SELECT invoice_id, "
        "COALESCE("
        "MAX_BY(invoice_date, CASE WHEN invoice_date IS NOT NULL THEN ingested_at END), "
        "CAST(MAX(ingested_at) AS DATE)"
        ") AS invoice_date "
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT "
        "WHERE invoice_id IN ("
        "SELECT DISTINCT invoice_id FROM SA_INVOICE_CHARGE "
        "WHERE is_current = TRUE AND charge_type = 'MRC' "
        "AND circuit_id IN (" + target_circuits + ")"
        ") "
        "GROUP BY invoice_id"
    )
    monthly_query = (
        "SELECT TO_CHAR(" + billing_month_expr + ", 'YYYY-MM') AS MONTH, "
        "SUM(sic.invoiced_amount) AS TOTAL "
        "FROM SA_INVOICE_CHARGE sic "
        "JOIN (" + latest_invoice_extract + ") le "
        "ON le.invoice_id = sic.invoice_id "
        "WHERE sic.circuit_id IN (" + target_circuits + ") "
        "  AND " + current_version_filter + " "
        "  AND " + recurring_charge_filter + " "
        "  AND " + today_anchored_window + " "
        "GROUP BY TO_CHAR(" + billing_month_expr + ", 'YYYY-MM') "
        "ORDER BY MONTH"
    )
    averages_query = (
        "WITH circuit_month AS ("
        "SELECT sic.circuit_id AS CIRCUIT_ID, "
        "TO_CHAR(" + billing_month_expr + ", 'YYYY-MM') AS MONTH, "
        "SUM(sic.invoiced_amount) AS MONTH_TOTAL "
        "FROM SA_INVOICE_CHARGE sic "
        "JOIN (" + latest_invoice_extract + ") le "
        "ON le.invoice_id = sic.invoice_id "
        "WHERE sic.circuit_id IN (" + target_circuits + ") "
        "  AND " + current_version_filter + " "
        "  AND " + recurring_charge_filter + " "
        "  AND " + invoice_anchored_window + " "
        "GROUP BY sic.circuit_id, TO_CHAR(" + billing_month_expr + ", 'YYYY-MM')"
        ") "
        "SELECT CIRCUIT_ID, "
        "AVG(MONTH_TOTAL) AS AVG_12_MONTH_COST, "
        "MAX_BY(MONTH_TOTAL, MONTH) AS LAST_MONTH_COST "
        "FROM circuit_month "
        "GROUP BY CIRCUIT_ID "
        "ORDER BY CIRCUIT_ID"
    )

    conn = None
    cursor = None
    try:
        conn = get_snowflake_connection()
        cursor = conn.cursor()
        # Resolve the reviewed invoice's anchor month (used only by the
        # invoice-anchored averages_query). Fall back to the current month when
        # the invoice has no usable invoice_date so the window stays well-formed.
        cursor.execute(anchor_query, params)
        anchor_row = cursor.fetchone()
        anchor_month = (
            anchor_row[0]
            if anchor_row and anchor_row[0] is not None
            else datetime.now(timezone.utc).date().replace(day=1)
        )
        # target_circuits (one %s) is embedded twice per query -- once in the
        # latest_invoice_extract scope filter, once in the outer WHERE.
        # monthly_query is today-anchored (no anchor bind); averages_query is
        # invoice-anchored and binds the anchor month twice (lower + upper).
        cursor.execute(monthly_query, params + params)
        monthly_rows = cursor.fetchall()
        cursor.execute(
            averages_query, params + params + (anchor_month, anchor_month)
        )
        average_rows = cursor.fetchall()
    except SnowflakeError as exc:
        log_error("invoice_cost_history_query_failed", run_id=run_id, error=str(exc))
        return _error("Failed to query invoice cost history", 500, run_id)
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None:
            conn.close()

    monthly_totals = [
        {"month": str(month), "total": float(total or 0)}
        for month, total in monthly_rows
    ]
    circuit_averages = [
        {
            "circuit_id": str(circuit_id),
            "avg_12_month_cost": float(avg_cost or 0),
            "last_month_cost": float(last_cost or 0),
        }
        for circuit_id, avg_cost, last_cost in average_rows
    ]

    totals = [entry["total"] for entry in monthly_totals]
    avg_12_month_cost = round(sum(totals) / len(totals), 2) if totals else 0.0
    # "Previous" is the prior month; with fewer than two months there is no
    # prior month, so report 0.0. monthlyTotals/previousCost feed the
    # separately-owned Previous Month card and are intentionally left on the
    # original today-anchored behavior (out of scope for this change).
    previous_cost = totals[-2] if len(totals) >= 2 else 0.0

    payload = {
        "invoiceNumber": invoice_number or None,
        "invoiceId": invoice_id or None,
        "monthlyTotals": monthly_totals,
        "circuitAverages": circuit_averages,
        "previousCost": previous_cost,
        "previousTax": 0,
        "previousTotal": previous_cost,
        "avg12MonthCost": avg_12_month_cost,
        "avg12MonthTax": 0,
        "avg12MonthTotal": avg_12_month_cost,
    }

    log_info(
        "invoice_cost_history_queried",
        run_id=run_id,
        months=len(monthly_totals),
        circuits=len(circuit_averages),
    )

    return func.HttpResponse(
        json.dumps(payload, default=str),
        status_code=200,
        mimetype="application/json",
    )


def _error(message: str, status_code: int, run_id: str = None) -> func.HttpResponse:
    payload = {"error": message}
    if run_id:
        payload["run_id"] = run_id
    return func.HttpResponse(
        json.dumps(payload),
        status_code=status_code,
        mimetype="application/json",
    )


def _query_service_orders(req: func.HttpRequest, run_id: str) -> func.HttpResponse:
    circuit_id = (req.params.get("circuit_id") or "").strip()
    vendor_name = (req.params.get("vendor_name") or "").strip()
    if not circuit_id and not vendor_name:
        return _error("circuit_id or vendor_name query parameter is required", 400, run_id)

    try:
        with cosmos_container("service-orders") as container:
            if circuit_id and vendor_name:
                try:
                    result = container.read_item(
                        item=circuit_id,
                        partition_key=vendor_name,
                    )
                except CosmosResourceNotFoundError:
                    return _error("Service order not found", 404, run_id)
                response_body = result
            elif circuit_id:
                response_body = list(container.query_items(
                    query=(
                        "SELECT TOP 100 * FROM c WHERE c.id = @circuit_id"
                    ),
                    parameters=[{"name": "@circuit_id", "value": circuit_id}],
                    enable_cross_partition_query=True,
                ))
                if not response_body:
                    return _error("Service order not found", 404, run_id)
            else:
                response_body = list(container.query_items(
                    query=(
                        "SELECT TOP 100 * FROM c WHERE c.vendor_name = @vendor_name"
                    ),
                    parameters=[{"name": "@vendor_name", "value": vendor_name}],
                    partition_key=vendor_name,
                ))

        log_info(
            "service_orders_queried",
            run_id=run_id,
            circuit_id=circuit_id,
            vendor_name=vendor_name,
            result_count=len(response_body) if isinstance(response_body, list) else 1,
        )
        return func.HttpResponse(
            json.dumps(response_body, default=str),
            status_code=200,
            mimetype="application/json",
        )
    except Exception as exc:
        log_error(
            "service_orders_query_failed",
            run_id=run_id,
            circuit_id=circuit_id,
            vendor_name=vendor_name,
            exc=exc,
        )
        return _error("Failed to query service orders", 500, run_id)


def _is_sa_orderforms_blob_url(url: str, account_name: str) -> bool:
    from urllib.parse import urlparse

    if not url or not account_name:
        return False
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    if parsed.hostname != f"{account_name}.blob.core.windows.net":
        return False
    return parsed.path.lstrip("/").startswith("sa-orderforms/")


def _safe_pdf_filename(circuit_id: str) -> str:
    import re

    sanitized = re.sub(r"[^A-Za-z0-9._-]", "", circuit_id)
    return f"SOF-{sanitized or 'service-order'}.pdf"


def _stream_service_order_pdf(req: func.HttpRequest, run_id: str) -> func.HttpResponse:
    circuit_id = (req.params.get("circuit_id") or "").strip()
    vendor_name = (req.params.get("vendor_name") or "").strip()
    if not circuit_id or not vendor_name:
        return _error("circuit_id and vendor_name query parameters are required", 400, run_id)

    try:
        with cosmos_container("service-orders") as container:
            try:
                document = container.read_item(item=circuit_id, partition_key=vendor_name)
            except CosmosResourceNotFoundError:
                return _error("Service order not found", 404, run_id)

        pdf_url = ((document.get("url_attachments") or {}).get("pdf") or "").strip()
        if not pdf_url:
            return _error("Service order PDF not found", 404, run_id)
        if not _is_sa_orderforms_blob_url(pdf_url, require_env("BLOB_ACCOUNT_NAME")):
            log_error(
                "service_order_pdf_rejected_url",
                run_id=run_id,
                circuit_id=circuit_id,
                vendor_name=vendor_name,
            )
            return _error("Service order PDF not available", 404, run_id)

        pdf_bytes = download_blob_bytes(pdf_url)

        log_info(
            "service_order_pdf_streamed",
            run_id=run_id,
            circuit_id=circuit_id,
            vendor_name=vendor_name,
            byte_count=len(pdf_bytes),
        )
        return func.HttpResponse(
            body=pdf_bytes,
            status_code=200,
            mimetype="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{_safe_pdf_filename(circuit_id)}"'},
        )
    except Exception as exc:
        log_error(
            "service_order_pdf_failed",
            run_id=run_id,
            circuit_id=circuit_id,
            vendor_name=vendor_name,
            exc=exc,
        )
        return _error("Failed to retrieve service order PDF", 500, run_id)
