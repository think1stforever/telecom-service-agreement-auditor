import json
import uuid

import azure.functions as func

from src.shared import (
    get_snowflake_connection,
    log_info,
    log_error,
    start_producer_span,
)
from src.shared.service_order_writer import write_service_order


bp = func.Blueprint()


@bp.function_name(name="sa_sub_ingest_service_order")
@bp.route(route="sa_sub_ingest_service_order", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def main(req: func.HttpRequest) -> func.HttpResponse:
    run_id = str(uuid.uuid4())

    with start_producer_span("ingest_service_order", attributes={"sa.run_id": run_id}):
        try:
            body = req.get_json()
        except ValueError:
            log_error("ingest_service_order_invalid_json", run_id=run_id)
            return func.HttpResponse(
                json.dumps({"error": "Invalid JSON body"}),
                status_code=400,
                mimetype="application/json",
            )

        missing = [
            f
            for f in ("so_id", "provider", "customer", "total_mrc")
            if body.get(f) in (None, "")
        ]
        if missing:
            log_error("ingest_service_order_missing_fields", run_id=run_id, missing=missing)
            return func.HttpResponse(
                json.dumps({"error": "Missing required fields", "fields": missing}),
                status_code=400,
                mimetype="application/json",
            )

        try:
            ethernet_mrc = float(body.get("ethernet_mrc") or 0)
            internet_mrc = float(body.get("internet_mrc") or 0)
            total_mrc = float(body.get("total_mrc") or 0)
            ethernet_nrc = float(body.get("ethernet_nrc") or 0)
            internet_nrc = float(body.get("internet_nrc") or 0)
            total_nrc = float(body.get("total_nrc") or 0)
        except (ValueError, TypeError) as exc:
            log_error("ingest_service_order_invalid_numeric", run_id=run_id, exc=exc)
            return func.HttpResponse(
                json.dumps({"error": "Non-numeric value in charge field", "detail": str(exc)}),
                status_code=400,
                mimetype="application/json",
            )

        errors = []
        if abs((ethernet_mrc + internet_mrc) - total_mrc) > 0.01:
            errors.append({
                "field": "total_mrc",
                "expected": ethernet_mrc + internet_mrc,
                "actual": total_mrc,
                "message": "ethernet_mrc + internet_mrc must equal total_mrc",
            })
        if abs((ethernet_nrc + internet_nrc) - total_nrc) > 0.01:
            errors.append({
                "field": "total_nrc",
                "expected": ethernet_nrc + internet_nrc,
                "actual": total_nrc,
                "message": "ethernet_nrc + internet_nrc must equal total_nrc",
            })

        if errors:
            log_error("ingest_service_order_reconciliation_failed", run_id=run_id,
                      so_id=body.get("so_id"), errors=errors)
            return func.HttpResponse(
                json.dumps({"error": "Reconciliation failed", "details": errors}),
                status_code=422,
                mimetype="application/json",
            )

        try:
            conn = get_snowflake_connection()
            try:
                cursor = conn.cursor()
                try:
                    services_created = write_service_order(cursor, body)
                finally:
                    cursor.close()
            finally:
                conn.close()
        except Exception as exc:
            log_error("ingest_service_order_failed", run_id=run_id,
                      so_id=body.get("so_id"), exc=exc)
            return func.HttpResponse(
                json.dumps({"error": "Service order ingest failed", "run_id": run_id}),
                status_code=500,
                mimetype="application/json",
            )

        log_info(
            "service_order_ingested",
            run_id=run_id,
            so_id=body["so_id"],
            services_created=services_created,
        )

        return func.HttpResponse(
            json.dumps({"so_id": body["so_id"], "services_created": services_created}),
            status_code=201,
            mimetype="application/json",
        )
