from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any

_PROCEDURES_PATH = Path(__file__).resolve().parent.parent / "procedures"
if str(_PROCEDURES_PATH) not in sys.path:
    sys.path.insert(0, str(_PROCEDURES_PATH))

import pytest

import sp_compare_invoice_to_contract as sut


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


def _invoice_extract_rows() -> list[dict[str, Any]]:
    return [
        {
            "INVOICE_EXTRACT_ID": "ext-001",
            "INVOICE_ID": "INV-001",
            "VENDOR_NAME": "Apex Fiber",
            "BILLING_PERIOD_START": "2024-01-01",
            "BILLING_PERIOD_END": "2024-01-31",
            "TOTAL_AMOUNT": "45000.00",
            "INVOICE_DATE": "2024-01-01",
        }
    ]


def _inventory_match_row(
    circuit_id: str = "900212-INET-AFN",
    mrc: str = "1325.00",
    speed: float = 1000.0,
    service_type: str = "Dedicated Internet Access",
    category: str = "Internet",
    status: str = "Active",
) -> list[dict[str, Any]]:
    return [
        {
            "CIRCUIT_ID": circuit_id,
            "MRC": mrc,
            "SERVICE_SPEED_MBPS": speed,
            "SERVICE_TYPE": service_type,
            "SERVICE_CATEGORY": category,
            "STATUS": status,
            "AB_NUMBER": "A1000-B2000",
            "SERVICE_NUMBER": "SVC-1006",
        }
    ]


def _line_row(
    seq: int = 1,
    service_id: str | None = "900212-INET-AFN",
    desc: str = "1Gbps DIA",
    amount: str = "1325.00",
    category: str | None = "Internet",
    billing_period_start: str | None = None,
    billing_period_end: str | None = None,
) -> dict[str, Any]:
    return {
        "LINE_SEQ": seq, "SERVICE_ID": service_id,
        "DESCRIPTION": desc, "AMOUNT": amount, "SERVICE_CATEGORY": category,
        "BILLING_PERIOD_START": billing_period_start,
        "BILLING_PERIOD_END": billing_period_end,
    }


def _params_for(session: FakeSession, fragment: str) -> list[list[Any]]:
    return [c["params"] for c in session.calls if fragment in c["sql"]]


# ---------------------------------------------------------------------------
# Tests for _fetch_invoice (reads from LLM_INVOICE_EXTRACT)
# ---------------------------------------------------------------------------


def test_invoice_id_not_found_raises_value_error() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", [])

    with pytest.raises(ValueError, match="not found in LLM_INVOICE_EXTRACT"):
        sut.handler(session, "missing-invoice")


def test_fetches_invoice_from_llm_invoice_extract() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row()])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["invoice_id"] == "INV-001"
    assert result["charges_processed"] == 1


def test_fetches_latest_invoice_extraction_deterministically() -> None:
    session = FakeSession()
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT",
        [
            {
                **_invoice_extract_rows()[0],
                "INVOICE_EXTRACT_ID": "ext-current",
            },
            {
                **_invoice_extract_rows()[0],
                "INVOICE_EXTRACT_ID": "ext-old",
            },
        ],
    )
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row()])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    invoice_query = next(
        call for call in session.calls
        if "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT" in call["sql"]
    )
    line_query = next(
        call for call in session.calls
        if "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE" in call["sql"]
    )
    assert "ORDER BY COALESCE(updated_at, ingested_at) DESC" in invoice_query["sql"]
    assert "LIMIT 1" in invoice_query["sql"]
    assert line_query["params"] == ["ext-current"]


def test_invoice_without_joined_line_items_raises_value_error() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [])

    with pytest.raises(ValueError, match="has no LLM_INVOICE_LINE rows"):
        sut.handler(session, "INV-001")


# ---------------------------------------------------------------------------
# Tests for _fetch_line_items (reads from LLM_INVOICE_LINE)
# ---------------------------------------------------------------------------


def test_fetches_line_items_from_llm_invoice_line() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(seq=1, service_id="900212-INET-AFN", desc="1Gbps DIA",
                      amount="1325.00"),
            _line_row(seq=2, service_id="900352-INET-AFN", desc="100Mbps DIA",
                      amount="650.00"),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["charges_processed"] == 2


def test_fetch_line_items_uses_stable_order_for_position_fallback() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(), _line_row()],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    line_queries = [
        call["sql"].upper()
        for call in session.calls
        if "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE" in call["sql"].upper()
    ]
    assert line_queries
    assert "ORDER BY LINE_SEQ NULLS LAST" in line_queries[0]
    assert "SOURCE_TABLE_INDEX NULLS LAST" in line_queries[0]
    assert "SOURCE_ROW_INDEX NULLS LAST" in line_queries[0]
    assert "LINE_ID" in line_queries[0]


# ---------------------------------------------------------------------------
# Tests for _match_by_circuit (reads from SERVICE_INVENTORY)
# ---------------------------------------------------------------------------


def test_matched_charge_from_service_inventory() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row()],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["matched"] == 1
    assert result["unmatched"] == 0
    # delta should be 0% since invoiced == vendor MRC
    assert result["total_delta_pct"] == 0.0


def test_unmatched_charge_when_circuit_not_in_inventory() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(service_id="UNKNOWN-CIRCUIT", desc="Mystery service",
                   amount="500.00", category=None)],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["unmatched"] == 1
    assert result["matched"] == 0


def test_price_variance_computed_correctly() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(amount="1500.00")],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row(mrc="1325.00"))

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["matched"] == 1
    # (1500 - 1325) / 1325 * 100 = 13.2%
    assert result["total_delta_pct"] > 13.0
    assert result["total_delta_pct"] < 14.0


# ---------------------------------------------------------------------------
# Tests for bandwidth parsing from description
# ---------------------------------------------------------------------------


def test_parse_bandwidth_from_description() -> None:
    assert sut._parse_bandwidth_from_description("1Gbps DIA Service") == 1000.0
    assert sut._parse_bandwidth_from_description("100Mbps Ethernet") == 100.0
    assert sut._parse_bandwidth_from_description("10G Link") == 10000.0
    assert sut._parse_bandwidth_from_description("No bandwidth here") is None
    assert sut._parse_bandwidth_from_description(None) is None


def test_snapshot_month_key_truncates_to_first_of_month() -> None:
    assert sut._snapshot_month_key("2024-03-15") == "2024-03-01"
    assert sut._snapshot_month_key("2024-01-01") == "2024-01-01"
    assert sut._snapshot_month_key(None) is None
    assert sut._snapshot_month_key("") is None
    assert sut._snapshot_month_key("not-a-date") is None


def test_partial_match_on_bandwidth_mismatch() -> None:
    """When invoiced bandwidth (from description) != inventory bandwidth, status is partial."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        # Description says 100Mbps but inventory has 1000Mbps
        [_line_row(desc="100Mbps DIA")],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row(speed=1000.0))

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["partial"] == 1
    assert result["matched"] == 0


# ---------------------------------------------------------------------------
# Tests for _match_by_description (fallback fuzzy match)
# ---------------------------------------------------------------------------


def test_description_fallback_when_circuit_id_not_found() -> None:
    """When circuit_id doesn't match, falls back to description matching."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(
            service_id=None,
            desc="Dedicated Internet Access",
            billing_period_start="2024-02-01",
            billing_period_end="2024-02-29",
        )],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])

    # First handler: circuit match returns nothing (SERVICE_ID is None so not called)
    # Second handler: description fuzzy match returns a result
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["matched"] == 1


def test_description_fallback_uses_latest_snapshot_before_active_filter() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(
            service_id=None,
            desc="Dedicated Internet Access",
            billing_period_start="2024-02-01",
            billing_period_end="2024-02-29",
        )],
    )
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si",
        [
            {
                **_inventory_match_row()[0],
                "CIRCUIT_ID": "MATCH-CIRCUIT",
                "SNAPSHOT_DATE": "2024-01-01",
                "STATUS": "Active",
            },
            {
                **_inventory_match_row()[0],
                "CIRCUIT_ID": "MATCH-CIRCUIT",
                "SNAPSHOT_DATE": "2024-02-01",
                "STATUS": "Disconnected",
            },
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["unmatched"] == 1
    assert result["matched"] == 0


def test_line_with_circuit_id_absent_from_inventory_stays_unmatched() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(
            service_id="900245-INET-AFN",
            desc="500Mbps Dedicated Internet Access",
            amount="1200.00",
            billing_period_start="2024-01-01",
            billing_period_end="2024-01-31",
        )],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["unmatched"] == 1
    assert result["matched"] == 0

    inventory_lookups = [c for c in session.calls if "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si" in c["sql"]]
    assert len(inventory_lookups) == 1
    assert "REGEXP_REPLACE(UPPER(si.CIRCUIT_ID)" in inventory_lookups[0]["sql"]


def test_line_with_circuit_id_never_triggers_description_fallback() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(
            service_id="900245-INET-AFN",
            desc="Dedicated Internet Access",
            amount="1200.00",
            billing_period_start="2024-01-01",
            billing_period_end="2024-01-31",
        )],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", [])

    sut.handler(session, "INV-001")

    fallback_calls = [
        c for c in session.calls
        if "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si" in c["sql"]
        and "CONTAINS(LOWER(?)" in c["sql"]
    ]
    assert fallback_calls == []


# ---------------------------------------------------------------------------
# Regression: None bandwidth must not pass literal 'None' to numeric column
# ---------------------------------------------------------------------------


def test_merge_charge_uses_try_to_decimal_for_none_bandwidth() -> None:
    """When description has no bandwidth token, the MERGE must use TRY_TO_DECIMAL(?)
    with an empty string param -- never the literal string 'None'."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(desc="Access Service - No bandwidth info", amount="500.00")],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    merge_calls = [c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"]]
    assert len(merge_calls) == 1
    merge = merge_calls[0]

    # SQL must use TRY_TO_DECIMAL for the bandwidth parameter
    assert "TRY_TO_DECIMAL(?)" in merge["sql"]

    # The bandwidth param (index 10) must be "" not "None" or None
    bandwidth_param = merge["params"][10]
    assert bandwidth_param == "", (
        f"Expected empty string for None bandwidth, got {bandwidth_param!r}"
    )
    assert bandwidth_param != "None", "Must not pass literal 'None' to numeric column"


def test_merge_charge_uses_try_to_decimal_for_none_inventory_bandwidth() -> None:
    """When inventory has no bandwidth, the MERGE must use TRY_TO_DECIMAL(?)
    with an empty string param -- never the literal string 'None'."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(desc="Access Service", amount="500.00")],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si",
        _inventory_match_row(speed=None),
    )

    sut.handler(session, "INV-001")

    merge_calls = [c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"]]
    assert len(merge_calls) == 1
    merge = merge_calls[0]

    # SQL must use TRY_TO_DECIMAL for contracted_bandwidth_mbps
    assert "TRY_TO_DECIMAL(?)" in merge["sql"]

    # The contracted_bandwidth param (index 14) must be "" not "None" or None
    bandwidth_param = merge["params"][14]
    assert bandwidth_param == "", (
        f"Expected empty string for None bandwidth, got {bandwidth_param!r}"
    )


# ---------------------------------------------------------------------------
# Regression: unmatched path must bind contracted_amount/delta_pct as ""
# ---------------------------------------------------------------------------


def test_unmatched_merge_binds_contracted_amount_and_delta_as_empty_string() -> None:
    """When inventory is None (unmatched), contracted_amount and delta_pct
    must be bound as "" not Python None (Snowpark serializes None as literal
    'None' which Snowflake rejects for numeric columns)."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(service_id="UNKNOWN-CKT", desc="Unknown service", amount="999.00")],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    merge_calls = [c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"]]
    assert len(merge_calls) == 1
    merge = merge_calls[0]

    # contracted_amount (index 13) and delta_pct (index 16) must be ""
    assert merge["params"][13] == "", (
        f"contracted_amount should be '' for unmatched, got {merge['params'][13]!r}"
    )
    assert merge["params"][16] == "", (
        f"delta_pct should be '' for unmatched, got {merge['params'][16]!r}"
    )


def test_charge_persistence_uses_atomic_natural_key_merge() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(seq=7, service_id="UNKNOWN-CKT", desc="Unknown service", amount="999.00")],
    )
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")
    sut.handler(session, "INV-001")

    merges = [call for call in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in call["sql"]]
    assert len(merges) == 2
    assert all(
        "TARGET.INVOICE_ID = SOURCE.INVOICE_ID" in call["sql"].upper()
        and "TARGET.LINE_INDEX IS NOT DISTINCT FROM SOURCE.LINE_INDEX" in call["sql"].upper()
        for call in merges
    )
    expected_charge_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "sa-invoice-charge:INV-001:7"))
    assert [call["params"][0] for call in merges] == [expected_charge_id, expected_charge_id]
    assert not any(
        "SELECT CHARGE_ID FROM SA_INVOICE_CHARGE" in call["sql"].upper()
        for call in session.calls
    )


# ---------------------------------------------------------------------------
# Regression: multiple lines for same circuit must create separate charges
# ---------------------------------------------------------------------------


def test_multiple_lines_same_circuit_create_separate_charges() -> None:
    """When an invoice has multiple lines for the same circuit (e.g., back-billing),
    each line_seq must get its own SA_INVOICE_CHARGE row."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(seq=1, desc="Ethernet . 1Gbps", amount="1645.00"),
            _line_row(seq=2, desc="Ethernet . 1Gbps", amount="1645.00"),
            _line_row(seq=3, desc="Ethernet . 1Gbps", amount="159.19"),
        ],
    )
    # No existing charges
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row(mrc="1645.00"))

    result = json.loads(sut.handler(session, "INV-001"))

    # All 3 lines must be processed as separate charges
    assert result["charges_processed"] == 3
    assert result["matched"] == 3

    # 3 separate natural-key MERGEs (not collapsed into 1)
    merge_calls = [c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"]]
    assert len(merge_calls) == 3

    # Each MERGE must have a different line_index (param index 2)
    line_indices = [c["params"][2] for c in merge_calls]
    assert line_indices == [1, 2, 3]


def test_missing_source_line_sequence_uses_deterministic_ordinal_identity() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            {**_line_row(seq=None), "DESCRIPTION": "first"},
            {**_line_row(seq=None), "DESCRIPTION": "second"},
        ],
    )
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["charges_processed"] == 2
    merges = [call for call in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in call["sql"]]
    assert [call["params"][2] for call in merges] == [1, 2]


def test_charge_merge_key_uses_invoice_and_line_index() -> None:
    """The atomic charge MERGE must match on invoice_id + line_index."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(seq=5, desc="Some service", amount="500.00")],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    merge_call = next(c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"])
    merge_sql = merge_call["sql"].upper()
    assert "TARGET.INVOICE_ID = SOURCE.INVOICE_ID" in merge_sql
    assert "TARGET.LINE_INDEX IS NOT DISTINCT FROM SOURCE.LINE_INDEX" in merge_sql
    assert merge_call["params"][1:3] == ["INV-001", 5]


# ---------------------------------------------------------------------------
# Tests for per-line billing period fallback
# ---------------------------------------------------------------------------


def test_per_line_billing_period_overrides_header() -> None:
    """When a line item has its own billing_period_start/end, those values
    should be used instead of the header-level dates."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1, amount="1325.00",
                billing_period_start="2024-02-01",
                billing_period_end="2024-02-29",
            ),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    merge_calls = [c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"]]
    assert len(merge_calls) == 1
    merge = merge_calls[0]
    # billing_period_start (param index 6) and billing_period_end (param index 7)
    assert merge["params"][6] == "2024-02-01", (
        "Per-line billing_period_start should override header value"
    )
    assert merge["params"][7] == "2024-02-29", (
        "Per-line billing_period_end should override header value"
    )


def test_partial_month_charge_prorates_contract_amount_and_preserves_cents() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1,
                service_id="900808-ENET-AFN",
                desc="Ethernet . 1Gbps . Ethernet LAN (E-LAN)",
                amount="212.26",
                category="Ethernet",
                billing_period_start="2025-10-28",
                billing_period_end="2025-10-31",
            ),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row(
        circuit_id="900808-ENET-AFN",
        mrc="1645.00",
        category="Ethernet",
        service_type="Ethernet LAN (E-LAN)",
    ))

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["matched"] == 1
    merge = next(c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"])
    assert "TRY_TO_DECIMAL(?, 12, 4)" in merge["sql"]
    assert merge["params"][9] == "212.26"
    assert merge["params"][13] == "212.26"
    assert merge["params"][16] == "0"


def test_null_line_billing_period_falls_back_to_header() -> None:
    """When a line item has NULL billing period dates, the header dates
    should be used as fallback."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(seq=1, amount="1325.00")],  # no per-line dates
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    merge_calls = [c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"]]
    assert len(merge_calls) == 1
    merge = merge_calls[0]
    # Should fall back to header dates: 2024-01-01 / 2024-01-31
    assert merge["params"][6] == "2024-01-01", (
        "NULL per-line billing_period_start should fall back to header"
    )
    assert merge["params"][7] == "2024-01-31", (
        "NULL per-line billing_period_end should fall back to header"
    )


# ---------------------------------------------------------------------------
# Tests for non-service line exclusion (taxes, fees, surcharges)
# ---------------------------------------------------------------------------


def test_tax_line_marked_as_excluded_not_unmatched() -> None:
    """Lines with service_category=tax and no circuit_id should be 'excluded',
    not 'unmatched', because they are not circuits."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(seq=1, service_id=None, desc="Other Taxes", amount="6701.00", category="tax")],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["excluded"] == 1
    assert result["unmatched"] == 0
    # Should NOT attempt to match against vendor inventory
    inventory_calls = [c for c in session.calls if "VENDOR_INVENTORY" in c["sql"]]
    assert len(inventory_calls) == 0


def test_fee_and_surcharge_lines_excluded() -> None:
    """Fees and surcharges with no circuit_id should all be excluded."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1, service_id=None,
                desc="Regulatory Cost Recovery Fee",
                amount="2591.00", category="fee",
            ),
            _line_row(
                seq=2, service_id=None,
                desc="Universal Surcharge",
                amount="37138.00", category="surcharge",
            ),
            _line_row(
                seq=3, service_id=None,
                desc="Late Payment Charge",
                amount="0.00", category="fee",
            ),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["excluded"] == 3
    assert result["unmatched"] == 0
    assert result["matched"] == 0


def test_mixed_service_and_non_service_lines() -> None:
    """Real circuits should still match; taxes/fees should be excluded."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1, service_id="900212-INET-AFN",
                desc="1Gbps DIA", amount="1325.00",
                category="Internet",
            ),
            _line_row(
                seq=2, service_id=None,
                desc="Other Taxes", amount="6701.00",
                category="tax",
            ),
            _line_row(
                seq=3, service_id=None,
                desc="Universal Surcharge", amount="37138.00",
                category="surcharge",
            ),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", _inventory_match_row())

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["matched"] == 1
    assert result["excluded"] == 2
    assert result["unmatched"] == 0


def test_line_with_circuit_id_is_not_excluded_even_if_category_matches() -> None:
    """If a line has a circuit_id, it should NOT be excluded regardless of category."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1, service_id="CC-CKT-123",
                desc="Some fee-like service",
                amount="100.00", category="fee",
            ),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    result = json.loads(sut.handler(session, "INV-001"))

    # Has circuit_id, so it's treated as a real line (unmatched since not in inventory)
    assert result["excluded"] == 0
    assert result["unmatched"] == 1


def test_description_keyword_excludes_when_category_is_null() -> None:
    """When service_category is NULL, description keywords should still
    trigger exclusion for non-service lines."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1, service_id=None,
                desc="Other Taxes", amount="6701.00",
                category=None,
            ),
            _line_row(
                seq=2, service_id=None,
                desc="Regulatory Cost Recovery Fee", amount="2591.00",
                category=None,
            ),
            _line_row(
                seq=3, service_id=None,
                desc="Universal Surcharge applied", amount="500.00",
                category="Other",
            ),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["excluded"] == 3
    assert result["unmatched"] == 0
    # No inventory calls should be made for excluded lines
    inventory_calls = [c for c in session.calls if "VENDOR_INVENTORY" in c["sql"]]
    assert len(inventory_calls) == 0


def test_empty_string_circuit_id_treated_as_missing() -> None:
    """Empty string circuit_id should be treated same as None for exclusion."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1, service_id="",
                desc="Late Payment Charge", amount="0.00",
                category="fee",
            ),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["excluded"] == 1
    assert result["unmatched"] == 0


def test_new_excluded_charge_merges_excluded_without_separate_update() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1,
                service_id=None,
                desc="Regulatory Cost Recovery Fee",
                amount="2591.00",
                category="fee",
            ),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["excluded"] == 1
    charge_merges = [
        c for c in session.calls
        if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"]
    ]
    charge_updates = [
        c for c in session.calls
        if "UPDATE SA_INVOICE_CHARGE SET" in c["sql"]
    ]
    assert len(charge_merges) == 1
    assert charge_merges[0]["params"][-1] == "excluded"
    assert charge_updates == []


def test_credit_and_adjustment_lines_are_excluded_without_inventory_lookup() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1,
                service_id=None,
                desc="Promotional Credit",
                amount="-250.00",
                category="credit",
            ),
            _line_row(
                seq=2,
                service_id="",
                desc="Manual Adjustment",
                amount="-100.00",
                category="adjustment",
            ),
        ],
    )
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["excluded"] == 2
    assert result["unmatched"] == 0
    inventory_calls = [c for c in session.calls if "VENDOR_INVENTORY" in c["sql"]]
    assert inventory_calls == []


def test_negative_circuit_line_is_persisted_as_adjustment_not_active_mrc() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1,
                service_id="900212-INET-AFN",
                desc="1Gbps DIA reversal credit",
                amount="-100.00",
                category="Internet",
            ),
        ],
    )
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["excluded"] == 1
    assert result["matched"] == 0
    merge = next(c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"])
    assert merge["params"][8] == "adjustment"
    assert not any("VENDOR_INVENTORY" in call["sql"] for call in session.calls)


def test_nrc_line_is_not_compared_to_monthly_inventory_mrc() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1,
                service_id="900212-INET-AFN",
                desc="NRC installation",
                amount="85000.00",
                category="NRC",
            ),
        ],
    )
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["excluded"] == 1
    assert result["matched"] == 0
    merge = next(c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"])
    assert merge["params"][8] == "NRC"
    assert not any("VENDOR_INVENTORY" in call["sql"] for call in session.calls)


def test_compare_nets_reversal_credit_into_service_month_amount() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1,
                service_id="900808-ENET-AFN",
                desc="1Gbps Ethernet",
                amount="200.00",
                category="Ethernet",
                billing_period_start="2025-10-01",
                billing_period_end="2025-10-31",
            ),
            _line_row(
                seq=2,
                service_id="900808-ENET-AFN",
                desc="Reversal Credit",
                amount="-50.00",
                category="credit",
                billing_period_start="2025-10-01",
                billing_period_end="2025-10-31",
            ),
        ],
    )
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row(
        circuit_id="900808-ENET-AFN",
        mrc="150.00",
        category="Ethernet",
    ))

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["matched"] == 1
    assert result["excluded"] == 1
    merges = [call for call in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in call["sql"]]
    service_merge = next(call for call in merges if call["params"][2] == 1)
    credit_merge = next(call for call in merges if call["params"][2] == 2)
    assert service_merge["params"][9] == "150.00"
    assert credit_merge["params"][8] == "adjustment"


def test_full_reversal_credit_does_not_leave_zero_value_mrc_active() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1,
                service_id="900808-ENET-AFN",
                amount="100.00",
                billing_period_start="2025-10-01",
                billing_period_end="2025-10-31",
            ),
            _line_row(
                seq=2,
                service_id="900808-ENET-AFN",
                desc="Reversal Credit",
                amount="-100.00",
                category="credit",
                billing_period_start="2025-10-01",
                billing_period_end="2025-10-31",
            ),
        ],
    )
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row(
        circuit_id="900808-ENET-AFN",
        mrc="100.00",
    ))

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["matched"] == 0
    assert result["excluded"] == 2
    assert not any("VENDOR_INVENTORY" in call["sql"] for call in session.calls)


def test_compare_reconciles_obsolete_charges_and_resolves_stale_open_anomalies() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row(seq=2)])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    stale_anomaly_update = next(
        call for call in session.calls
        if "UPDATE ANOMALIES AS A" in call["sql"].upper()
    )
    assert "THEN 'resolved'" in stale_anomaly_update["sql"]
    assert "COALESCE(C.LINE_INDEX, -1) NOT IN (?)" in stale_anomaly_update["sql"].upper()
    assert stale_anomaly_update["params"] == ["INV-001", "INV-001", 2]
    stale_charge_delete = next(
        call for call in session.calls
        if "DELETE FROM SA_INVOICE_CHARGE" in call["sql"].upper()
    )
    assert "COALESCE(LINE_INDEX, -1) NOT IN (?)" in stale_charge_delete["sql"].upper()
    assert stale_charge_delete["params"] == ["INV-001", 2]


# ---------------------------------------------------------------------------
# Tests for snapshot_date filtering
# ---------------------------------------------------------------------------


def _invoice_with_date(invoice_date: str | None = "2024-01-15") -> list[dict[str, Any]]:
    """Invoice extract row with invoice_date populated."""
    return [
        {
            "INVOICE_EXTRACT_ID": "ext-001",
            "INVOICE_ID": "INV-001",
            "VENDOR_NAME": "Apex Fiber",
            "BILLING_PERIOD_START": "2024-01-01",
            "BILLING_PERIOD_END": "2024-01-31",
            "TOTAL_AMOUNT": "45000.00",
            "INVOICE_DATE": invoice_date,
        }
    ]


def test_snapshot_filter_passes_target_snapshot_to_inventory_query() -> None:
    """When invoice_date is set, inventory queries include SNAPSHOT_DATE filter."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_with_date("2024-01-15"))
    session.on("DATE_TRUNC", [{"TS": "2024-01-01"}])
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row()])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    json.loads(sut.handler(session, "INV-001"))

    # Verify that inventory queries include SNAPSHOT_DATE filter
    inventory_calls = [c for c in session.calls if "VENDOR_INVENTORY.SERVICE_INVENTORY si" in c["sql"]]
    assert len(inventory_calls) >= 1
    for call in inventory_calls:
        assert "SNAPSHOT_DATE" in call["sql"], "Inventory query should filter by SNAPSHOT_DATE"
        assert "2024-01-01" in call["params"], "Should pass computed target_snapshot as param"


def test_snapshot_ignores_period_start_when_invoice_date_missing() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_with_date(None))
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row()])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["partial"] == 1
    inventory_calls = [c for c in session.calls if "VENDOR_INVENTORY.SERVICE_INVENTORY si" in c["sql"]]
    assert inventory_calls == []


def test_snapshot_filter_unfiltered_when_no_date_available() -> None:
    """When service-period evidence is unavailable, the line is quarantined."""
    session = FakeSession()
    no_dates_invoice = [
        {
            "INVOICE_EXTRACT_ID": "ext-001",
            "INVOICE_ID": "INV-001",
            "VENDOR_NAME": "Apex Fiber",
            "BILLING_PERIOD_START": None,
            "BILLING_PERIOD_END": None,
            "TOTAL_AMOUNT": "45000.00",
            "INVOICE_DATE": None,
        }
    ]
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", no_dates_invoice)
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row()])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["partial"] == 1
    inventory_calls = [c for c in session.calls if "VENDOR_INVENTORY.SERVICE_INVENTORY si" in c["sql"]]
    assert inventory_calls == []


def test_reversed_line_period_is_quarantined_before_inventory_matching() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [_line_row(
            billing_period_start="2024-02-29",
            billing_period_end="2024-02-01",
        )],
    )
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["partial"] == 1
    assert not any("VENDOR_INVENTORY" in call["sql"] for call in session.calls)


def test_snapshot_filter_uses_month_based_comparison() -> None:
    """Snapshot filtering uses DATE_TRUNC('MONTH', SNAPSHOT_DATE) for month-based matching."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_with_date("2024-01-15"))
    session.on("DATE_TRUNC", [{"TS": "2024-01-01"}])
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row()])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    json.loads(sut.handler(session, "INV-001"))

    # Verify month-based comparison is used (not equality)
    inventory_calls = [c for c in session.calls if "VENDOR_INVENTORY.SERVICE_INVENTORY si" in c["sql"]]
    assert len(inventory_calls) >= 1
    for call in inventory_calls:
        if "SNAPSHOT_DATE" in call["sql"]:
            assert "DATE_TRUNC" in call["sql"], "Should use DATE_TRUNC for month-based matching"


def test_inventory_snapshot_uses_invoice_month_for_every_line() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_with_date("2024-03-15"))
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE",
        [
            _line_row(
                seq=1,
                billing_period_start="2024-01-01",
                billing_period_end="2024-01-31",
            ),
            _line_row(
                seq=2,
                service_id="900352-INET-AFN",
                billing_period_start="2024-02-01",
                billing_period_end="2024-02-29",
            ),
        ],
    )
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    json.loads(sut.handler(session, "INV-001"))

    inventory_calls = [
        call for call in session.calls
        if "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si" in call["sql"]
    ]
    assert len(inventory_calls) == 2
    assert {call["params"][-1] for call in inventory_calls} == {"2024-03-01"}


def test_compare_uses_canonical_circuit_key_for_lookup_and_persistence() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [
        _line_row(service_id=" test-circuit-a "),
    ])
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si",
        _inventory_match_row(circuit_id="TESTCIRCUITA"),
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["matched"] == 1
    inventory_call = next(
        call for call in session.calls
        if "FROM VENDOR_INVENTORY.SERVICE_INVENTORY si" in call["sql"]
    )
    assert inventory_call["params"][0] == "TESTCIRCUITA"
    assert "REGEXP_REPLACE" in inventory_call["sql"].upper()
    merge = next(call for call in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in call["sql"])
    assert merge["params"][3] == "TESTCIRCUITA"


def test_inventory_query_includes_order_by_snapshot_date_desc() -> None:
    """Inventory queries include ORDER BY SNAPSHOT_DATE DESC for deterministic results."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_with_date("2024-01-15"))
    session.on("DATE_TRUNC", [{"TS": "2024-01-01"}])
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row()])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY si", _inventory_match_row())

    json.loads(sut.handler(session, "INV-001"))

    # Verify ORDER BY is present for deterministic fallback
    inventory_calls = [c for c in session.calls if "VENDOR_INVENTORY.SERVICE_INVENTORY si" in c["sql"]]
    assert len(inventory_calls) >= 1
    for call in inventory_calls:
        assert "ORDER BY" in call["sql"], "Should ORDER BY for deterministic results"
        assert "SNAPSHOT_DATE DESC" in call["sql"]


def test_v1_0_60_migration_matches_standalone_compare_procedure_body() -> None:
    source_path = Path(__file__).resolve().parents[1] / "procedures" / "sp_compare_invoice_to_contract.py"
    migration_path = (
        Path(__file__).resolve().parents[2]
        / "migrations"
        / "V1.0.60__circuit_only_match_when_circuit_present.sql"
    )

    source = source_path.read_text(encoding="utf-8").rstrip()
    migration = migration_path.read_text(encoding="utf-8")
    migration_body = migration.split("AS\n$$", 1)[1].split("\n$$;", 1)[0].rstrip()

    assert migration_body == source
    assert "MERGE INTO SA_INVOICE_CHARGE" in migration
    assert "TRY_TO_DECIMAL(?, 12, 4)" in migration
    assert "ship_to_location" in migration


def test_ship_to_location_threaded_into_charge_merge() -> None:
    """A line item's ship_to_location flows through to the SA_INVOICE_CHARGE MERGE
    so the Rule 12 PRICE_VARIANCE_SOF detector can key on ship-to location."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    line = _line_row()
    line["SHIP_TO_LOCATION"] = "123 Main St, Denver, CO 80202"
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [line])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    merge_call = next(c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"])
    assert "ship_to_location" in merge_call["sql"]
    assert merge_call["params"][-2] == "123 Main St, Denver, CO 80202"


def test_ship_to_location_defaults_to_none_when_absent() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row()])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    merge_call = next(c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"])
    assert "ship_to_location" in merge_call["sql"]
    assert merge_call["params"][-2] is None


def test_ship_to_location_update_preserves_existing_when_source_null() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_rows())
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE", [_line_row()])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])

    sut.handler(session, "INV-001")

    merge_call = next(c for c in session.calls if "MERGE INTO SA_INVOICE_CHARGE" in c["sql"])
    assert (
        "target.ship_to_location = COALESCE(source.ship_to_location, target.ship_to_location)"
        in merge_call["sql"]
    )


def test_v1_0_42_repairs_nullable_legacy_charge_line_indexes() -> None:
    migration_path = (
        Path(__file__).resolve().parents[2]
        / "migrations"
        / "V1.0.42__repair_legacy_charge_line_indexes.sql"
    )
    migration = migration_path.read_text(encoding="utf-8").upper()

    assert "CREATE OR REPLACE TRANSIENT TABLE" in migration
    assert "LINE_INDEX IS NULL" in migration
    assert "ROW_NUMBER() OVER" in migration
    assert "DELETE FROM ANOMALIES" in migration
    assert "UPDATE SA_INVOICE_CHARGE" in migration
    assert "DROP TABLE IF EXISTS" in migration
