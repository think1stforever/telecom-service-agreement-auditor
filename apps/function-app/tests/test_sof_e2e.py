import json
from unittest.mock import MagicMock

PIPELINE_ENV = {
    "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://local/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_EVENT_HUB_LISTEN_CONNECTION": "Endpoint=sb://local/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
    "SOF_ANALYSIS_EH_SEND_CONNECTION": "Endpoint=sb://local/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_ANALYSIS_EH_LISTEN_CONNECTION": "Endpoint=sb://local/;SharedAccessKeyName=k;SharedAccessKey=not-a-real-key",
    "SOF_ANALYSIS_EH_NAME": "eh-sa-sof-analysis",
    "BLOB_ACCOUNT_NAME": "testaccount",
    "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
}

VALIDATION_PASSED_INDEX = 17


def _service(with_locations: bool = True) -> dict:
    svc = {
        "service_family": "Ethernet",
        "product_type": "E-Line",
        "bandwidth_mbps": 1000,
        "mrc": 12500.00,
        "nrc": 250000.00,
    }
    if with_locations:
        svc["location_a"] = {"raw_address": "123 Main St, Portland, OR 97201"}
        svc["location_z"] = {"raw_address": "456 Oak Ave, Seattle, WA 98101"}
    return svc


def _extracted(services, total_mrc=27500.00, total_nrc=250000.00) -> dict:
    return {
        "so_id": "2025-10001",
        "provider": "Apex Fiber Networks LLC",
        "customer": "Meridian Health System",
        "order_type": "New",
        "effective_date": "2022-10-04",
        "term_months": 60,
        "ethernet_mrc": 12500.00,
        "ethernet_nrc": 250000.00,
        "internet_mrc": 15000.00,
        "internet_nrc": 0,
        "total_mrc": total_mrc,
        "total_nrc": total_nrc,
        "services": services,
    }


def _make_event(payload: dict) -> MagicMock:
    event = MagicMock()
    event.get_body.return_value = json.dumps(payload).encode("utf-8")
    event.sequence_number = 1
    return event


class _Pipeline:
    def __init__(self, sql_log):
        self.sql_log = sql_log

    def verbs(self):
        return [verb for verb, _ in self.sql_log]

    def has(self, table):
        return any(table in verb for verb in self.verbs())

    def count_insert(self, table):
        return sum(1 for verb in self.verbs() if verb.startswith(f"INSERT INTO {table}"))

    def merge_params(self, table):
        for verb, params in self.sql_log:
            if verb.startswith(f"MERGE INTO {table}"):
                return params
        return None


def _run_pipeline(monkeypatch, blob_name, blob_uri, extracted):
    for key, value in PIPELINE_ENV.items():
        monkeypatch.setenv(key, value)

    from src.functions import ingest_contract as ingest
    from src.functions import sof_consumer as router
    from src.functions import sof_analysis as analysis
    from src.functions import sof_consumer_result as result
    from src.functions import bridge_sof as bridge

    bus = []
    sql_log = []
    blob_writes = []

    def fake_send(_conn_str, hub_name, payload):
        bus.append((hub_name, payload))

    for module in (ingest, router, result):
        monkeypatch.setattr(module, "send_event_with_tags", fake_send)

    # sof_analysis writes to blob; intercept and simulate pdf-json trigger
    mock_blob_client = MagicMock()

    def capture_upload(content, **kwargs):
        payload = json.loads(content)
        blob_writes.append(payload)
        # Simulate the pdf-json blob trigger publishing to Event Hub
        bus.append((PIPELINE_ENV["SOF_ANALYSIS_EH_NAME"], payload))

    mock_blob_client.upload_blob.side_effect = capture_upload
    mock_blob_svc = MagicMock()
    mock_blob_svc.get_container_client.return_value.get_blob_client.return_value = mock_blob_client
    monkeypatch.setattr(analysis, "get_blob_service_client", lambda name: mock_blob_svc)

    def fake_connection():
        cursor = MagicMock()
        cursor.fetchone.return_value = ("loc-id-stub",)

        def execute(sql, params=None):
            sql_log.append((" ".join(sql.split()[:4]), params))

        cursor.execute.side_effect = execute
        connection = MagicMock()
        connection.cursor.return_value = cursor
        return connection

    monkeypatch.setattr(bridge, "get_snowflake_connection", fake_connection)
    monkeypatch.setattr(bridge, "move_blob", lambda url, dest: None)
    monkeypatch.setattr(bridge, "download_blob_bytes", lambda url: b"{}")
    monkeypatch.setattr(analysis, "download_blob_bytes", lambda url: b"%PDF-1.4 fake")
    monkeypatch.setattr(analysis, "_extract_sof", lambda pdf_bytes: dict(extracted))

    subscribers = {
        PIPELINE_ENV["SOF_EVENT_HUB_NAME"]: [router.main, bridge.main],
        PIPELINE_ENV["SOF_ANALYSIS_EH_NAME"]: [analysis.main, result.main],
    }

    blob = MagicMock()
    blob.name = blob_name
    blob.uri = blob_uri
    blob.read.return_value = b"%PDF-1.4 fake sof bytes"

    ingest.main(blob)

    while bus:
        hub, payload = bus.pop(0)
        for consumer in subscribers.get(hub, []):
            consumer([_make_event(payload)])

    return _Pipeline(sql_log)


def test_pdf_single_service_reaches_bridge(monkeypatch):
    pipeline = _run_pipeline(
        monkeypatch,
        "sa-orderforms/incoming/pdf/apex-fiber/so-2025-10001.pdf",
        "https://salocal.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-2025-10001.pdf",
        _extracted([_service()]),
    )

    assert pipeline.has("SA_SERVICE_ORDER")
    assert pipeline.count_insert("SA_ORDER_SERVICE") == 1
    assert pipeline.merge_params("SA_SERVICE_ORDER")[VALIDATION_PASSED_INDEX] is True


def test_pdf_multi_service_writes_one_row_per_service(monkeypatch):
    pipeline = _run_pipeline(
        monkeypatch,
        "sa-orderforms/incoming/pdf/apex-fiber/so-multi.pdf",
        "https://salocal.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-multi.pdf",
        _extracted([_service(), _service()]),
    )

    assert pipeline.count_insert("SA_ORDER_SERVICE") == 2


def test_pdf_totals_mismatch_marks_validation_false(monkeypatch):
    pipeline = _run_pipeline(
        monkeypatch,
        "sa-orderforms/incoming/pdf/apex-fiber/so-bad-totals.pdf",
        "https://salocal.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-bad-totals.pdf",
        _extracted([_service()], total_mrc=999.99, total_nrc=1.00),
    )

    params = pipeline.merge_params("SA_SERVICE_ORDER")
    assert params[VALIDATION_PASSED_INDEX] is False


def test_pdf_service_missing_location_a_is_skipped(monkeypatch):
    pipeline = _run_pipeline(
        monkeypatch,
        "sa-orderforms/incoming/pdf/apex-fiber/so-no-loc.pdf",
        "https://salocal.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-no-loc.pdf",
        _extracted([_service(with_locations=False)]),
    )

    assert pipeline.has("SA_SERVICE_ORDER")
    assert pipeline.count_insert("SA_ORDER_SERVICE") == 0
    assert not pipeline.has("MERGE INTO SA_LOCATION")


def test_non_pdf_without_so_id_records_document_only(monkeypatch):
    pipeline = _run_pipeline(
        monkeypatch,
        "sa-orderforms/incoming/pdf/apex-fiber/so-2025-10001.json",
        "https://salocal.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/so-2025-10001.json",
        _extracted([_service()]),
    )

    assert not pipeline.has("SA_DOCUMENT")
    assert not pipeline.has("SA_SERVICE_ORDER")
    assert pipeline.count_insert("SA_ORDER_SERVICE") == 0
