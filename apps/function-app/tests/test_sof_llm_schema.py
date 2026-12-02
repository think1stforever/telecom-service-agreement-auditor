import json
from pathlib import Path


def test_sof_llm_schema_requires_canonical_service_order_records():
    schema_path = Path("src/functions/sof_llm_schema.json")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert "canonical_service_orders" in schema["required"]
    canonical = schema["properties"]["canonical_service_orders"]
    assert canonical["type"] == "array"
    item = canonical["items"]
    assert item["additionalProperties"] is False
    assert item["required"] == [
        "circuit_id",
        "negotiated_price",
        "service_type",
        "address",
        "vendor_name",
        "effective_date",
    ]
    assert item["properties"]["circuit_id"]["type"] == "string"
    assert item["properties"]["negotiated_price"]["type"] == "number"
    assert item["properties"]["service_type"]["type"] == "string"
    assert item["properties"]["address"]["type"] == "string"
    assert item["properties"]["vendor_name"]["type"] == "string"
    assert item["properties"]["effective_date"]["type"] == "string"
