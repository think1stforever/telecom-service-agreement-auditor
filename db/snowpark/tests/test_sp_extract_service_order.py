from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_PROCEDURES_PATH = Path(__file__).resolve().parent.parent / "procedures"
if str(_PROCEDURES_PATH) not in sys.path:
    sys.path.insert(0, str(_PROCEDURES_PATH))

import pytest

import sp_extract_service_order as sut


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def collect(self) -> list[dict[str, Any]]:
        return list(self._rows)


class FakeSession:
    def __init__(self) -> None:
        self._handlers: list[tuple[str, Any]] = []
        self.calls: list[dict[str, Any]] = []

    def on(self, pattern: str, response: Any) -> "FakeSession":
        self._handlers.insert(0, (pattern, response))
        return self

    def sql(self, query: str, params: list[Any] | None = None) -> _FakeResult:
        captured = list(params or [])
        self.calls.append({"sql": query, "params": captured})
        for pattern, response in self._handlers:
            if pattern in query:
                rows = response(query, captured) if callable(response) else response
                return _FakeResult(rows)
        return _FakeResult([])


def _apex_fiber_extraction(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "so_number": "2025-10001",
        "provider": "Apex Fiber Networks LLC",
        "customer": "Meridian Health System",
        "order_type": "New",
        "effective_date": "2022-10-04",
        "term_months": 60,
        "ethernet_mrc": 1325.00,
        "ethernet_nrc": 85000.00,
        "internet_mrc": 0,
        "internet_nrc": 0,
        "total_mrc": 1325.00,
        "total_nrc": 85000.00,
        "services": [
            {
                "service_sequence": 1,
                "service_family": "Ethernet",
                "product_type": "Ethernet Virtual Private Line (EVPL) - Node",
                "bandwidth_mbps": 5000,
                "mrc": 1325.00,
                "nrc": 85000.00,
                "service_level": "99.999%",
                "install_lead_time_days": 180,
                "location_a": {
                    "raw_address": "101 E Medical Plaza Dr, 1st Floor, Riverdale, CA 90210"
                },
                "location_z": {
                    "raw_address": "300 W Carrier Exchange St, 6th Floor, Bayview, CA 90217"
                },
                "handoff_a": "10 GigE",
                "handoff_z": "1000LX SM",
                "ip_block": None,
                "source_page": 1,
                "confidence": {
                    "so_number": 0.98,
                    "mrc": 0.99,
                    "nrc": 0.99,
                    "bandwidth_mbps": 0.99,
                    "service_level": 0.95,
                    "location_a": 0.97,
                    "location_z": 0.97,
                },
            }
        ],
    }
    payload.update(overrides)
    return payload


def _build_session(cortex_payload: dict[str, Any]) -> FakeSession:
    session = FakeSession()
    session.on(
        "FROM SA_DOCUMENT WHERE document_id",
        [
            {
                "DOCUMENT_ID": "doc-123",
                "PROVIDER": "Apex Fiber Networks LLC",
                "CUSTOMER": "Meridian Health System",
                "RAW_TEXT": "service order raw text...",
            }
        ],
    )
    session.on(
        "SNOWFLAKE.CORTEX.COMPLETE",
        [{"RESPONSE": json.dumps(cortex_payload)}],
    )
    session.on("FROM SA_LOCATION WHERE raw_address", [])
    return session


def _params_for(session: FakeSession, fragment: str) -> list[list[Any]]:
    return [c["params"] for c in session.calls if fragment in c["sql"]]


def test_happy_path_inserts_service_order_with_validation_passed() -> None:
    payload = _apex_fiber_extraction()
    session = _build_session(payload)

    result = json.loads(sut.handler(session, "doc-123"))

    assert result["so_id"] == "2025-10001"
    assert result["services_extracted"] == 1
    assert result["validation_passed"] is True
    assert result["validation_errors"] == []

    so_inserts = _params_for(session, "MERGE INTO SA_SERVICE_ORDER")
    assert len(so_inserts) == 1
    assert True in so_inserts[0]

    service_inserts = _params_for(session, "INSERT INTO SA_ORDER_SERVICE")
    assert len(service_inserts) == 1

    location_inserts = _params_for(session, "INSERT INTO SA_LOCATION")
    assert len(location_inserts) == 2

    doc_updates = _params_for(session, "UPDATE SA_DOCUMENT")
    assert len(doc_updates) == 1
    assert "validated" in doc_updates[0]


def test_mrc_reconciliation_failure_blocks_validation() -> None:
    payload = _apex_fiber_extraction()
    payload["services"][0]["mrc"] = 1300.00
    payload["ethernet_mrc"] = 1300.00

    session = _build_session(payload)
    result = json.loads(sut.handler(session, "doc-123"))

    assert result["validation_passed"] is False
    assert any("total_mrc mismatch" in err for err in result["validation_errors"])

    service_inserts = _params_for(session, "INSERT INTO SA_ORDER_SERVICE")
    assert service_inserts == []

    so_inserts = _params_for(session, "MERGE INTO SA_SERVICE_ORDER")
    assert len(so_inserts) == 1
    assert False in so_inserts[0]

    doc_updates = _params_for(session, "UPDATE SA_DOCUMENT")
    assert len(doc_updates) == 1
    assert "failed" in doc_updates[0]


def test_missing_product_type_is_validation_error() -> None:
    payload = _apex_fiber_extraction()
    payload["services"][0]["product_type"] = None

    session = _build_session(payload)
    result = json.loads(sut.handler(session, "doc-123"))

    assert result["validation_passed"] is False
    assert any("missing product_type" in err for err in result["validation_errors"])

    so_inserts = _params_for(session, "MERGE INTO SA_SERVICE_ORDER")
    assert len(so_inserts) == 1
    assert False in so_inserts[0]


def test_ethernet_missing_location_z_is_validation_error() -> None:
    payload = _apex_fiber_extraction()
    payload["services"][0]["location_z"] = {"raw_address": None}

    session = _build_session(payload)
    result = json.loads(sut.handler(session, "doc-123"))

    assert result["validation_passed"] is False
    assert any("location_z" in err for err in result["validation_errors"])


def test_missing_mrc_is_validation_error() -> None:
    payload = _apex_fiber_extraction()
    del payload["services"][0]["mrc"]

    session = _build_session(payload)
    result = json.loads(sut.handler(session, "doc-123"))

    assert result["validation_passed"] is False
    assert any("missing mrc" in err for err in result["validation_errors"])


def test_re_extract_purges_sa_order_service_for_so() -> None:
    payload = _apex_fiber_extraction()
    session = _build_session(payload)

    sut.handler(session, "doc-123")

    delete_calls = [c for c in session.calls if "DELETE FROM SA_ORDER_SERVICE WHERE so_id" in c["sql"]]
    assert len(delete_calls) == 1
    assert delete_calls[0]["params"] == ["2025-10001"]

    insert_idx = next(i for i, c in enumerate(session.calls) if "INSERT INTO SA_ORDER_SERVICE" in c["sql"])
    delete_idx = next(i for i, c in enumerate(session.calls) if "DELETE FROM SA_ORDER_SERVICE WHERE so_id" in c["sql"])
    assert delete_idx < insert_idx


def test_document_id_not_found_raises_value_error() -> None:
    session = FakeSession()
    session.on("FROM SA_DOCUMENT WHERE document_id", [])

    with pytest.raises(ValueError, match="missing-doc"):
        sut.handler(session, "missing-doc")
