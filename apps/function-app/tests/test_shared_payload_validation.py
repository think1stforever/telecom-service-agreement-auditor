from src.shared.payload_validation import validate_payload

_SCHEMA = {
    "type": "object",
    "required": ["tags", "document_id"],
    "properties": {
        "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "document_id": {"type": "string", "minLength": 1},
        "count": {"type": "integer"},
    },
    "additionalProperties": True,
}


def test_valid_payload_returns_true():
    valid, error = validate_payload({"tags": ["foo"], "document_id": "abc"}, _SCHEMA)
    assert valid is True
    assert error is None


def test_missing_required_field_returns_false():
    valid, error = validate_payload({"tags": ["foo"]}, _SCHEMA)
    assert valid is False
    assert "document_id" in error


def test_wrong_type_returns_false():
    valid, error = validate_payload({"tags": ["foo"], "document_id": "x", "count": "not-an-int"}, _SCHEMA)
    assert valid is False
    assert error is not None


def test_empty_tags_array_returns_false():
    valid, error = validate_payload({"tags": [], "document_id": "x"}, _SCHEMA)
    assert valid is False


def test_extra_properties_allowed():
    valid, error = validate_payload({"tags": ["foo"], "document_id": "x", "extra": True}, _SCHEMA)
    assert valid is True
    assert error is None


def test_invalid_schema_returns_false_not_raises():
    # "type": "bogus" is not a valid jsonschema type -> SchemaError
    bad_schema = {"type": "bogus", "required": ["x"]}
    valid, error = validate_payload({"x": 1}, bad_schema)
    assert valid is False
    assert "invalid schema" in error.lower()
