import json
from unittest.mock import MagicMock, patch

import azure.functions as func

from src.functions.publish_anomaly import main


def _make_request(body: dict) -> func.HttpRequest:
    return func.HttpRequest(
        method="POST",
        url="/api/publish-anomaly",
        body=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )


@patch("src.functions.publish_anomaly.get_event_hub_producer")
@patch("src.functions.publish_anomaly.get_snowflake_connection")
@patch("src.functions.publish_anomaly.require_env")
def test_valid_request_publishes_events(mock_env, mock_conn, mock_producer):
    mock_env.side_effect = lambda k: {
        "ANOMALY_EVENT_HUB_CONNECTION": "Endpoint=sb://test",
        "ANOMALY_EVENT_HUB_NAME": "sa-anomalies",
    }[k]

    cursor = MagicMock()
    cursor.fetchone.side_effect = [
        ("id1", "inv1", "so1", "c1", "overcharge", "high", "desc", 100, 80, 25.0, "rule", None, "open", None),
        ("id2", "inv1", "so1", "c1", "missing_service", "medium", "desc2", 50, 0, 100.0, "rule", None, "open", None),
    ]
    cursor.description = [
        ("anomaly_id",), ("invoice_id",), ("so_id",), ("contract_id",),
        ("anomaly_type",), ("severity",), ("description",),
        ("invoice_amount",), ("expected_amount",), ("delta_pct",),
        ("detection_method",), ("cortex_reasoning",), ("status",),
        ("event_hub_sequence_number",),
    ]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    mock_conn.return_value = connection

    producer = MagicMock()
    batch = MagicMock()
    producer.create_batch.return_value = batch
    mock_producer.return_value = producer

    req = _make_request({"invoice_id": "inv1", "anomaly_ids": ["id1", "id2"]})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert body["published"] == 2
    assert producer.send_batch.call_count == 2

    select_calls = [c for c in cursor.execute.call_args_list if "SELECT" in str(c[0][0])]
    assert len(select_calls) >= 2
    for c in select_calls:
        assert "invoice_id = %s" in c[0][0]
        assert c[0][1] == ("id1", "inv1") or c[0][1] == ("id2", "inv1")

    update_calls = [c for c in cursor.execute.call_args_list if "UPDATE ANOMALIES" in str(c[0][0])]
    assert update_calls == []


@patch("src.functions.publish_anomaly.require_env")
def test_empty_anomaly_ids_returns_zero(mock_env):
    mock_env.return_value = "dummy"

    req = _make_request({"invoice_id": "inv1", "anomaly_ids": []})
    resp = main(req)

    assert resp.status_code == 200
    body = json.loads(resp.get_body())
    assert body["published"] == 0
