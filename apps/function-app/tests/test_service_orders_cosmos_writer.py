from unittest.mock import patch

import pytest


VALID_PAYLOAD = {
    "tags": ["SOFExtracted"],
    "document_id": "doc-1",
    "vendor_name": "apex-fiber",
    "blob_path": "https://acct.blob.core.windows.net/sa-orderforms/incoming/pdf/apex-fiber/doc-1.pdf",
    "source_file_name": "SITE123_Contract_1_2024-01-0100-00-00_ApexFiber.pdf",
    "source_system": "contract_store",
    "source_blob_path": (
        "https://contractstore.blob.core.windows.net/net/contracts/site-files/x.pdf"
    ),
    "source_blob_etag": '"0xABC"',
    "prompt_version": "sof-v1.0",
    "extraction_method": "llm",
    "canonical_service_orders": [
        {
            "circuit_id": "900030-INET-AFN",
            "negotiated_price": 1100.0,
            "service_type": "Dedicated Internet Access",
            "address": "123 Main St, Portland, OR 97201",
            "vendor_name": "Apex Fiber Networks LLC",
            "effective_date": "2024-01-01",
        }
    ],
    "warnings": ["field inferred"],
}


def test_build_service_order_documents_uses_circuit_id_as_id():
    from src.shared.service_orders_cosmos_writer import build_service_order_documents

    docs = build_service_order_documents(VALID_PAYLOAD)

    assert len(docs) == 1
    doc = docs[0]
    assert doc["id"] == "900030-INET-AFN"
    assert doc["circuit_id"] == "900030-INET-AFN"
    assert doc["vendor_name"] == "Apex Fiber Networks LLC"
    assert doc["negotiated_price"] == 1100.0
    assert doc["service_type"] == "Dedicated Internet Access"
    assert doc["address"] == "123 Main St, Portland, OR 97201"
    assert doc["effective_date"] == "2024-01-01"


def test_build_service_order_documents_preserves_lineage_and_urls():
    from src.shared.service_orders_cosmos_writer import build_service_order_documents

    doc = build_service_order_documents(VALID_PAYLOAD)[0]

    assert doc["document_id"] == "doc-1"
    assert doc["source_system"] == "contract_store"
    assert doc["source_blob_path"].startswith("https://contractstore.blob.core.windows.net/net/")
    assert doc["source_blob_etag"] == '"0xABC"'
    assert "processed/pdf/apex-fiber/doc-1.pdf" in doc["url_attachments"]["pdf"]
    assert "processed/pdf-json/apex-fiber/doc-1.json" in doc["url_attachments"]["json"]
    assert doc["warnings"] == ["field inferred"]
    assert doc["status"] == "active"
    assert "ingested_at" in doc


def test_build_service_order_documents_validates_required_fields():
    from src.shared.service_orders_cosmos_writer import build_service_order_documents

    payload = {
        **VALID_PAYLOAD,
        "canonical_service_orders": [
            {**VALID_PAYLOAD["canonical_service_orders"][0], "circuit_id": ""}
        ],
    }

    with pytest.raises(ValueError, match="missing_required_field: circuit_id"):
        build_service_order_documents(payload)


def test_build_service_order_documents_treats_null_required_fields_as_missing():
    from src.shared.service_orders_cosmos_writer import build_service_order_documents

    payload = {
        **VALID_PAYLOAD,
        "canonical_service_orders": [
            {**VALID_PAYLOAD["canonical_service_orders"][0], "negotiated_price": None}
        ],
    }

    with pytest.raises(ValueError, match="missing_required_field: negotiated_price"):
        build_service_order_documents(payload)


def test_build_service_order_documents_requires_canonical_records():
    from src.shared.service_orders_cosmos_writer import build_service_order_documents

    payload = {**VALID_PAYLOAD, "canonical_service_orders": []}

    with pytest.raises(ValueError, match="missing_canonical_service_orders"):
        build_service_order_documents(payload)


@patch("src.shared.service_orders_cosmos_writer.upsert_cosmos_document")
def test_write_service_orders_to_cosmos_upserts_each_circuit(mock_upsert):
    from src.shared.service_orders_cosmos_writer import write_service_orders_to_cosmos

    payload = {
        **VALID_PAYLOAD,
        "canonical_service_orders": [
            VALID_PAYLOAD["canonical_service_orders"][0],
            {
                **VALID_PAYLOAD["canonical_service_orders"][0],
                "circuit_id": "900031-INET-AFN",
            },
        ],
    }

    count = write_service_orders_to_cosmos(payload)

    assert count == 2
    assert mock_upsert.call_count == 2
    assert mock_upsert.call_args_list[0].args[0] == "service-orders"
    assert mock_upsert.call_args_list[0].args[1]["id"] == "900030-INET-AFN"
    assert mock_upsert.call_args_list[1].args[1]["id"] == "900031-INET-AFN"
