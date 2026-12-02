from typing import Optional

import jsonschema


def validate_payload(payload: dict, schema: dict) -> tuple[bool, Optional[str]]:
    try:
        jsonschema.validate(instance=payload, schema=schema)
        return True, None
    except jsonschema.ValidationError as exc:
        return False, exc.message
    except jsonschema.SchemaError as exc:
        return False, f"invalid schema: {exc.message}"
