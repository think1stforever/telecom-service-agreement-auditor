import json
import uuid

import azure.functions as func
from azure.eventhub import EventData

from src.shared import (
    get_snowflake_connection,
    get_event_hub_producer,
    require_env,
    log_info,
    log_error,
    start_producer_span,
    inject_trace_context,
)


bp = func.Blueprint()


@bp.function_name(name="sa_sub_publish_anomaly")
@bp.route(route="sa_sub_publish_anomaly", methods=["POST"])
def main(req: func.HttpRequest) -> func.HttpResponse:
    run_id = str(uuid.uuid4())

    with start_producer_span("publish_anomaly", attributes={"sa.run_id": run_id}):
        try:
            body = req.get_json()
        except ValueError:
            log_error("publish_anomaly_invalid_json", run_id=run_id)
            return func.HttpResponse(
                json.dumps({"error": "Invalid JSON body"}),
                status_code=400,
                mimetype="application/json",
            )

        invoice_id = body.get("invoice_id")
        anomaly_ids = body.get("anomaly_ids", [])

        if not invoice_id:
            log_error("publish_anomaly_missing_invoice_id", run_id=run_id)
            return func.HttpResponse(
                json.dumps({"error": "Missing required field: invoice_id"}),
                status_code=400,
                mimetype="application/json",
            )

        if not isinstance(anomaly_ids, list):
            log_error("publish_anomaly_invalid_anomaly_ids", run_id=run_id)
            return func.HttpResponse(
                json.dumps({"error": "anomaly_ids must be a list"}),
                status_code=400,
                mimetype="application/json",
            )

        if not anomaly_ids:
            return func.HttpResponse(
                json.dumps({"published": 0}),
                status_code=200,
                mimetype="application/json",
            )

        conn_str = require_env("ANOMALY_EVENT_HUB_CONNECTION")
        hub_name = require_env("ANOMALY_EVENT_HUB_NAME")

        conn = get_snowflake_connection()
        producer = get_event_hub_producer(conn_str, hub_name)
        published = 0

        try:
            try:
                cursor = conn.cursor()
                try:
                    for anomaly_id in anomaly_ids:
                        cursor.execute(
                            "SELECT * FROM ANOMALIES WHERE anomaly_id = %s AND invoice_id = %s",
                            (anomaly_id, invoice_id),
                        )
                        row = cursor.fetchone()
                        if not row:
                            log_error(
                                "anomaly_not_found",
                                run_id=run_id,
                                anomaly_id=anomaly_id,
                                invoice_id=invoice_id,
                            )
                            continue

                        columns = [desc[0] for desc in cursor.description]
                        anomaly_data = dict(zip(columns, row))
                        anomaly_event = inject_trace_context(anomaly_data)

                        event_batch = producer.create_batch()
                        event_batch.add(EventData(json.dumps(anomaly_event, default=str)))
                        producer.send_batch(event_batch)

                        published += 1

                finally:
                    cursor.close()
            finally:
                conn.close()
                producer.close()
        except Exception as exc:
            log_error("publish_anomaly_failed", run_id=run_id,
                      invoice_id=invoice_id, exc=exc)
            return func.HttpResponse(
                json.dumps({"error": "Anomaly publish failed", "run_id": run_id}),
                status_code=500,
                mimetype="application/json",
            )

        log_info(
            "anomalies_published",
            run_id=run_id,
            invoice_id=invoice_id,
            published=published,
        )

        return func.HttpResponse(
            json.dumps({"published": published}),
            status_code=200,
            mimetype="application/json",
        )
