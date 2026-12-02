import json
import uuid

import azure.functions as func

from src.shared import (
    get_snowflake_connection,
    log_info,
    log_error,
    start_producer_span,
)


bp = func.Blueprint()


@bp.function_name(name="sa_sub_trigger_analysis")
@bp.route(route="sa_sub_trigger_analysis", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def main(req: func.HttpRequest) -> func.HttpResponse:
    run_id = str(uuid.uuid4())

    with start_producer_span("trigger_analysis", attributes={"sa.run_id": run_id}):
        try:
            body = req.get_json()
        except ValueError:
            log_error("trigger_analysis_invalid_json", run_id=run_id)
            return func.HttpResponse(
                json.dumps({"error": "Invalid JSON body"}),
                status_code=400,
                mimetype="application/json",
            )

        invoice_id = body.get("invoice_id")
        if not invoice_id:
            log_error("trigger_analysis_missing_invoice_id", run_id=run_id)
            return func.HttpResponse(
                json.dumps({"error": "Missing required field: invoice_id"}),
                status_code=400,
                mimetype="application/json",
            )

        try:
            conn = get_snowflake_connection()
            try:
                cursor = conn.cursor()
                try:
                    cursor.execute("CALL sp_compare_invoice_to_contract(%s)", (invoice_id,))
                    cursor.execute("CALL sp_detect_anomalies(%s)", (invoice_id,))
                    result = cursor.fetchone()

                    log_info("analysis_triggered", run_id=run_id, invoice_id=invoice_id)

                    response_data = json.loads(result[0]) if result else {"status": "completed"}
                    return func.HttpResponse(
                        json.dumps(response_data),
                        status_code=200,
                        mimetype="application/json",
                    )
                finally:
                    cursor.close()
            finally:
                conn.close()

        except Exception as e:
            log_error("analysis_failed", run_id=run_id, invoice_id=invoice_id, exc=e)
            return func.HttpResponse(
                json.dumps({"error": "Analysis failed", "run_id": run_id}),
                status_code=500,
                mimetype="application/json",
            )
