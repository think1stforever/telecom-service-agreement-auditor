from types import SimpleNamespace
from unittest.mock import MagicMock, patch


class _Download:
    def __init__(self, data):
        self._data = data

    def readall(self):
        return self._data


class _BlobClient:
    def __init__(self, url, data=b"%PDF-1.4"):
        self.url = url
        self._data = data
        self.exists_result = False
        self.upload_blob = MagicMock()

    def exists(self):
        return self.exists_result

    def download_blob(self):
        return _Download(self._data)


class _ContainerClient:
    def __init__(self, blobs=None, clients=None):
        self._blobs = blobs or []
        self._clients = clients or {}

    def list_blobs(self, name_starts_with=None):
        return self._blobs

    def get_blob_client(self, name):
        return self._clients[name]


class _BlobService:
    def __init__(self, containers):
        self._containers = containers

    def get_container_client(self, name):
        return self._containers[name]


def _blob(name, etag='"0xABC"'):
    return SimpleNamespace(name=name, etag=etag)


def _env():
    return {
        "CONTRACT_STORE_BLOB_ACCOUNT_NAME": "contractstore",
        "CONTRACT_STORE_BLOB_CONTAINER_NAME": "net",
        "CONTRACT_STORE_PREFIX": "contracts/site-files/",
        "CONTRACT_STORE_SCAN_BATCH_SIZE": "25",
        "BLOB_ACCOUNT_NAME": "targetacct",
        "SA_ORDERFORMS_CONTAINER": "sa-orderforms",
        "SOF_EVENT_HUB_SEND_CONNECTION": "Endpoint=sb://example/;SharedAccessKeyName=x;SharedAccessKey=y",
        "SOF_EVENT_HUB_NAME": "eh-sa-service-order-form",
    }


@patch.dict("os.environ", _env(), clear=False)
def test_filename_apex_contract_pdf_is_staged_and_published():
    from src.functions.contract_store_scan import build_document_id, main

    source_name = (
        "contracts/site-files/SITE123_Contract_1_"
        "2024-01-0100-00-00_ApexFiberOrder.pdf"
    )
    document_id = build_document_id("contractstore", "net", source_name, '"0xABC"')
    staged_path = f"incoming/pdf/apex-fiber/{document_id}.pdf"
    result_path = f"processed/pdf-json/apex-fiber/{document_id}.json"

    source_client = _BlobClient(
        f"https://contractstore.blob.core.windows.net/net/{source_name}",
        data=b"%PDF Apex Fiber",
    )
    result_client = _BlobClient(
        f"https://targetacct.blob.core.windows.net/sa-orderforms/{result_path}"
    )
    stage_client = _BlobClient(
        f"https://targetacct.blob.core.windows.net/sa-orderforms/{staged_path}"
    )
    source_service = _BlobService({
        "net": _ContainerClient([_blob(source_name)], {source_name: source_client})
    })
    target_service = _BlobService({
        "sa-orderforms": _ContainerClient(
            clients={result_path: result_client, staged_path: stage_client}
        )
    })

    with patch("src.functions.contract_store_scan.get_blob_service_client") as get_blob, \
            patch("src.functions.contract_store_scan.send_event_with_tags") as send_event, \
            patch("src.functions.contract_store_scan.inject_trace_context") as inject_trace, \
            patch("src.functions.contract_store_scan.prepare_pdf") as prepare_pdf:
        get_blob.side_effect = lambda account: {
            "contractstore": source_service,
            "targetacct": target_service,
        }[account]
        inject_trace.side_effect = lambda payload: {
            **payload,
            "_trace": {"traceparent": "00-abc-def-01"},
        }

        main(MagicMock())

    prepare_pdf.assert_not_called()
    stage_client.upload_blob.assert_called_once()
    send_event.assert_called_once()
    payload = send_event.call_args.args[2]
    assert payload["tags"] == ["IngestSOF"]
    assert payload["document_id"] == document_id
    assert payload["vendor_name"] == "apex-fiber"
    assert payload["source_system"] == "contract_store"
    assert payload["source_blob_name"] == source_name
    assert payload["source_blob_etag"] == '"0xABC"'
    assert payload["facility_site_code"] == "SITE123"
    assert payload["blob_path"] == stage_client.url
    assert payload["_trace"] == {"traceparent": "00-abc-def-01"}
    inject_trace.assert_called_once()


@patch.dict("os.environ", _env(), clear=False)
def test_non_pdf_contract_attachment_routes_to_dlq():
    from src.functions.contract_store_scan import main

    source_name = (
        "contracts/site-files/SITE123_Contract_1_"
        "2024-01-0100-00-00_notes.txt"
    )
    source_service = _BlobService({"net": _ContainerClient([_blob(source_name)])})
    target_service = _BlobService({"sa-orderforms": _ContainerClient()})

    with patch("src.functions.contract_store_scan.get_blob_service_client") as get_blob, \
            patch("src.functions.contract_store_scan.send_event_with_tags") as send_event, \
            patch("src.functions.contract_store_scan.send_to_dlq") as send_dlq:
        get_blob.side_effect = lambda account: {
            "contractstore": source_service,
            "targetacct": target_service,
        }[account]

        main(MagicMock())

    send_event.assert_not_called()
    send_dlq.assert_called_once()
    assert send_dlq.call_args.kwargs["failure_reason"] == "non_pdf_contract_attachment"
    assert send_dlq.call_args.kwargs["source_pipeline"] == "contract_store_scan"


@patch.dict("os.environ", _env(), clear=False)
def test_contract_pdf_without_vendor_filename_uses_content_classification():
    from src.functions.contract_store_scan import build_document_id, main

    source_name = (
        "contracts/site-files/SITE999_Contract_2_"
        "2024-01-0100-00-00_ServiceOrder.pdf"
    )
    document_id = build_document_id("contractstore", "net", source_name, '"0xABC"')
    staged_path = f"incoming/pdf/apex-fiber/{document_id}.pdf"
    result_path = f"processed/pdf-json/apex-fiber/{document_id}.json"
    source_client = _BlobClient(
        f"https://contractstore.blob.core.windows.net/net/{source_name}"
    )
    result_client = _BlobClient(
        f"https://targetacct.blob.core.windows.net/sa-orderforms/{result_path}"
    )
    stage_client = _BlobClient(
        f"https://targetacct.blob.core.windows.net/sa-orderforms/{staged_path}"
    )
    source_service = _BlobService({
        "net": _ContainerClient([_blob(source_name)], {source_name: source_client})
    })
    target_service = _BlobService({
        "sa-orderforms": _ContainerClient(
            clients={result_path: result_client, staged_path: stage_client}
        )
    })

    with patch("src.functions.contract_store_scan.get_blob_service_client") as get_blob, \
            patch("src.functions.contract_store_scan.send_event_with_tags") as send_event, \
            patch("src.functions.contract_store_scan.prepare_pdf") as prepare_pdf:
        get_blob.side_effect = lambda account: {
            "contractstore": source_service,
            "targetacct": target_service,
        }[account]
        prepare_pdf.return_value = ("text", "Provider: Apex Fiber Networks LLC", [])

        main(MagicMock())

    prepare_pdf.assert_called_once()
    stage_client.upload_blob.assert_called_once()
    assert send_event.call_args.args[2]["document_id"] == document_id


@patch.dict("os.environ", _env(), clear=False)
def test_existing_result_json_skips_republish():
    from src.functions.contract_store_scan import build_document_id, main

    source_name = (
        "contracts/site-files/SITE123_Contract_1_"
        "2024-01-0100-00-00_ApexFiberOrder.pdf"
    )
    document_id = build_document_id("contractstore", "net", source_name, '"0xABC"')
    result_path = f"processed/pdf-json/apex-fiber/{document_id}.json"
    source_service = _BlobService({"net": _ContainerClient([_blob(source_name)])})
    result_client = _BlobClient(
        f"https://targetacct.blob.core.windows.net/sa-orderforms/{result_path}"
    )
    result_client.exists_result = True
    target_service = _BlobService({
        "sa-orderforms": _ContainerClient(clients={result_path: result_client})
    })

    with patch("src.functions.contract_store_scan.get_blob_service_client") as get_blob, \
            patch("src.functions.contract_store_scan.send_event_with_tags") as send_event:
        get_blob.side_effect = lambda account: {
            "contractstore": source_service,
            "targetacct": target_service,
        }[account]

        main(MagicMock())

    send_event.assert_not_called()


@patch.dict(
    "os.environ",
    {**_env(), "CONTRACT_STORE_SCAN_BATCH_SIZE": "1"},
    clear=False,
)
def test_scan_batch_size_limits_source_blobs_evaluated():
    from src.functions.contract_store_scan import main

    non_contract_name = "contracts/site-files/SITE123_Email_1_notes.pdf"
    contract_name = (
        "contracts/site-files/SITE123_Contract_1_"
        "2024-01-0100-00-00_ApexFiberOrder.pdf"
    )
    source_service = _BlobService({
        "net": _ContainerClient([_blob(non_contract_name), _blob(contract_name)])
    })
    target_service = _BlobService({"sa-orderforms": _ContainerClient()})

    with patch("src.functions.contract_store_scan.get_blob_service_client") as get_blob, \
            patch("src.functions.contract_store_scan.send_event_with_tags") as send_event, \
            patch("src.functions.contract_store_scan.prepare_pdf") as prepare_pdf:
        get_blob.side_effect = lambda account: {
            "contractstore": source_service,
            "targetacct": target_service,
        }[account]

        main(MagicMock())

    send_event.assert_not_called()
    prepare_pdf.assert_not_called()
