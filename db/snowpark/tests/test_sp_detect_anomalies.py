from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

_PROCEDURES_PATH = Path(__file__).resolve().parent.parent / "procedures"
if str(_PROCEDURES_PATH) not in sys.path:
    sys.path.insert(0, str(_PROCEDURES_PATH))

import pytest

import sp_detect_anomalies as sut


class _SnapshotValue:
    def __init__(self, value: int, display: str) -> None:
        self.value = value
        self.display = display

    def __gt__(self, other: "_SnapshotValue") -> bool:
        return self.value > other.value

    def __str__(self) -> str:
        return self.display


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


class StatefulAnomalySession(FakeSession):
    def __init__(self, charges: list[dict[str, Any]]) -> None:
        super().__init__()
        self.charges = charges
        self.anomalies: list[dict[str, Any]] = []

    def set_charges(self, charges: list[dict[str, Any]]) -> None:
        self.charges = charges

    def sql(self, query: str, params: list[Any] | None = None) -> _FakeResult:
        captured = list(params or [])
        query_upper = query.upper()
        if "DELETE FROM ANOMALIES" in query_upper:
            self.calls.append({"sql": query, "params": captured})
            protected_types = {
                anomaly_type
                for anomaly_type in (
                    "DUPLICATE_CIRCUIT_ON_INVOICE",
                    "DUPLICATE_BILLING",
                )
                if anomaly_type in query_upper
            }
            self.anomalies = [
                existing
                for existing in self.anomalies
                if (
                    existing["anomaly_type"].upper() in protected_types
                    or not (
                        existing["invoice_id"] == captured[0]
                        and existing["detection_method"] in captured[1:]
                    )
                )
            ]
            return _FakeResult([])
        if "SELECT ANOMALY_ID FROM ANOMALIES WHERE ANOMALY_ID = ?" in query_upper:
            self.calls.append({"sql": query, "params": captured})
            return _FakeResult(
                [
                    {"ANOMALY_ID": existing["anomaly_id"]}
                    for existing in self.anomalies
                    if existing["anomaly_id"] == captured[0]
                ]
            )
        if "SELECT ANOMALY_ID FROM ANOMALIES WHERE INVOICE_ID = ?" in query_upper:
            self.calls.append({"sql": query, "params": captured})
            return _FakeResult(
                [
                    {"ANOMALY_ID": existing["anomaly_id"]}
                    for existing in self.anomalies
                    if existing["invoice_id"] == captured[0]
                    and existing["anomaly_type"] == captured[1]
                    and existing["detection_method"] == captured[2]
                    and existing["charge_id"] == captured[3]
                ][:1]
            )
        if "FROM SA_INVOICE_CHARGE WHERE INVOICE_ID" in query_upper:
            self.calls.append({"sql": query, "params": captured})
            return _FakeResult(self.charges)
        if "MERGE INTO ANOMALIES" in query_upper:
            self.calls.append({"sql": query, "params": captured})
            record = {
                "anomaly_id": captured[0],
                "invoice_id": captured[1],
                "so_id": captured[2],
                "contract_id": captured[3],
                "charge_id": captured[4],
                "anomaly_type": captured[5],
                "severity": captured[6],
                "description": captured[7],
                "invoice_amount": captured[8],
                "expected_amount": captured[9],
                "delta_pct": captured[10],
                "detection_method": captured[11],
                "cortex_reasoning": captured[12],
                "status": captured[13],
                "circuit_id": captured[14],
            }
            natural_key_enabled = "TARGET.INVOICE_ID = SOURCE.INVOICE_ID" in query_upper
            match = next(
                (
                    existing
                    for existing in self.anomalies
                    if (
                        natural_key_enabled
                        and record["anomaly_type"] == "duplicate_circuit_on_invoice"
                        and existing["invoice_id"] == record["invoice_id"]
                        and existing["anomaly_type"] == record["anomaly_type"]
                        and existing["detection_method"] == record["detection_method"]
                        and (
                            existing["charge_id"] == record["charge_id"]
                            or (
                                existing["charge_id"] is None
                                and record["charge_id"] is None
                            )
                        )
                    )
                    or (
                        natural_key_enabled
                        and record["anomaly_type"] != "duplicate_circuit_on_invoice"
                        and existing["anomaly_id"] == record["anomaly_id"]
                        and existing["invoice_id"] == record["invoice_id"]
                        and existing["anomaly_type"] == record["anomaly_type"]
                        and existing["detection_method"] == record["detection_method"]
                        and (
                            existing["charge_id"] == record["charge_id"]
                            or (
                                existing["charge_id"] is None
                                and record["charge_id"] is None
                            )
                        )
                    )
                ),
                None,
            )
            if match is None:
                self.anomalies.append(record)
            else:
                for key in (
                    "so_id",
                    "contract_id",
                    "charge_id",
                    "circuit_id",
                    "anomaly_type",
                    "severity",
                    "description",
                    "invoice_amount",
                    "expected_amount",
                    "delta_pct",
                    "detection_method",
                    "cortex_reasoning",
                ):
                    match[key] = record[key]
            return _FakeResult([])
        return super().sql(query, params)


def _invoice_extract_row() -> list[dict[str, Any]]:
    return [
        {
            "INVOICE_EXTRACT_ID": "ext-001",
            "INVOICE_ID": "INV-001",
            "VENDOR_NAME": "Apex Fiber",
            "TOTAL_AMOUNT": "45000.00",
            "BILLING_PERIOD_START": "2024-01-01",
            "BILLING_PERIOD_END": "2024-01-31",
            "INVOICE_DATE": "2024-01-15",
        }
    ]


def _month_ts_from_param(_query: str, params: list[Any]) -> list[dict[str, Any]]:
    if not params:
        return []
    text = str(params[0])[:10]
    try:
        from datetime import date as _date
        parsed = _date.fromisoformat(text)
    except ValueError:
        return []
    return [{"TS": parsed.replace(day=1).isoformat()}]


def _charge_row(
    charge_id: str = "CHG-1",
    circuit_id: str = "900212-INET-AFN",
    invoiced: str = "1325.00",
    contracted: str = "1325.00",
    delta_pct: str | None = "0.00",
    match_status: str = "matched",
    description: str = "1Gbps DIA",
    invoiced_bw: float | None = 1000.0,
    contracted_bw: float | None = 1000.0,
    billing_period_start: str | None = "2024-01-01",
    billing_period_end: str | None = "2024-01-31",
) -> dict[str, Any]:
    return {
        "CHARGE_ID": charge_id,
        "INVOICE_ID": "INV-001",
        "SO_ID": "A1000-B2000",
        "SERVICE_ID": "SVC-1006",
        "CIRCUIT_ID": circuit_id,
        "DESCRIPTION": description,
        "CHARGE_TYPE": "MRC",
        "INVOICED_AMOUNT": invoiced,
        "CONTRACTED_AMOUNT": contracted,
        "DELTA_PCT": delta_pct,
        "MATCH_STATUS": match_status,
        "INVOICED_BANDWIDTH_MBPS": invoiced_bw,
        "CONTRACTED_BANDWIDTH_MBPS": contracted_bw,
        "BILLING_PERIOD_START": billing_period_start,
        "BILLING_PERIOD_END": billing_period_end,
    }


def _setup_base_session(charges: list[dict[str, Any]]) -> FakeSession:
    """Create a session with invoice + charges, no inventory/SOF queries returning data."""
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", _invoice_extract_row())
    session.on("DELETE FROM ANOMALIES", [])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", charges)
    session.on("INSERT INTO ANOMALIES", [])
    session.on("UPDATE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])
    session.on("FROM SERVICE_ORDER_FORMS.SOF_CIRCUIT", [])
    session.on("AS TS", _month_ts_from_param)
    cortex_resp = '{"legitimate": false, "reasoning": "test", "severity": "medium"}'
    session.on("SNOWFLAKE.CORTEX.COMPLETE", [{"RESPONSE": cortex_resp}])
    return session


def _synthetic_charge_row(
    charge_id: str,
    circuit_id: str | None,
    invoiced: str,
    billing_period_start: str | None = "2024-01-01",
    billing_period_end: str | None = "2024-01-31",
) -> dict[str, Any]:
    row = _charge_row(
        charge_id=charge_id,
        circuit_id=circuit_id,
        invoiced=invoiced,
        contracted="100.00",
        delta_pct="0.00",
        description="TEST-SERVICE",
        billing_period_start=billing_period_start,
        billing_period_end=billing_period_end,
    )
    row.update(
        {
            "INVOICE_ID": "TEST-INVOICE-001",
            "SO_ID": "TEST-SO-001",
            "SERVICE_ID": "TEST-SERVICE-001",
        }
    )
    return row


def _setup_synthetic_base_session(charges: list[dict[str, Any]]) -> FakeSession:
    session = FakeSession()
    return _configure_synthetic_base_session(session, charges)


def _configure_synthetic_base_session(
    session: FakeSession, charges: list[dict[str, Any]]
) -> FakeSession:
    session.on(
        "FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT",
        [
            {
                "INVOICE_EXTRACT_ID": "TEST-EXTRACT-001",
                "INVOICE_ID": "TEST-INVOICE-001",
                "VENDOR_NAME": "TEST-VENDOR",
                "TOTAL_AMOUNT": "300.00",
                "BILLING_PERIOD_START": "2024-01-01",
                "BILLING_PERIOD_END": "2024-01-31",
                "INVOICE_DATE": "2024-01-15",
            }
        ],
    )
    session.on("DELETE FROM ANOMALIES", [])
    session.on("FROM SA_INVOICE_CHARGE WHERE invoice_id", charges)
    session.on("INSERT INTO ANOMALIES", [])
    session.on("UPDATE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", [])
    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", [])
    session.on("FROM SERVICE_ORDER_FORMS.SOF_CIRCUIT", [])
    session.on("AS TS", _month_ts_from_param)
    session.on(
        "SNOWFLAKE.CORTEX.COMPLETE",
        [{"RESPONSE": '{"legitimate": false, "reasoning": "TEST", "severity": "medium"}'}],
    )
    return session


def _setup_stateful_synthetic_base_session(
    charges: list[dict[str, Any]],
) -> StatefulAnomalySession:
    session = StatefulAnomalySession(charges)
    _configure_synthetic_base_session(session, charges)
    return session


def _persisted_anomalies(session: FakeSession, anomaly_type: str) -> list[dict[str, Any]]:
    return [
        call
        for call in session.calls
        if len(call["params"]) > 7 and call["params"][5] == anomaly_type
    ]


def test_invoice_not_found_raises() -> None:
    session = FakeSession()
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", [])

    with pytest.raises(ValueError, match="not found in LLM_INVOICE_EXTRACT"):
        sut.handler(session, "missing-id")


def test_price_variance_detected() -> None:
    charges = [_charge_row(invoiced="1500.00", contracted="1325.00", delta_pct="13.21")]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE" in result["by_type"]
    assert result["by_type"]["PRICE_VARIANCE"] >= 1
    assert result["finance_summary"] == {
        "invoice_id": "INV-001",
        "currency": "USD",
        "invoice_total": "45000.00",
        "line_items_analyzed": 1,
        "anomalies_detected": 1,
        "potential_financial_impact": "175.00",
        "potential_underbilling": "0.00",
        "review_population_before": 1,
        "review_population_after": 1,
        "review_population_reduction_count": 0,
        "review_population_reduction_percent": "0.00",
        "review_population_reduction_statement": (
            "Instead of asking Finance to review 1 charge, "
            "we've reduced the review population to 1 exception "
            "that actually requires attention."
        ),
    }


def test_insert_anomaly_binds_circuit_id_column() -> None:
    session = FakeSession()
    anomaly = sut._DetectedAnomaly(
        anomaly_type="PRICE_VARIANCE_SOF",
        severity="medium",
        description="Circuit 900056INETAFN: SOF price variance",
        invoice_amount=Decimal("4515"),
        expected_amount=Decimal("4300"),
        delta_pct=Decimal("5"),
        detection_method="rule",
        source_charge_id="CHG-1",
        circuit_id="900056INETAFN",
    )

    sut._insert_anomaly(session, "INV-1", anomaly)

    merge_calls = [c for c in session.calls if "MERGE INTO ANOMALIES" in c["sql"]]
    assert len(merge_calls) == 1
    assert "? AS circuit_id" in merge_calls[0]["sql"]
    assert "source.circuit_id" in merge_calls[0]["sql"]
    # circuit_id is bound last, appended after the status param.
    assert merge_calls[0]["params"][-1] == "900056INETAFN"


def test_anomaly_persists_normalized_circuit_id_end_to_end() -> None:
    session = _setup_stateful_synthetic_base_session(
        [_synthetic_charge_row("TEST-CHARGE-01", "900056-INET-AFN", "150.00")]
    )

    sut.handler(session, "TEST-INVOICE-001")

    price_variances = [
        row for row in session.anomalies if row["anomaly_type"] == "PRICE_VARIANCE"
    ]
    assert price_variances, "expected a PRICE_VARIANCE anomaly"
    # circuit_id is persisted normalized (separators stripped, upper-cased) so the UI
    # can match it against the differently-formatted invoice-line circuit id.
    assert price_variances[0]["circuit_id"] == "900056INETAFN"


def test_non_price_variance_rule_leaves_circuit_id_null_by_design() -> None:
    """Scope lock for v1 price-variance circuit_id population.

    Only the price-variance family (PRICE_VARIANCE, PRICE_VARIANCE_SOF, and the
    LLM-reviewed PRICE_VARIANCE) populate `circuit_id` in this migration --
    they are the anomaly types the service agreement auditor invoice-detail UI matches on today.
    Every other rule intentionally leaves `circuit_id` NULL; threading it
    through those constructors is deferred until a consumer needs it.

    This test documents that decision and prevents an accidental future edit
    from either dropping `circuit_id` on PRICE_VARIANCE or silently extending
    it to unrelated rules that carry precise description-based assertions.
    """
    charge = _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "150.00")
    # match_status="unmatched" triggers PHANTOM_BILLING, which is a
    # representative non-price-variance rule with a known circuit but which
    # this migration does not populate on ANOMALIES.circuit_id.
    charge["MATCH_STATUS"] = "unmatched"
    session = _setup_stateful_synthetic_base_session([charge])

    sut.handler(session, "TEST-INVOICE-001")

    phantom_rows = [
        row for row in session.anomalies if row["anomaly_type"] == "PHANTOM_BILLING"
    ]
    assert phantom_rows, "expected a PHANTOM_BILLING anomaly"
    assert phantom_rows[0]["circuit_id"] is None, (
        "PHANTOM_BILLING intentionally leaves circuit_id NULL in v1 "
        "(consumer-scoped rollout). If a future change needs circuit_id here, "
        "update the constructor AND flip this assertion in the same change."
    )

    price_variance_rows = [
        row for row in session.anomalies if row["anomaly_type"] == "PRICE_VARIANCE"
    ]
    assert price_variance_rows, "expected the same charge to also fire PRICE_VARIANCE"
    assert price_variance_rows[0]["circuit_id"] == "TESTCIRCUITA", (
        "PRICE_VARIANCE is the shipped consumer of this column; the same "
        "charge that leaves PHANTOM_BILLING's circuit_id NULL must still "
        "populate PRICE_VARIANCE's."
    )


def test_finance_summary_separates_overcharge_and_underbilling() -> None:
    charges = [
        _charge_row(
            charge_id="CHG-OVER",
            circuit_id="CIRCUIT-OVER",
            invoiced="1500.00",
            contracted="1325.00",
            delta_pct="13.21",
        ),
        _charge_row(
            charge_id="CHG-UNDER",
            circuit_id="CIRCUIT-UNDER",
            invoiced="1200.00",
            contracted="1325.00",
            delta_pct="-9.43",
        ),
        _charge_row(
            charge_id="CHG-MATCHED",
            circuit_id="CIRCUIT-MATCHED",
            invoiced="500.00",
            contracted="500.00",
            delta_pct="0.00",
        ),
    ]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))
    summary = result["finance_summary"]

    assert summary["potential_financial_impact"] == "175.00"
    assert summary["potential_underbilling"] == "125.00"
    assert summary["review_population_before"] == 3
    assert summary["review_population_after"] == 2
    assert summary["review_population_reduction_count"] == 1
    assert summary["review_population_reduction_percent"] == "33.33"


def test_finance_summary_does_not_treat_expected_only_anomaly_as_overcharge() -> None:
    anomaly = sut._DetectedAnomaly(
        anomaly_type="MISSING_CONTRACTED_CHARGE",
        severity="medium",
        description="missing contracted charge",
        invoice_amount=Decimal("0.00"),
        expected_amount=Decimal("100.00"),
        delta_pct=None,
        detection_method="rule",
    )

    summary = sut._build_finance_summary(
        "INV-001",
        Decimal("100.00"),
        [],
        [anomaly],
    )

    assert summary["potential_financial_impact"] == "0.00"
    assert summary["potential_underbilling"] == "100.00"


def test_finance_summary_excludes_nrc_from_review_population() -> None:
    nrc_charge = _charge_row(invoiced="250.00", contracted="250.00")
    nrc_charge["CHARGE_TYPE"] = "NRC"
    session = _setup_base_session([nrc_charge])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["finance_summary"]["line_items_analyzed"] == 0
    assert result["finance_summary"]["review_population_before"] == 0


def test_money_string_uses_explicit_half_up_rounding() -> None:
    assert sut._money_string(Decimal("1.005")) == "1.01"
    assert sut._money_string(Decimal("1.004")) == "1.00"


def test_no_price_variance_when_exact_match() -> None:
    """When invoiced_amount == contracted_amount (exact match), no PRICE_VARIANCE fires."""
    charges = [_charge_row(invoiced="1325.00", contracted="1325.00", delta_pct="0")]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE" not in result.get("by_type", {})


def test_price_variance_fires_when_delta_pct_rounds_to_zero() -> None:
    """Amounts differ by a tiny amount whose delta_pct rounds to 0.0000 in NUMBER(8,4).

    The rule must still fire because it compares amounts directly, not delta_pct.
    """
    charges = [_charge_row(invoiced="1000.004", contracted="1000.00", delta_pct="0.0000")]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE" in result["by_type"]


def test_phantom_billing_for_unmatched_charge() -> None:
    charges = [_charge_row(match_status="unmatched", contracted="0", delta_pct=None)]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PHANTOM_BILLING" in result["by_type"]


def test_no_phantom_billing_for_matched_charge() -> None:
    charges = [_charge_row(match_status="matched")]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PHANTOM_BILLING" not in result.get("by_type", {})


def test_disconnected_billing_when_status_not_active() -> None:
    charges = [_charge_row(match_status="matched")]
    session = _setup_base_session(charges)
    session.on("AS TS", [{"TS": "2024-01-01"}])
    session.on(
        "CIRCUIT_ID, STATUS, SNAPSHOT_DATE FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [{"CIRCUIT_ID": "900212-INET-AFN", "STATUS": "Pending Install",
          "SNAPSHOT_DATE": "2024-01-01"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "DISCONNECTED_BILLING" in result["by_type"]


def test_disconnected_billing_uses_invoice_month_snapshot_for_every_line() -> None:
    session = FakeSession()
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [
            {
                "CIRCUIT_ID": "TEST-CIRCUIT-A",
                "STATUS": "Active",
                "SNAPSHOT_DATE": "2025-01-01",
            },
            {
                "CIRCUIT_ID": "TEST-CIRCUIT-A",
                "STATUS": "Disconnected",
                "SNAPSHOT_DATE": "2025-02-01",
            },
        ],
    )
    common = {
        "invoice_id": "INV-001",
        "so_id": None,
        "service_id": None,
        "circuit_id": "TEST-CIRCUIT-A",
        "description": "service",
        "charge_type": "MRC",
        "invoiced_amount": Decimal("100.00"),
        "contracted_amount": Decimal("100.00"),
        "delta_pct": Decimal("0"),
        "match_status": "matched",
        "invoiced_bandwidth_mbps": None,
        "contracted_bandwidth_mbps": None,
    }
    charges = [
        sut._ChargeRow(
            charge_id="CHG-JAN",
            billing_period_start="2025-01-01",
            billing_period_end="2025-01-31",
            **common,
        ),
        sut._ChargeRow(
            charge_id="CHG-FEB",
            billing_period_start="2025-02-01",
            billing_period_end="2025-02-28",
            **common,
        ),
    ]

    assert sut._check_disconnected_billing(session, charges, target_snapshot="2025-01-01") == []

    feb = sut._check_disconnected_billing(session, charges, target_snapshot="2025-02-01")
    assert sorted(a.source_charge_id for a in feb) == ["CHG-FEB", "CHG-JAN"]


def test_no_disconnected_billing_when_active() -> None:
    charges = [_charge_row(match_status="matched")]
    session = _setup_base_session(charges)
    session.on(
        "CIRCUIT_ID, STATUS, SNAPSHOT_DATE FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [{"CIRCUIT_ID": "900212-INET-AFN", "STATUS": "Active"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "DISCONNECTED_BILLING" not in result.get("by_type", {})


def test_missing_billing_for_active_circuit_not_on_invoice() -> None:
    charges = [_charge_row(circuit_id="900212-INET-AFN")]
    session = _setup_base_session(charges)
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900212-INET-AFN", "MRC": "1325.00",
             "SERVICE_SUMMARY": "1Gbps DIA", "SERVICE_SPEED_MBPS": 1000.0,
             "STATUS": "Active"},
            {"CIRCUIT_ID": "999999-INET-AFN", "MRC": "800.00",
             "SERVICE_SUMMARY": "100Mbps DIA", "SERVICE_SPEED_MBPS": 100.0,
             "STATUS": "Active"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "MISSING_BILLING" in result["by_type"]
    assert result["by_type"]["MISSING_BILLING"] == 1


def test_missing_billing_deduplicates_inventory_snapshots() -> None:
    charges = [_charge_row(circuit_id="900212-INET-AFN")]
    session = _setup_base_session(charges)
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "999999-INET-AFN", "MRC": "800.00",
             "SERVICE_SUMMARY": "100Mbps DIA", "SERVICE_SPEED_MBPS": 100.0,
             "STATUS": "Active",
             "SNAPSHOT_DATE": "2025-12-01"},
            {"CIRCUIT_ID": "999999-INET-AFN", "MRC": "800.00",
             "SERVICE_SUMMARY": "100Mbps DIA", "SERVICE_SPEED_MBPS": 100.0,
             "STATUS": "Active",
             "SNAPSHOT_DATE": "2026-01-01"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["by_type"]["MISSING_BILLING"] == 1


def test_missing_billing_selects_latest_snapshot_before_active_filter() -> None:
    charges = [_charge_row(circuit_id="900212-INET-AFN")]
    session = _setup_base_session(charges)
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [
            {
                "CIRCUIT_ID": "999999-INET-AFN",
                "MRC": "800.00",
                "SERVICE_SUMMARY": "100Mbps DIA",
                "STATUS": "Active",
                "SNAPSHOT_DATE": "2025-12-01",
            },
            {
                "CIRCUIT_ID": "999999-INET-AFN",
                "MRC": "800.00",
                "SERVICE_SUMMARY": "100Mbps DIA",
                "STATUS": "Disconnected",
                "SNAPSHOT_DATE": "2026-01-01",
            },
        ],
    )

    anomalies = sut._check_missing_billing(
        session,
        "INV-001",
        [sut._ChargeRow(**{
            "charge_id": "CHG-1",
            "invoice_id": "INV-001",
            "so_id": None,
            "service_id": None,
            "circuit_id": "900212-INET-AFN",
            "description": "service",
            "charge_type": "MRC",
            "invoiced_amount": Decimal("1325.00"),
            "contracted_amount": Decimal("1325.00"),
            "delta_pct": Decimal("0"),
            "match_status": "matched",
            "invoiced_bandwidth_mbps": None,
            "contracted_bandwidth_mbps": None,
            "billing_period_start": "2026-01-01",
            "billing_period_end": "2026-01-31",
        })],
        "Apex Fiber",
    )

    assert anomalies == []


def test_missing_billing_uses_canonical_circuit_identity() -> None:
    session = _setup_base_session([])
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [
            {
                "CIRCUIT_ID": "TESTCIRCUITA",
                "MRC": "800.00",
                "SERVICE_SUMMARY": "100Mbps DIA",
                "STATUS": "Active",
                "SNAPSHOT_DATE": "2026-01-01",
            }
        ],
    )
    charge = sut._ChargeRow(
        charge_id="CHG-1",
        invoice_id="INV-001",
        so_id=None,
        service_id=None,
        circuit_id=" test-circuit-a ",
        description="service",
        charge_type="MRC",
        invoiced_amount=Decimal("1325.00"),
        contracted_amount=Decimal("1325.00"),
        delta_pct=Decimal("0"),
        match_status="matched",
        invoiced_bandwidth_mbps=None,
        contracted_bandwidth_mbps=None,
        billing_period_start="2026-01-01",
        billing_period_end="2026-01-31",
    )

    anomalies = sut._check_missing_billing(
        session,
        "INV-001",
        [charge],
        "Apex Fiber",
    )

    assert anomalies == []


def test_inventory_snapshot_dedupe_compares_raw_snapshot_values() -> None:
    rows = [
        {"CIRCUIT_ID": "999999-INET-AFN", "SNAPSHOT_DATE": _SnapshotValue(1, "z-old")},
        {"CIRCUIT_ID": "999999-INET-AFN", "SNAPSHOT_DATE": None},
        {"CIRCUIT_ID": "999999-INET-AFN", "SNAPSHOT_DATE": _SnapshotValue(2, "a-new")},
    ]

    latest = sut._latest_inventory_rows_by_circuit(rows)

    assert latest == [rows[2]]


def test_bandwidth_mismatch_detected() -> None:
    charges = [_charge_row(invoiced_bw=100.0, contracted_bw=1000.0)]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "BANDWIDTH_MISMATCH" in result["by_type"]


def test_no_bandwidth_mismatch_when_equal() -> None:
    charges = [_charge_row(invoiced_bw=1000.0, contracted_bw=1000.0)]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "BANDWIDTH_MISMATCH" not in result.get("by_type", {})


def test_single_circuit_occurrence_has_no_duplicate_circuit_anomaly() -> None:
    session = _setup_synthetic_base_session(
        [_synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00")]
    )

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert "duplicate_circuit_on_invoice" not in result.get("by_type", {})


def test_duplicate_circuit_flags_each_additional_overlapping_occurrence_with_different_amounts() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
            _synthetic_charge_row("TEST-CHARGE-03", "TEST-CIRCUIT-A", "300.00"),
        ]
    )

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert result["by_type"]["duplicate_circuit_on_invoice"] == 2


def test_different_circuits_with_one_occurrence_each_have_no_duplicate_anomaly() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-B", "200.00"),
        ]
    )

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert "duplicate_circuit_on_invoice" not in result.get("by_type", {})


def test_duplicate_circuit_normalizes_whitespace_and_ignores_blank_ids() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "   ", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "\t", "200.00"),
            _synthetic_charge_row("TEST-CHARGE-03", " TEST-CIRCUIT-A ", "300.00"),
            _synthetic_charge_row("TEST-CHARGE-04", "TEST-CIRCUIT-A", "400.00"),
        ]
    )

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert result["by_type"]["duplicate_circuit_on_invoice"] == 1
    anomalies = _persisted_anomalies(session, "duplicate_circuit_on_invoice")
    assert anomalies[0]["params"][4] == "TEST-CHARGE-04"
    assert "circuit_id=TESTCIRCUITA" in anomalies[0]["params"][7]
    assert (
        "billing_period_start=2024-01-01; billing_period_end=2024-01-31"
        in anomalies[0]["params"][7]
    )


def test_duplicate_circuit_uses_canonical_connection_key_and_detail() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-03", " test-circuit-a ", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-01", "TESTCIRCUITA", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "100.00"),
        ]
    )

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert result["by_type"]["duplicate_circuit_on_invoice"] == 2
    anomalies = _persisted_anomalies(session, "duplicate_circuit_on_invoice")
    assert [call["params"][4] for call in anomalies] == [
        "TEST-CHARGE-02",
        "TEST-CHARGE-03",
    ]
    assert all(
        call["params"][7]
        == (
            "circuit_id=TESTCIRCUITA; total_occurrences=3; "
            f"occurrence={index}; charge_amounts=[$100.00, $100.00, $100.00]; "
            "billing_period_start=2024-01-01; billing_period_end=2024-01-31"
        )
        for index, call in enumerate(anomalies, start=2)
    )


def test_duplicate_circuit_ignores_blank_and_punctuation_only_ids() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "   ", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "\t", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-03", "---", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-04", "---", "100.00"),
        ]
    )

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert "duplicate_circuit_on_invoice" not in result.get("by_type", {})


def test_duplicate_circuit_detail_order_is_deterministic() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-03", "TEST-CIRCUIT-A", "30.00"),
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "10.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "20.00"),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")

    anomalies = _persisted_anomalies(session, "duplicate_circuit_on_invoice")
    assert [call["params"][4] for call in anomalies] == [
        "TEST-CHARGE-02",
        "TEST-CHARGE-03",
    ]
    assert [call["params"][7] for call in anomalies] == [
        (
            "circuit_id=TESTCIRCUITA; total_occurrences=3; occurrence=2; "
            "charge_amounts=[$10.00, $20.00, $30.00]; "
            "billing_period_start=2024-01-01; billing_period_end=2024-01-31"
        ),
        (
            "circuit_id=TESTCIRCUITA; total_occurrences=3; occurrence=3; "
            "charge_amounts=[$10.00, $20.00, $30.00]; "
            "billing_period_start=2024-01-01; billing_period_end=2024-01-31"
        ),
    ]


def test_fetch_charges_uses_deterministic_ordering() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-03", "TEST-CIRCUIT-A", "30.00"),
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "10.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "20.00"),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")

    charge_queries = [
        call["sql"].upper()
        for call in session.calls
        if "FROM SA_INVOICE_CHARGE" in call["sql"].upper()
    ]
    assert charge_queries
    assert "ORDER BY" in charge_queries[0]
    assert "BILLING_PERIOD_START" in charge_queries[0]
    assert "BILLING_PERIOD_END" in charge_queries[0]
    assert "CHARGE_ID" in charge_queries[0]


def test_duplicate_circuit_does_not_flag_adjacent_multi_month_occurrences() -> None:
    """Combined invoice: circuits 900808-ENET-AFN and 900203-INET-AFN each carry
    Oct/Nov/Dec 2025 charges. Because the periods are consecutive and do not
    overlap, this is back/advance billing rather than duplicate billing.
    """
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row(
                "TEST-CHARGE-01", "900808-ENET-AFN", "212.26",
                billing_period_start="2025-10-28", billing_period_end="2025-10-31",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-02", "900808-ENET-AFN", "1645.00",
                billing_period_start="2025-11-01", billing_period_end="2025-11-30",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-03", "900808-ENET-AFN", "1645.00",
                billing_period_start="2025-12-01", billing_period_end="2025-12-31",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-04", "900203-INET-AFN", "220.65",
                billing_period_start="2025-10-28", billing_period_end="2025-10-31",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-05", "900203-INET-AFN", "1710.00",
                billing_period_start="2025-11-01", billing_period_end="2025-11-30",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-06", "900203-INET-AFN", "1710.00",
                billing_period_start="2025-12-01", billing_period_end="2025-12-31",
            ),
        ]
    )

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert "duplicate_circuit_on_invoice" not in result.get("by_type", {})
    assert not _persisted_anomalies(session, "duplicate_circuit_on_invoice")


def test_duplicate_circuit_flags_overlapping_billing_periods() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row(
                "TEST-CHARGE-01", "900808-ENET-AFN", "1645.00",
                billing_period_start="2025-11-01", billing_period_end="2025-11-30",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-02", "900808-ENET-AFN", "1645.00",
                billing_period_start="2025-11-15", billing_period_end="2025-12-14",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-03", "900203-INET-AFN", "1710.00",
                billing_period_start="2025-12-01", billing_period_end="2025-12-31",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-04", "900203-INET-AFN", "1710.00",
                billing_period_start="2025-12-01", billing_period_end="2025-12-31",
            ),
        ]
    )

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert result["by_type"]["duplicate_circuit_on_invoice"] == 2
    anomalies = _persisted_anomalies(session, "duplicate_circuit_on_invoice")
    assert len(anomalies) == 2
    assert all(call["params"][6] == "critical" for call in anomalies)
    by_charge_id = {call["params"][4]: call["params"][7] for call in anomalies}
    assert set(by_charge_id) == {
        "TEST-CHARGE-02", "TEST-CHARGE-04",
    }

    assert by_charge_id["TEST-CHARGE-02"] == (
        "circuit_id=900808ENETAFN; total_occurrences=2; occurrence=2; "
        "charge_amounts=[$1645.00, $1645.00]; "
        "billing_period_start=2025-11-15; billing_period_end=2025-12-14"
    )
    assert by_charge_id["TEST-CHARGE-04"] == (
        "circuit_id=900203INETAFN; total_occurrences=2; occurrence=2; "
        "charge_amounts=[$1710.00, $1710.00]; "
        "billing_period_start=2025-12-01; billing_period_end=2025-12-31"
    )


def test_duplicate_circuit_treats_reversed_billing_period_as_ambiguous() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row(
                "TEST-CHARGE-01",
                "TEST-CIRCUIT-A",
                "100.00",
                billing_period_start="2025-01-31",
                billing_period_end="2025-01-01",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-02",
                "TEST-CIRCUIT-A",
                "100.00",
                billing_period_start="2025-02-01",
                billing_period_end="2025-02-28",
            ),
        ]
    )

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert result["by_type"]["duplicate_circuit_on_invoice"] == 1


def test_duplicate_circuit_billing_period_evidence_handles_missing_start() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row(
                "TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00",
                billing_period_start="2024-10-01", billing_period_end="2024-10-31",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-02", "TEST-CIRCUIT-A", "100.00",
                billing_period_start=None, billing_period_end="2024-11-30",
            ),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")

    anomalies = _persisted_anomalies(session, "duplicate_circuit_on_invoice")
    assert (
        "billing_period_start=unknown; billing_period_end=2024-11-30"
        in anomalies[0]["params"][7]
    )


def test_duplicate_circuit_billing_period_evidence_handles_missing_end() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row(
                "TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00",
                billing_period_start="2024-10-01", billing_period_end="2024-10-31",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-02", "TEST-CIRCUIT-A", "100.00",
                billing_period_start="2024-11-01", billing_period_end=None,
            ),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")

    anomalies = _persisted_anomalies(session, "duplicate_circuit_on_invoice")
    assert (
        "billing_period_start=2024-11-01; billing_period_end=unknown"
        in anomalies[0]["params"][7]
    )


def test_duplicate_circuit_billing_period_evidence_handles_both_missing() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row(
                "TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00",
                billing_period_start="2024-10-01", billing_period_end="2024-10-31",
            ),
            _synthetic_charge_row(
                "TEST-CHARGE-02", "TEST-CIRCUIT-A", "100.00",
                billing_period_start=None, billing_period_end=None,
            ),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")

    anomalies = _persisted_anomalies(session, "duplicate_circuit_on_invoice")
    assert (
        "billing_period_start=unknown; billing_period_end=unknown"
        in anomalies[0]["params"][7]
    )


def test_duplicate_circuit_replay_is_idempotent_and_preserves_status() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")
    first = _persisted_anomalies(session, "duplicate_circuit_on_invoice")
    sut.handler(session, "TEST-INVOICE-001")
    second = _persisted_anomalies(session, "duplicate_circuit_on_invoice")

    assert first[0]["params"][0] == second[0]["params"][0]
    matched_sql = first[0]["sql"].upper().split("WHEN NOT MATCHED", 1)[0]
    assert "WHEN MATCHED THEN UPDATE SET" in matched_sql
    assert "STATUS =" not in matched_sql
    assert all(
        "DUPLICATE_CIRCUIT_ON_INVOICE" in call["sql"].upper()
        for call in session.calls
        if "DELETE FROM ANOMALIES" in call["sql"].upper()
    )


def test_duplicate_circuit_findings_are_not_auto_resolved_or_purged() -> None:
    session = _setup_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")

    assert _persisted_anomalies(session, "duplicate_circuit_on_invoice")
    purge_calls = [
        call
        for call in session.calls
        if "DELETE FROM ANOMALIES" in call["sql"].upper()
    ]
    assert all(
        "DUPLICATE_CIRCUIT_ON_INVOICE" in call["sql"].upper()
        for call in purge_calls
    )
    assert not any(
        "UPDATE ANOMALIES" in call["sql"] and "RESOLVED" in call["sql"].upper()
        for call in session.calls
    )


def test_duplicate_circuit_flags_only_additional_occurrence() -> None:
    charges = [
        _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
        _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "100.00"),
    ]
    session = _setup_synthetic_base_session(charges)

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert result["by_type"]["duplicate_circuit_on_invoice"] == 1


def test_duplicate_circuit_flags_different_amounts() -> None:
    charges = [
        _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
        _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "500.00"),
    ]
    session = _setup_synthetic_base_session(charges)

    result = json.loads(sut.handler(session, "TEST-INVOICE-001"))

    assert result["by_type"]["duplicate_circuit_on_invoice"] == 1


def test_duplicate_circuit_matches_preexisting_random_id_and_preserves_status() -> None:
    session = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )
    session.anomalies.append(
        {
            "anomaly_id": "TEST-RANDOM-ANOMALY-001",
            "invoice_id": "TEST-INVOICE-001",
            "so_id": "TEST-SO-001",
            "contract_id": None,
            "charge_id": "TEST-CHARGE-02",
            "anomaly_type": "duplicate_circuit_on_invoice",
            "severity": "critical",
            "description": "TEST-OLD-DESCRIPTION",
            "invoice_amount": "200.00",
            "expected_amount": "100.00",
            "delta_pct": "0.00",
            "detection_method": "rule",
            "cortex_reasoning": None,
            "status": "TEST_ACKNOWLEDGED",
        }
    )

    sut.handler(session, "TEST-INVOICE-001")

    findings = [
        row
        for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]
    assert len(findings) == 1
    assert findings[0]["anomaly_id"] == "TEST-RANDOM-ANOMALY-001"
    assert findings[0]["status"] == "TEST_ACKNOWLEDGED"
    assert findings[0]["description"] != "TEST-OLD-DESCRIPTION"
    assert any(
        "SELECT ANOMALY_ID FROM ANOMALIES WHERE INVOICE_ID = ?" in call["sql"].upper()
        for call in session.calls
    )
    assert not any(
        "SELECT ANOMALY_ID FROM ANOMALIES WHERE ANOMALY_ID = ?" in call["sql"].upper()
        for call in session.calls
    )


def test_legacy_duplicate_billing_replay_preserves_history_and_adds_new_finding() -> None:
    session = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "100.00"),
        ]
    )
    legacy_row = {
        "anomaly_id": "TEST-LEGACY-ANOMALY-001",
        "invoice_id": "TEST-INVOICE-001",
        "so_id": "TEST-SO-001",
        "contract_id": None,
        "charge_id": "TEST-CHARGE-02",
        "anomaly_type": "DUPLICATE_BILLING",
        "severity": "critical",
        "description": "TEST-LEGACY-DESCRIPTION",
        "invoice_amount": "100.00",
        "expected_amount": "100.00",
        "delta_pct": "0.00",
        "detection_method": "rule",
        "cortex_reasoning": None,
        "status": "TEST_ACKNOWLEDGED",
    }
    session.anomalies.append(legacy_row)

    sut.handler(session, "TEST-INVOICE-001")

    legacy_findings = [
        row
        for row in session.anomalies
        if row["anomaly_type"] == "DUPLICATE_BILLING"
    ]
    new_findings = [
        row
        for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]
    assert legacy_findings == [legacy_row]
    assert len(new_findings) == 1
    assert new_findings[0]["charge_id"] == "TEST-CHARGE-02"
    assert new_findings[0]["description"] != "TEST-LEGACY-DESCRIPTION"


def test_legacy_duplicate_billing_rows_remain_separate_across_replay_and_disappearance() -> None:
    session = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
            _synthetic_charge_row("TEST-CHARGE-03", "TEST-CIRCUIT-A", "300.00"),
        ]
    )
    legacy_rows = [
        {
            "anomaly_id": "TEST-LEGACY-ANOMALY-003",
            "invoice_id": "TEST-INVOICE-001",
            "so_id": "TEST-SO-001",
            "contract_id": None,
            "charge_id": "TEST-CHARGE-01",
            "anomaly_type": "DUPLICATE_BILLING",
            "severity": "critical",
            "description": "TEST-LEGACY-FIRST",
            "invoice_amount": "100.00",
            "expected_amount": "100.00",
            "delta_pct": "0.00",
            "detection_method": "rule",
            "cortex_reasoning": None,
            "status": "TEST_ACKNOWLEDGED",
        },
        {
            "anomaly_id": "TEST-LEGACY-ANOMALY-004",
            "invoice_id": "TEST-INVOICE-001",
            "so_id": "TEST-SO-001",
            "contract_id": None,
            "charge_id": "TEST-CHARGE-03",
            "anomaly_type": "DUPLICATE_BILLING",
            "severity": "critical",
            "description": "TEST-LEGACY-LATER",
            "invoice_amount": "300.00",
            "expected_amount": "100.00",
            "delta_pct": "200.00",
            "detection_method": "rule",
            "cortex_reasoning": None,
            "status": "TEST_ESCALATED",
        },
    ]
    session.anomalies.extend(legacy_rows)

    sut.handler(session, "TEST-INVOICE-001")

    assert [
        row for row in session.anomalies if row["anomaly_type"] == "DUPLICATE_BILLING"
    ] == legacy_rows
    assert len([
        row for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]) == 2

    sut.handler(session, "TEST-INVOICE-001")

    assert [
        row for row in session.anomalies if row["anomaly_type"] == "DUPLICATE_BILLING"
    ] == legacy_rows
    assert len([
        row for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]) == 2

    session.set_charges(
        [_synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00")]
    )
    sut.handler(session, "TEST-INVOICE-001")

    assert [
        row for row in session.anomalies if row["anomaly_type"] == "DUPLICATE_BILLING"
    ] == legacy_rows
    assert len([
        row for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]) == 2


def test_legacy_duplicate_billing_disappearance_retains_finding() -> None:
    session = _setup_stateful_synthetic_base_session(
        [_synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00")]
    )
    session.anomalies.append(
        {
            "anomaly_id": "TEST-LEGACY-ANOMALY-002",
            "invoice_id": "TEST-INVOICE-001",
            "so_id": "TEST-SO-LEGACY",
            "contract_id": None,
            "charge_id": "TEST-CHARGE-02",
            "anomaly_type": "DUPLICATE_BILLING",
            "severity": "critical",
            "description": "TEST-LEGACY-DESCRIPTION",
            "invoice_amount": "999.00",
            "expected_amount": "100.00",
            "delta_pct": "899.00",
            "detection_method": "rule",
            "cortex_reasoning": None,
            "status": "TEST_ACKNOWLEDGED",
        }
    )

    sut.handler(session, "TEST-INVOICE-001")

    findings = [
        row
        for row in session.anomalies
        if row["anomaly_id"] == "TEST-LEGACY-ANOMALY-002"
    ]
    assert len(findings) == 1
    assert findings[0]["anomaly_type"] == "DUPLICATE_BILLING"
    assert findings[0]["status"] == "TEST_ACKNOWLEDGED"
    assert findings[0]["description"] == "TEST-LEGACY-DESCRIPTION"


def test_duplicate_circuit_replay_and_disappearance_preserve_existing_finding() -> None:
    session = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")
    finding = next(
        row
        for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    )
    finding["status"] = "TEST_ACKNOWLEDGED"
    original_id = finding["anomaly_id"]

    session.set_charges(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "250.00"),
        ]
    )
    sut.handler(session, "TEST-INVOICE-001")

    findings = [
        row
        for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]
    assert len(findings) == 1
    assert findings[0]["anomaly_id"] == original_id
    assert findings[0]["status"] == "TEST_ACKNOWLEDGED"
    assert "charge_amounts=[$100.00, $250.00]" in findings[0]["description"]

    session.set_charges(
        [_synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00")]
    )
    sut.handler(session, "TEST-INVOICE-001")

    findings = [
        row
        for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]
    assert len(findings) == 1
    assert findings[0]["anomaly_id"] == original_id
    assert findings[0]["status"] == "TEST_ACKNOWLEDGED"
    assert "charge_amounts=[$100.00, $250.00]" in findings[0]["description"]


def test_non_charge_findings_sharing_so_do_not_collide() -> None:
    session = _setup_stateful_synthetic_base_session(
        [_synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-BILLED", "100.00")]
    )
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {
                "SERVICE_SEQUENCE": 1,
                "SO_ID": "TEST-SO-SHARED",
                "PRODUCT_TYPE": "TEST-DIA-A",
                "MRC": "900.00",
                "RAW_ADDRESS": "TEST-ADDRESS-A",
                "BANDWIDTH_MBPS": 500,
            },
            {
                "SERVICE_SEQUENCE": 2,
                "SO_ID": "TEST-SO-SHARED",
                "PRODUCT_TYPE": "TEST-DIA-B",
                "MRC": "950.00",
                "RAW_ADDRESS": "TEST-ADDRESS-B",
                "BANDWIDTH_MBPS": 600,
            },
        ],
    )
    session.on(
        "WHERE VENDOR",
        [
            {
                "CIRCUIT_ID": "TEST-CIRCUIT-A",
                "A_LOCATION_ADDRESS": "TEST-ADDRESS-A",
                "MRC": "900.00",
                "SERVICE_SUMMARY": "TEST-DIA-A",
                "STATUS": "Active",
                "SERVICE_SPEED_MBPS": 500,
            },
            {
                "CIRCUIT_ID": "TEST-CIRCUIT-B",
                "A_LOCATION_ADDRESS": "TEST-ADDRESS-B",
                "MRC": "950.00",
                "SERVICE_SUMMARY": "TEST-DIA-B",
                "STATUS": "Active",
                "SERVICE_SPEED_MBPS": 600,
            },
        ],
    )

    sut.handler(session, "TEST-INVOICE-001")

    findings = _persisted_anomalies(session, "MISSING_CONTRACTED_CHARGE")
    assert len(findings) == 2
    assert len({finding["params"][0] for finding in findings}) == 2


def test_legacy_duplicate_with_candidate_id_is_not_reclassified() -> None:
    baseline = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )
    sut.handler(baseline, "TEST-INVOICE-001")
    candidate_id = next(
        row["anomaly_id"]
        for row in baseline.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    )

    session = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )
    legacy_row = {
        "anomaly_id": candidate_id,
        "invoice_id": "TEST-INVOICE-001",
        "so_id": "TEST-SO-LEGACY",
        "contract_id": None,
        "charge_id": "TEST-CHARGE-99",
        "anomaly_type": "DUPLICATE_BILLING",
        "severity": "critical",
        "description": "TEST-LEGACY-COLLISION",
        "invoice_amount": "999.00",
        "expected_amount": "100.00",
        "delta_pct": "899.00",
        "detection_method": "rule",
        "cortex_reasoning": None,
        "status": "TEST_ACKNOWLEDGED",
    }
    legacy_before = dict(legacy_row)
    session.anomalies.append(legacy_row)

    sut.handler(session, "TEST-INVOICE-001")

    assert legacy_row == legacy_before
    new_findings = [
        row
        for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]
    assert len(new_findings) == 1
    assert new_findings[0]["anomaly_id"] != candidate_id
    new_id = new_findings[0]["anomaly_id"]

    sut.handler(session, "TEST-INVOICE-001")

    assert legacy_row == legacy_before
    new_findings = [
        row
        for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]
    assert len(new_findings) == 1
    assert new_findings[0]["anomaly_id"] == new_id


def test_unrelated_anomaly_with_candidate_id_is_not_reclassified() -> None:
    baseline = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )
    sut.handler(baseline, "TEST-INVOICE-001")
    candidate_id = next(
        row["anomaly_id"]
        for row in baseline.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    )

    session = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )
    unrelated_row = {
        "anomaly_id": candidate_id,
        "invoice_id": "TEST-INVOICE-OTHER",
        "so_id": "TEST-SO-OTHER",
        "contract_id": None,
        "charge_id": "TEST-CHARGE-98",
        "anomaly_type": "PRICE_VARIANCE",
        "severity": "high",
        "description": "TEST-UNRELATED-COLLISION",
        "invoice_amount": "999.00",
        "expected_amount": "100.00",
        "delta_pct": "899.00",
        "detection_method": "rule",
        "cortex_reasoning": None,
        "status": "TEST_REVIEWED",
    }
    unrelated_before = dict(unrelated_row)
    session.anomalies.append(unrelated_row)

    sut.handler(session, "TEST-INVOICE-001")

    assert unrelated_row == unrelated_before
    new_findings = [
        row
        for row in session.anomalies
        if row["anomaly_type"] == "duplicate_circuit_on_invoice"
    ]
    assert len(new_findings) == 1
    assert new_findings[0]["anomaly_id"] != candidate_id


def test_duplicate_persistence_does_not_use_unsupported_explicit_transaction_sql() -> None:
    session = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")

    assert any(
        "SET UPDATED_AT = CURRENT_TIMESTAMP()" in call["sql"].upper()
        and "WHERE INVOICE_ID = ?" in call["sql"].upper()
        and call["params"] == ["TEST-INVOICE-001"]
        for call in session.calls
    )
    assert not any(
        call["sql"].strip().upper() in {"BEGIN", "COMMIT", "ROLLBACK"}
        for call in session.calls
    )


def test_refresh_purge_excludes_duplicate_findings() -> None:
    session = _setup_stateful_synthetic_base_session(
        [
            _synthetic_charge_row("TEST-CHARGE-01", "TEST-CIRCUIT-A", "100.00"),
            _synthetic_charge_row("TEST-CHARGE-02", "TEST-CIRCUIT-A", "200.00"),
        ]
    )

    sut.handler(session, "TEST-INVOICE-001")

    purge_calls = [
        call
        for call in session.calls
        if "DELETE FROM ANOMALIES" in call["sql"].upper()
    ]
    assert len(purge_calls) == 1
    purge_sql = purge_calls[0]["sql"].upper()
    assert "UPPER(COALESCE(ANOMALY_TYPE, '')) NOT IN" in purge_sql
    assert "'DUPLICATE_CIRCUIT_ON_INVOICE'" in purge_sql
    assert "'DUPLICATE_BILLING'" in purge_sql


def test_incorrect_mapping_category_mismatch() -> None:
    charges = [_charge_row(description="Dedicated Internet Access 1Gbps")]
    session = _setup_base_session(charges)
    session.on(
        "SELECT SERVICE_CATEGORY, STATUS FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [{"SERVICE_CATEGORY": "Ethernet", "STATUS": "Active"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "INCORRECT_MAPPING" in result["by_type"]


def test_incorrect_mapping_picks_invoice_month_inventory_row_not_prior_month() -> None:
    charges = [_charge_row(
        description="Dedicated Internet Access 1Gbps",
        billing_period_start="2024-01-01",
        billing_period_end="2024-01-31",
    )]
    session = _setup_sof_session(charges)
    invoice_row = _invoice_extract_row()
    invoice_row[0]["INVOICE_DATE"] = "2024-03-15"
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", invoice_row)

    snapshots = {
        "2024-01-01": {"SERVICE_CATEGORY": "Internet", "STATUS": "Active"},
        "2024-03-01": {"SERVICE_CATEGORY": "Ethernet", "STATUS": "Active"},
    }

    def _by_month(_query: str, params: list[Any]) -> list[dict[str, Any]]:
        target = str(params[1])[:10] if len(params) >= 2 else ""
        row = snapshots.get(target)
        return [row] if row else []

    session.on(
        "SELECT SERVICE_CATEGORY, STATUS FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        _by_month,
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "INCORRECT_MAPPING" in result["by_type"], (
        "March invoice + March-inventory Ethernet must trip mapping vs. DIA description"
    )
    ic_calls = [
        c for c in session.calls
        if "SELECT SERVICE_CATEGORY, STATUS FROM VENDOR_INVENTORY.SERVICE_INVENTORY" in c["sql"]
    ]
    assert ic_calls, "expected SERVICE_CATEGORY inventory lookup to be issued"
    assert str(ic_calls[0]["params"][1]).startswith("2024-03"), (
        "invoice-month snapshot must be bound to SERVICE_CATEGORY lookup, "
        f"got {ic_calls[0]['params']}"
    )


def test_missing_invoice_date_skips_snapshot_rules_and_llm_review(monkeypatch: Any) -> None:
    charges = [
        _charge_row(
            invoiced="1500.00",
            contracted="1325.00",
            delta_pct="13.21",
            match_status="matched",
            description="1Gbps DIA",
            billing_period_start="2024-02-01",
            billing_period_end="2024-02-29",
        )
    ]
    session = _setup_base_session(charges)
    invoice_row = _invoice_extract_row()
    invoice_row[0]["INVOICE_DATE"] = None
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", invoice_row)
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [{"CIRCUIT_ID": "900212-INET-AFN", "MRC": "1325.00",
          "SNAPSHOT_DATE": "2024-02-15", "STATUS": "Active",
          "SERVICE_CATEGORY": "Ethernet"}],
    )
    excerpt_calls: list[dict[str, Any]] = []

    def _capture_excerpt(*_args: Any, **kwargs: Any) -> str:
        excerpt_calls.append(kwargs)
        return "excerpt"

    monkeypatch.setattr(sut, "_fetch_inventory_excerpt", _capture_excerpt)

    result = json.loads(sut.handler(session, "INV-001"))

    ts_calls = [c for c in session.calls if "AS TS" in c["sql"]]
    assert not ts_calls, "AS TS must not be evaluated when invoice_date is absent"

    by_type = result.get("by_type", {})
    snapshot_scoped = {
        "PRICE_VARIANCE_SOF", "DISCONNECTED_BILLING", "MISSING_BILLING",
        "INCORRECT_MAPPING", "UNCONTRACTED_SERVICE", "MISSING_CONTRACTED_CHARGE",
    }
    assert snapshot_scoped.isdisjoint(by_type), (
        f"snapshot-scoped rules must skip when invoice_date is absent; got {by_type!r}"
    )

    assert not excerpt_calls, (
        "LLM inventory excerpt must not be fetched when invoice_date is absent"
    )
    llm_inserts = [
        call for call in session.calls
        if len(call.get("params", [])) > 11 and call["params"][11] == sut._DETECTION_LLM
    ]
    assert not llm_inserts, (
        "no LLM anomalies must be inserted when invoice_date is absent"
    )


def test_unknown_credit_for_negative_amount() -> None:
    charges = [_charge_row(invoiced="-250.00", description="Misc fee reversal XYZ")]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNKNOWN_CREDIT" in result["by_type"]


def test_no_unknown_credit_for_known_keywords() -> None:
    charges = [_charge_row(invoiced="-250.00", description="USAC E-Rate credit applied")]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNKNOWN_CREDIT" not in result.get("by_type", {})


def test_no_unknown_credit_for_positive_amount() -> None:
    charges = [_charge_row(invoiced="1325.00")]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNKNOWN_CREDIT" not in result.get("by_type", {})


def test_known_negative_reversal_credit_is_not_active_mrc_or_duplicate() -> None:
    charges = [
        _charge_row(
            charge_id="CHG-SERVICE",
            circuit_id="CIRCUIT-1",
            invoiced="100.00",
            contracted="100.00",
            delta_pct="0.00",
        ),
        _charge_row(
            charge_id="CHG-CREDIT",
            circuit_id="CIRCUIT-1",
            invoiced="-100.00",
            contracted="100.00",
            delta_pct="-200.00",
            description="USAC reversal credit",
        ),
    ]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE" not in result.get("by_type", {})
    assert "duplicate_circuit_on_invoice" not in result.get("by_type", {})
    assert "UNKNOWN_CREDIT" not in result.get("by_type", {})
    assert result["finance_summary"]["line_items_analyzed"] == 0


def test_detector_nets_reversal_credit_before_price_variance() -> None:
    charges = [
        _charge_row(
            charge_id="CHG-SERVICE",
            circuit_id="CIRCUIT-1",
            invoiced="200.00",
            contracted="150.00",
            delta_pct="33.33",
            billing_period_start="2025-10-01",
            billing_period_end="2025-10-31",
        ),
        _charge_row(
            charge_id="CHG-CREDIT",
            circuit_id="CIRCUIT-1",
            invoiced="-50.00",
            contracted="150.00",
            delta_pct="-133.33",
            description="USAC reversal credit",
            billing_period_start="2025-10-15",
            billing_period_end="2025-10-31",
        ),
    ]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE" not in result.get("by_type", {})
    assert "duplicate_circuit_on_invoice" not in result.get("by_type", {})


def test_invoice_status_pass_when_no_anomalies() -> None:
    charges = [_charge_row(delta_pct="0.00")]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["invoice_status"] == "PASS"


def test_invoice_status_fail_on_critical_anomaly() -> None:
    charges = [_charge_row(invoiced="3000.00", contracted="1325.00", delta_pct="126.42")]
    session = _setup_base_session(charges)

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["invoice_status"] == "FAIL"


def test_extract_category() -> None:
    assert sut._extract_category_from_description("1Gbps DIA Service") == "Internet"
    assert sut._extract_category_from_description("EVPL 100Mbps Node") == "Ethernet"
    assert sut._extract_category_from_description("Dark Fiber link") == "Dark Fiber"
    assert sut._extract_category_from_description("Something else") is None
    assert sut._extract_category_from_description(None) is None


def test_insert_anomaly_uses_safe_cast_guardrails() -> None:
    """Ensure anomaly persistence contains safe numeric and JSON casts."""
    import inspect
    source = inspect.getsource(sut._insert_anomaly)
    assert "TRY_TO_DECIMAL" in source, (
        "_insert_anomaly must use TRY_TO_DECIMAL for numeric fields"
    )
    assert "TRY_PARSE_JSON" in source, (
        "_insert_anomaly must use TRY_PARSE_JSON for cortex_reasoning"
    )


def test_v1_0_61_migration_matches_standalone_procedure_body() -> None:
    source_path = Path(__file__).resolve().parents[1] / "procedures" / "sp_detect_anomalies.py"
    migration_path = (
        Path(__file__).resolve().parents[2]
        / "migrations"
        / "V1.0.61__adr_governance_confidence_and_four_way_rules.sql"
    )

    source = source_path.read_text(encoding="utf-8").rstrip()
    migration = migration_path.read_text(encoding="utf-8")

    assert "CREATE OR REPLACE PROCEDURE sp_detect_anomalies(invoice_id VARCHAR)" in migration
    assert "HANDLER = 'handler'" in migration
    assert "EXECUTE AS CALLER" in migration
    assert "RETURNS VARCHAR" in migration

    migration_body = migration.split("AS\n$$", 1)[1].rsplit("\n$$;", 1)[0]

    assert migration_body == source
    assert "session.sql(\"BEGIN\")" not in migration
    assert "session.sql(\"COMMIT\")" not in migration
    assert "session.sql(\"ROLLBACK\")" not in migration
    assert (
        "GRANT USAGE ON PROCEDURE sp_detect_anomalies(VARCHAR) TO ROLE {{ etl_role }};"
        in migration
    )


def test_uncontracted_service_flags_inventory_without_sof() -> None:
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St", "MRC": "1000.00", "PRODUCT_TYPE": "DIA"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900212-INET-AFN", "A_LOCATION_ADDRESS": "456 Oak Ave",
             "MRC": "800.00", "SERVICE_SUMMARY": "100Mbps DIA", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 100.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" in result["by_type"]


def test_no_uncontracted_service_when_sof_matches() -> None:
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St", "MRC": "1325.00", "PRODUCT_TYPE": "DIA"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900212-INET-AFN", "A_LOCATION_ADDRESS": "123 Main St",
             "MRC": "1325.00", "SERVICE_SUMMARY": "1Gbps DIA", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 1000.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" not in result.get("by_type", {})


def test_uncontracted_service_deduplicates_inventory_snapshots() -> None:
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St", "MRC": "1000.00", "PRODUCT_TYPE": "DIA"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "999999-INET-AFN", "A_LOCATION_ADDRESS": "456 Oak Ave",
             "MRC": "800.00", "SERVICE_SUMMARY": "100Mbps DIA", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 100.0, "SNAPSHOT_DATE": "2025-12-01"},
            {"CIRCUIT_ID": "999999-INET-AFN", "A_LOCATION_ADDRESS": "456 Oak Ave",
             "MRC": "800.00", "SERVICE_SUMMARY": "100Mbps DIA", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 100.0, "SNAPSHOT_DATE": "2026-01-01"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["by_type"]["UNCONTRACTED_SERVICE"] == 1


def test_missing_contracted_charge_flags_unbilled_sof_service() -> None:
    charges = [_charge_row(circuit_id="900212-INET-AFN")]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"SERVICE_SEQUENCE": 1, "SO_ID": "SO-200", "PRODUCT_TYPE": "DIA",
          "MRC": "900.00", "RAW_ADDRESS": "789 Elm Dr", "BANDWIDTH_MBPS": 500}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "999999-INET-AFN", "A_LOCATION_ADDRESS": "789 Elm Dr",
             "MRC": "900.00", "SERVICE_SUMMARY": "500Mbps DIA", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 500.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "MISSING_CONTRACTED_CHARGE" in result["by_type"]
    findings = _persisted_anomalies(session, "MISSING_CONTRACTED_CHARGE")
    assert any("in inventory but not billed" in f["params"][7] for f in findings)


def test_missing_contracted_charge_flags_sof_with_no_inventory_match() -> None:
    charges = [_charge_row(circuit_id="900808-ENET-AFN")]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {
                "SERVICE_SEQUENCE": 1,
                "SO_ID": "SO-STALE",
                "PRODUCT_TYPE": "Dedicated Internet Access",
                "MRC": "22100.00",
                "RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
                "BANDWIDTH_MBPS": 10000,
            }
        ],
    )
    session.on("WHERE VENDOR", [])

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["by_type"].get("MISSING_CONTRACTED_CHARGE") == 1
    findings = _persisted_anomalies(session, "MISSING_CONTRACTED_CHARGE")
    assert "no inventory match after address normalization" in findings[0]["params"][7]


def test_missing_contracted_charge_flags_when_normalization_still_unmatched() -> None:
    charges = [_charge_row(circuit_id="111111-INET-AFN")]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"SERVICE_SEQUENCE": 3, "SO_ID": "SO-777", "PRODUCT_TYPE": "DIA",
          "MRC": "1500.00",
          "RAW_ADDRESS": "500 Nowhere Blvd, Ghost Town, CA 90000",
          "BANDWIDTH_MBPS": 1000}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "222222-INET-AFN",
             "A_LOCATION_ADDRESS": "999 Elsewhere Ave, Other City, CA 91111",
             "MRC": "1500.00", "SERVICE_SUMMARY": "1Gbps DIA",
             "STATUS": "Active", "SNAPSHOT_DATE": "2026-03-01"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "MISSING_CONTRACTED_CHARGE" in result["by_type"]
    findings = _persisted_anomalies(session, "MISSING_CONTRACTED_CHARGE")
    assert "no inventory match after address normalization" in findings[0]["params"][7]


class TestParseAddressComponents:
    """Unit tests for the address component parser."""

    def test_basic_address(self) -> None:
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "310 W Market St, LL1 Floor, Harborview, CA 90132"
        )
        assert house == "310"
        assert city == "harborview"
        assert zipcode == "90132"
        assert dirs == {"W"}

    def test_no_directional(self) -> None:
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "310 Market St, LL1 Floor, Harborview, CA 90132"
        )
        assert house == "310"
        assert city == "harborview"
        assert zipcode == "90132"
        assert dirs == set()

    def test_case_insensitive(self) -> None:
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "310 w market st, LL1 Floor, harborview, CA 90132"
        )
        assert house == "310"
        assert city == "harborview"
        assert zipcode == "90132"
        assert dirs == {"W"}

    def test_commaless_address(self) -> None:
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "310 Market St LL1 Floor Harborview CA 90132"
        )
        assert house == "310"
        assert city == ""
        assert zipcode == "90132"
        assert dirs == set()

    def test_empty_string(self) -> None:
        house, city, zipcode, dirs, _ = sut._parse_address_components("")
        assert house == ""
        assert city == ""
        assert zipcode == ""
        assert dirs == set()

    def test_suite_number_before_city(self) -> None:
        """When a suite/floor number appears as the 3rd comma field, skip to 4th."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "18425 Ridgeway Blvd, 1st Floor, 715, Oakridge, CA 90356"
        )
        assert house == "18425"
        assert city == "oakridge"
        assert zipcode == "90356"

    def test_five_digit_house_number_matching_zip(self) -> None:
        """A real trailing ZIP is kept even when it equals a 5-digit house number."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "90132 Main St, Harborview, CA 90132"
        )
        assert house == "90132"
        assert city == "harborview"
        assert zipcode == "90132"

    def test_comma_separated_state_field(self) -> None:
        """'street, City, ST, ZIP' -- the bare state field is skipped, not read as city."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "123 Main St, Harborview, CA, 90132"
        )
        assert house == "123"
        assert city == "harborview"
        assert zipcode == "90132"

    def test_zip_with_trailing_text(self) -> None:
        """ZIP is extracted even when trailing text follows it (e.g. a parenthetical)."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "300 West Carrier Exchange Street St W, 6th Floor, 6th floor MetroIX, "
            "Bayview, CA 90217 (300 West Carrier Exchange Street, ,  )"
        )
        assert house == "300"
        assert city == "bayview"
        assert zipcode == "90217"

    def test_zip_prefers_state_pair_over_trailing_digits(self) -> None:
        """State+ZIP is preferred even when later text contains other 5-digit numbers."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "310 W Market St, Harborview, CA 90132 (ref 55555)"
        )
        assert house == "310"
        assert zipcode == "90132"

    def test_leading_whitespace_number_not_treated_as_zip(self) -> None:
        """Leading spaces before a lone house number must not yield a spurious ZIP."""
        house, city, zipcode, dirs, _ = sut._parse_address_components("  90132")
        assert house == "90132"
        assert zipcode == ""

    def test_expanded_directional(self) -> None:
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "310 West Market St, LL1 Floor, Harborview, CA 90132"
        )
        assert dirs == {"W"}
        assert zipcode == "90132"

    def test_multiple_directionals(self) -> None:
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "100 NW Oak Ave, 1st Floor, Portland, OR 97201"
        )
        assert "NW" in dirs
        assert zipcode == "97201"

    def test_floor_descriptor_with_text_skipped(self) -> None:
        """'6th floor MetroIX' is a floor descriptor, not a city -- skip to next field."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "300 West Carrier Exchange Street St W, 6th Floor, 6th floor MetroIX, Bayview, CA 90217"
        )
        assert house == "300"
        assert city == "bayview"
        assert zipcode == "90217"
        assert dirs == {"W"}

    def test_no_floor_field_city_at_index_1(self) -> None:
        """'street, City, ST ZIP' format (no floor) -- city is at index 1, not 2."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "310 W Market St, Harborview, CA 90132"
        )
        assert house == "310"
        assert city == "harborview"
        assert zipcode == "90132"
        assert dirs == {"W"}

    def test_no_floor_field_no_directional(self) -> None:
        """'street, City, ST ZIP' format without a directional."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "1835 Sunridge Dr, Riverdale, CA 90210"
        )
        assert house == "1835"
        assert city == "riverdale"
        assert zipcode == "90210"
        assert dirs == set()

    def test_state_outside_partial_list(self) -> None:
        """Any 2-letter state code + zip is recognized (e.g. Alabama, not in old list)."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "123 Main St, Birmingham, AL 35203"
        )
        assert house == "123"
        assert city == "birmingham"
        assert zipcode == "35203"

    def test_state_hawaii_merged_city_field(self) -> None:
        """State+zip is stripped from a merged city field for any state (e.g. Hawaii)."""
        house, city, zipcode, dirs, _ = sut._parse_address_components(
            "456 King St, Honolulu HI 96813"
        )
        assert house == "456"
        assert zipcode == "96813"

    def test_descriptor_telco_room_skipped_for_city(self) -> None:
        """Free-text descriptor 'Telco room' between floor and city is not the city."""
        _, city, zipcode, _, _ = sut._parse_address_components(
            "250 E Oakview Ave, 1st Floor, Telco room, Midvale, CA 90502"
        )
        assert city == "midvale"
        assert zipcode == "90502"

    def test_descriptor_mpoe_skipped_for_city(self) -> None:
        """Free-text descriptor 'MPOE' between floor and city is not the city."""
        _, city, zipcode, _, _ = sut._parse_address_components(
            "5100 Timberline Cir, 1st Floor, MPOE, Bayview, CA 90256"
        )
        assert city == "bayview"
        assert zipcode == "90256"

    def test_descriptor_building_f_skipped_for_city(self) -> None:
        """Free-text descriptor 'Building F' between floor and city is not the city."""
        _, city, zipcode, _, _ = sut._parse_address_components(
            "1452 Summit Pkwy, 2nd Floor, Building F, Crestview, CA 90606"
        )
        assert city == "crestview"
        assert zipcode == "90606"

    def test_descriptor_one_and_two_skipped_for_city(self) -> None:
        """Free-text descriptor '1 and 2' between floor and city is not the city."""
        _, city, zipcode, _, _ = sut._parse_address_components(
            "24321 Paseo De La Sierra, 1st Floor, 1 and 2, Canyon Hills, CA 90653"
        )
        assert city == "canyon hills"
        assert zipcode == "90653"

    def test_descriptor_bare_letter_skipped_for_city(self) -> None:
        """Free-text descriptor 'F' between floor and city is not the city."""
        _, city, zipcode, _, _ = sut._parse_address_components(
            "12602 Highridge Rd, 1st Floor, F, Mesa Verde, CA 90392"
        )
        assert city == "mesa verde"
        assert zipcode == "90392"

    def test_descriptor_alnum_unit_skipped_for_city(self) -> None:
        """Free-text descriptor '610E' between floor and city is not the city."""
        _, city, zipcode, _, _ = sut._parse_address_components(
            "8631 W Cypress St, 1st Floor, 610E, Bayview, CA 90248"
        )
        assert city == "bayview"
        assert zipcode == "90248"

    def test_descriptor_multi_floor_with_leading_building_skipped_for_city(self) -> None:
        """'6th & 7th floors' descriptor with a leading building segment is not the city."""
        _, city, zipcode, _, _ = sut._parse_address_components(
            "MetroIX Hub1 Bayview Carrier Exchange, 300 W Carrier Exchange Street, "
            "6th & 7th floors, Bayview, CA 90217"
        )
        assert city == "bayview"
        assert zipcode == "90217"

    def test_known_good_san_pedro_ll1_floor(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "310 W Market St, LL1 Floor, Harborview, CA 90132"
        )
        assert city == "harborview"

    def test_known_good_apple_valley_highway(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "18300 Us Highway 42 Hwy, 1st Floor, Pinecrest, CA 92399"
        )
        assert city == "pinecrest"

    def test_known_good_apple_valley_route(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "18300 Sr-42, 1st Floor, Pinecrest, CA 92399"
        )
        assert city == "pinecrest"

    def test_known_good_riverdale_with_floor(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "1835 Sun Ridge Dr, 1st Floor, Riverdale, CA 90210"
        )
        assert city == "riverdale"

    def test_known_good_clearwater_with_unit(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "17315 Meadowbrook Rd, 1st Floor, 101, Clearwater, CA 90799"
        )
        assert city == "clearwater"

    def test_known_good_clearwater_without_unit(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "17315 Meadowbrook Rd, 1st Floor, Clearwater, CA 90799"
        )
        assert city == "clearwater"

    def test_known_good_oakridge_with_unit(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "18133 Valleyview Blvd, 2nd Floor, 200, Oakridge, CA 90356"
        )
        assert city == "oakridge"

    def test_known_good_westfield_with_unit(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "200 W Civic Center Promenade, 1st Floor, 101, Westfield, CA 90805"
        )
        assert city == "westfield"

    def test_known_good_silverlake_with_unit(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "725 W Creekview Ave, 1st Floor, 260, Silverlake, CA 90868"
        )
        assert city == "silverlake"

    def test_known_good_san_pedro_comma_separated_state(self) -> None:
        _, city, _, _, _ = sut._parse_address_components(
            "310 Market St,LL1 Floor,Harborview,CA,90132"
        )
        assert city == "harborview"


class TestAddressesMatchFallback:

    def test_identical_addresses_match(self) -> None:
        assert sut._addresses_match_fallback(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
        )

    def test_missing_directional_matches(self) -> None:
        assert sut._addresses_match_fallback(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 Market St, LL1 Floor, Harborview, CA 90132",
        )

    def test_different_streets_same_house_city_zip_blocked(self) -> None:
        assert not sut._addresses_match_fallback(
            "101 E Medical Plaza Dr, 1st Floor, Riverdale, CA 90210",
            "101 Oakview Rd, 1st Floor, Riverdale, CA 90210",
        )

    def test_route_number_fallback_allows_highway_variants(self) -> None:
        assert sut._addresses_match_fallback(
            "18300 Us Highway 42 Hwy, 1st Floor, Pinecrest, CA 92399",
            "18300 Sr-42, 1st Floor, Pinecrest, CA 92399",
        )

    def test_ordinal_streets_without_route_indicator_blocked(self) -> None:
        assert not sut._addresses_match_fallback(
            "310 Market St, LL1 Floor, Harborview, CA 90132",
            "310 Market Ave, LL1 Floor, Harborview, CA 90132",
        )

    def test_concatenated_street_names_match(self) -> None:
        assert sut._addresses_match_fallback(
            "1835 Sunridge Dr, 1st Floor, Riverdale, CA 90210",
            "1835 Sun Ridge Dr, 1st Floor, Riverdale, CA 90210",
        )

    def test_conflicting_directional_blocks(self) -> None:
        """Block conflicting directional: 1300 W 7th != 1300 E 7th."""
        assert not sut._addresses_match_fallback(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 E Market St, LL1 Floor, Harborview, CA 90132",
        )

    def test_different_house_numbers_no_match(self) -> None:
        assert not sut._addresses_match_fallback(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "311 W Market St, LL1 Floor, Harborview, CA 90132",
        )

    def test_different_cities_no_match(self) -> None:
        assert not sut._addresses_match_fallback(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 W Market St, LL1 Floor, Portside, CA 90102",
        )

    def test_comma_spacing_differences(self) -> None:
        """Comma vs no-space-after-comma should still match."""
        assert sut._addresses_match_fallback(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 Market St,LL1 Floor,Harborview,CA,90132",
        )

    def test_compound_word_same_house_and_city(self) -> None:
        """Sunridge vs Sun Ridge: same house# + city -> match."""
        assert sut._addresses_match_fallback(
            "1835 Sunridge Dr, 1st Floor, Riverdale, CA 90210",
            "1835 Sun Ridge Dr, 1st Floor, Riverdale, CA 90210",
        )

    def test_different_road_name_same_house_and_city(self) -> None:
        """Us Highway 18 Hwy vs Ca-18: same house# + city -> match."""
        assert sut._addresses_match_fallback(
            "18300 Us Highway 42 Hwy, 1st Floor, Pinecrest, CA 92399",
            "18300 Sr-42, 1st Floor, Pinecrest, CA 92399",
        )

    def test_empty_address_no_match(self) -> None:
        assert not sut._addresses_match_fallback("", "310 Market St, LL1 Floor, Harborview, CA 90132")
        assert not sut._addresses_match_fallback("310 Market St, LL1 Floor, Harborview, CA 90132", "")

    def test_no_house_number_no_match(self) -> None:
        assert not sut._addresses_match_fallback(
            "Main St, 1st Floor, Anytown, CA 90000",
            "Main St, 1st Floor, Anytown, CA 90000",
        )

    def test_conflicting_zipcode_blocks(self) -> None:
        """Block match when zipcodes differ -- likely different locations."""
        assert not sut._addresses_match_fallback(
            "310 W Market St, 1st Floor, Harborview, CA 90132",
            "310 W Market St, 1st Floor, Harborview, CA 90131",
        )

    def test_missing_zipcode_one_side_tolerates(self) -> None:
        """Tolerate when one side has no zipcode (e.g. incomplete data)."""
        assert sut._addresses_match_fallback(
            "310 W Market St, 1st Floor, Harborview, CA 90132",
            "310 W Market St, 1st Floor, Harborview",
        )

    def test_floor_descriptor_skipped_for_city_extraction(self) -> None:
        """SOF has '6th floor MetroIX' as a comma field -- should skip to 'Bayview'."""
        assert sut._addresses_match_fallback(
            "300 West Carrier Exchange Street St W, 6th Floor, 6th floor MetroIX, Bayview, CA 90217",
            "300 West Carrier Exchange Street St W,6th Floor,Bayview,CA,90217",
        )

    def test_no_floor_field_matches_floor_field(self) -> None:
        """'street, City, ST ZIP' (no floor) matches 'street, floor, City, ST ZIP'."""
        assert sut._addresses_match_fallback(
            "310 W Market St, Harborview, CA 90132",
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
        )

    def test_real_world_sof_inventory_invoice_triples_match(self) -> None:
        """Real SOF / inventory / invoice address triples must match pairwise."""
        triples = [
            ("310 W Market St, LL1 Floor, Harborview, CA 90132",
             "310 Market St, LL1 Floor, Harborview, CA 90132",
             "310 Market St,LL1 Floor,Harborview,CA,90132"),
            ("18300 Us Highway 42 Hwy, 1st Floor, Pinecrest, CA 92399",
             "18300 Sr-42, 1st Floor, Pinecrest, CA 92399",
             "18300 Sr-42,1st Floor,Pinecrest,CA,92399"),
            ("1835 Sunridge Dr, 1st Floor, Riverdale, CA 90210",
             "1835 Sun Ridge Dr, 1st Floor, Riverdale, CA 90210",
             "1835 Sun Ridge Dr,1st Floor,Riverdale,CA,90210"),
            ("17315 Meadowbrook Rd, 1st Floor, 101, Clearwater, CA 90799",
             "17315 Meadowbrook Rd, 1st Floor, 101, Clearwater, CA 90799",
             "17315 Meadowbrook Rd,1st Floor 101,Clearwater,CA,90799"),
            ("18133 Valleyview Blvd, 2nd Floor, 200, Oakridge, CA 90356",
             "18133 Valleyview Blvd, 2nd Floor, 200, Oakridge, CA 90356",
             "18133 Valleyview Blvd,2nd Floor 200,Oakridge,CA,90356"),
            ("200 W Civic Center Promenade, 1st Floor, 101, Westfield, CA 90805",
             "200 W Civic Center Promenade, 1st Floor, 101, Westfield, CA 90805",
             "200 W Civic Center Promenade,1st Floor 101,Westfield,CA,90805"),
            ("300 West Carrier Exchange Street St W, 6th Floor, 6th floor MetroIX, Bayview, CA 90217",
             "300 West Carrier Exchange Street St W, 6th Floor, 6th floor MetroIX, "
             "Bayview, CA 90217 (300 West Carrier Exchange Street, ,  )",
             "300 West Carrier Exchange Street St W,6th Floor,Bayview,CA,90217"),
            ("725 W Creekview Ave, 1st Floor, 260, Silverlake, CA 90868",
             "725 W Creekview Ave, 1st Floor, 260, Silverlake, CA 90868",
             "725 W Creekview Ave,1st Floor 260,Silverlake,CA,90868"),
        ]
        for sof, inventory, invoice in triples:
            assert sut._addresses_match_fallback(sof, inventory), (sof, inventory)
            assert sut._addresses_match_fallback(sof, invoice), (sof, invoice)
            assert sut._addresses_match_fallback(inventory, invoice), (inventory, invoice)


class TestAddressesMatchCommaless:
    def test_commaless_second_side_matches_comma_first(self) -> None:
        assert sut._addresses_match_commaless(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 Market St LL1 Floor Harborview CA 90132",
        )

    def test_commaless_first_side_matches_comma_second(self) -> None:
        assert sut._addresses_match_commaless(
            "310 Market St LL1 Floor Harborview CA 90132",
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
        )

    def test_city_with_period_matches(self) -> None:
        assert sut._addresses_match_commaless(
            "123 Main St, St. Louis, MO 63101",
            "123 Main St St. Louis MO 63101",
        )

    def test_both_commaless_identical_match(self) -> None:
        assert sut._addresses_match_commaless(
            "310 Market St Harborview CA 90132",
            "310 Market St Harborview CA 90132",
        )

    def test_both_sides_have_city_defers_to_existing_matcher(self) -> None:
        assert not sut._addresses_match_commaless(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 Market St, LL1 Floor, Harborview, CA 90132",
        )

    def test_different_city_blocked(self) -> None:
        assert not sut._addresses_match_commaless(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 Market St LL1 Floor Portside CA 90132",
        )

    def test_different_house_number_blocked(self) -> None:
        assert not sut._addresses_match_commaless(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "311 Market St LL1 Floor Harborview CA 90132",
        )

    def test_conflicting_directional_blocked(self) -> None:
        assert not sut._addresses_match_commaless(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 E Market St LL1 Floor Harborview CA 90132",
        )

    def test_missing_directional_tolerated(self) -> None:
        assert sut._addresses_match_commaless(
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
            "310 Market St LL1 Floor Harborview CA 90132",
        )

    def test_both_commaless_conflicting_zip_blocked(self) -> None:
        assert not sut._addresses_match_commaless(
            "310 Market St Harborview CA 90132",
            "310 Market St Harborview CA 90131",
        )

    def test_both_commaless_missing_zip_blocked(self) -> None:
        assert not sut._addresses_match_commaless(
            "310 Market St Harborview",
            "310 Market St Harborview",
        )

    def test_empty_addresses_no_match(self) -> None:
        assert not sut._addresses_match_commaless("", "310 Market St Harborview CA 90132")
        assert not sut._addresses_match_commaless("310 Market St Harborview CA 90132", "")

    def test_no_house_number_no_match(self) -> None:
        assert not sut._addresses_match_commaless(
            "Market St Harborview CA 90132",
            "310 Market St, LL1 Floor, Harborview, CA 90132",
        )


class TestAddressesMatchZipAnchored:
    def test_municipality_vs_neighborhood_matches(self) -> None:
        assert sut._addresses_match_zip_anchored(
            "310 W Market St, LL1 Floor, Bayview, CA 90132",
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
        )

    def test_commaless_municipality_vs_comma_neighborhood_matches(self) -> None:
        assert sut._addresses_match_zip_anchored(
            "310 W Market St 0 Floor Bayview CA 90132",
            "310 W Market St, LL1 Floor, Harborview, CA 90132",
        )

    def test_directional_variation_tolerated(self) -> None:
        assert sut._addresses_match_zip_anchored(
            "200 Health Plaza Blvd 0 Floor Bayview CA 90345",
            "200 N Health Plaza Blvd, 1st Floor, Northgate, CA 90345",
        )

    def test_conflicting_zip_blocked(self) -> None:
        assert not sut._addresses_match_zip_anchored(
            "310 W Market St, Bayview, CA 90132",
            "310 W Market St, Harborview, CA 90131",
        )

    def test_missing_zip_one_side_blocked(self) -> None:
        assert not sut._addresses_match_zip_anchored(
            "310 W Market St, Bayview, CA 90132",
            "310 W Market St, Harborview, CA",
        )

    def test_different_house_blocked(self) -> None:
        assert not sut._addresses_match_zip_anchored(
            "310 W Market St, Bayview, CA 90132",
            "311 W Market St, Harborview, CA 90132",
        )

    def test_different_street_same_zip_blocked(self) -> None:
        assert not sut._addresses_match_zip_anchored(
            "101 E Medical Plaza Dr, Riverdale, CA 90210",
            "101 Oakview Rd, Riverdale, CA 90210",
        )

    def test_conflicting_directional_blocked(self) -> None:
        assert not sut._addresses_match_zip_anchored(
            "310 W Market St, Bayview, CA 90132",
            "310 E Market St, Harborview, CA 90132",
        )

    def test_empty_no_match(self) -> None:
        assert not sut._addresses_match_zip_anchored("", "310 W Market St, BV, CA 90132")


def test_uncontracted_service_fallback_matches_missing_directional() -> None:
    """Rule 9: inventory at '310 Market St' matches SOF at '310 W Market St' via fallback."""
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "310 W Market St, LL1 Floor, Harborview, CA 90132",
          "MRC": "825.00", "PRODUCT_TYPE": "EVPL"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 Market St, LL1 Floor, Harborview, CA 90132",
             "MRC": "825.00", "SERVICE_SUMMARY": "1Gbps EVPL", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 1000.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" not in result.get("by_type", {})


def test_uncontracted_service_fallback_blocks_conflicting_directional() -> None:
    """Rule 9: '1300 E 7th' in inventory should NOT match '1300 W 7th' in SOF."""
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "310 W Market St, LL1 Floor, Harborview, CA 90132",
          "MRC": "825.00", "PRODUCT_TYPE": "EVPL"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 E Market St, LL1 Floor, Harborview, CA 90132",
             "MRC": "825.00", "SERVICE_SUMMARY": "1Gbps EVPL", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 1000.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" in result["by_type"]


def test_uncontracted_service_fallback_requires_mrc_match() -> None:
    """Rule 9: a fuzzy address match with a different MRC must NOT be suppressed."""
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "310 W Market St, LL1 Floor, Harborview, CA 90132",
          "MRC": "825.00", "PRODUCT_TYPE": "EVPL"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 Market St, LL1 Floor, Harborview, CA 90132",
             "MRC": "999.00", "SERVICE_SUMMARY": "1Gbps EVPL", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 1000.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" in result["by_type"]


def test_uncontracted_service_no_false_positive_for_descriptor_segment() -> None:
    """Rule 9: an inventory descriptor segment ('Telco room') must not defeat the
    SOF match. Circuit 900269-INET-AFN is contracted, so no UNCONTRACTED anomaly."""
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "250 E Oakview Ave, 1st Floor, Midvale, CA 90502",
          "MRC": "800.00", "PRODUCT_TYPE": "DIA"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900269-INET-AFN",
             "A_LOCATION_ADDRESS": "250 E Oakview Ave, 1st Floor, Telco room, Midvale, CA 90502",
             "MRC": "800.00", "SERVICE_SUMMARY": "100Mbps DIA", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 100.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" not in result.get("by_type", {})


def test_uncontracted_service_still_flags_genuine_when_descriptor_present() -> None:
    """Rule 9: the descriptor fix must not over-match. The contracted circuit is
    suppressed while a genuinely-uncontracted circuit (unique street, no SOF) is flagged."""
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "250 E Oakview Ave, 1st Floor, Midvale, CA 90502",
          "MRC": "800.00", "PRODUCT_TYPE": "DIA"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900269-INET-AFN",
             "A_LOCATION_ADDRESS": "250 E Oakview Ave, 1st Floor, Telco room, Midvale, CA 90502",
             "MRC": "800.00", "SERVICE_SUMMARY": "100Mbps DIA", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 100.0},
            {"CIRCUIT_ID": "999999-INET-AFN",
             "A_LOCATION_ADDRESS": "400 S Metro Hub St, 1st Floor, MPOE, Bayview, CA 90217",
             "MRC": "1200.00", "SERVICE_SUMMARY": "1Gbps DIA", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 1000.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["by_type"]["UNCONTRACTED_SERVICE"] == 1


def test_missing_contracted_charge_fallback_matches_missing_directional() -> None:
    """Rule 10: SOF at '310 W Market St' finds inventory at '310 Market St' via fallback."""
    charges = [_charge_row(circuit_id="900028-ENET-AFN")]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"SERVICE_SEQUENCE": 9, "SO_ID": "2025-10001", "PRODUCT_TYPE": "EVPL",
          "MRC": "825.00", "RAW_ADDRESS": "310 W Market St, LL1 Floor, Harborview, CA 90132",
          "BANDWIDTH_MBPS": 1000}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 Market St, LL1 Floor, Harborview, CA 90132",
             "STATUS": "Active", "SNAPSHOT_DATE": "2026-03-01"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "MISSING_CONTRACTED_CHARGE" not in result.get("by_type", {})


def test_missing_contracted_charge_fallback_flags_unbilled_after_fallback_match() -> None:
    """Rule 10: fallback finds inventory but circuit is NOT billed -> still flag."""
    charges = [_charge_row(circuit_id="DIFFERENT-CIRCUIT")]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"SERVICE_SEQUENCE": 9, "SO_ID": "2025-10001", "PRODUCT_TYPE": "EVPL",
          "MRC": "825.00", "RAW_ADDRESS": "310 W Market St, LL1 Floor, Harborview, CA 90132",
          "BANDWIDTH_MBPS": 1000}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 Market St, LL1 Floor, Harborview, CA 90132",
             "STATUS": "Active", "SNAPSHOT_DATE": "2026-03-01"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "MISSING_CONTRACTED_CHARGE" in result["by_type"]


def test_uncontracted_service_commaless_followon_matches_sof() -> None:
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "310 W Market St, LL1 Floor, Harborview, CA 90132",
          "MRC": "825.00", "PRODUCT_TYPE": "EVPL"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 Market St LL1 Floor Harborview CA 90132",
             "MRC": "825.00", "SERVICE_SUMMARY": "1Gbps EVPL", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 1000.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" not in result.get("by_type", {})


def test_uncontracted_service_commaless_followon_blocks_conflicting_directional() -> None:
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "310 W Market St, LL1 Floor, Harborview, CA 90132",
          "MRC": "825.00", "PRODUCT_TYPE": "EVPL"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 E Market St LL1 Floor Harborview CA 90132",
             "MRC": "825.00", "SERVICE_SUMMARY": "1Gbps EVPL", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 1000.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" in result["by_type"]


def test_missing_contracted_charge_commaless_followon_matches() -> None:
    charges = [_charge_row(circuit_id="900028-ENET-AFN")]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"SERVICE_SEQUENCE": 9, "SO_ID": "2025-10001", "PRODUCT_TYPE": "EVPL",
          "MRC": "825.00", "RAW_ADDRESS": "310 W Market St, LL1 Floor, Harborview, CA 90132",
          "BANDWIDTH_MBPS": 1000}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 Market St LL1 Floor Harborview CA 90132",
             "STATUS": "Active", "SNAPSHOT_DATE": "2026-03-01"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "MISSING_CONTRACTED_CHARGE" not in result.get("by_type", {})


def test_uncontracted_service_zip_anchored_matches_city_label_difference() -> None:
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "310 West Market St, LL1 Floor, Harborview, CA 90132",
          "MRC": "825.00", "PRODUCT_TYPE": "EVPL"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 W Market St, LL1 Floor, Bayview, CA 90132",
             "MRC": "825.00", "SERVICE_SUMMARY": "1Gbps EVPL", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 1000.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" not in result.get("by_type", {})


def test_uncontracted_service_zip_anchored_blocks_conflicting_zip() -> None:
    charges = [_charge_row()]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "310 West Market St, LL1 Floor, Harborview, CA 90132",
          "MRC": "825.00", "PRODUCT_TYPE": "EVPL"}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 W Market St, LL1 Floor, Bayview, CA 90131",
             "MRC": "825.00", "SERVICE_SUMMARY": "1Gbps EVPL", "STATUS": "Active",
             "SERVICE_SPEED_MBPS": 1000.0},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "UNCONTRACTED_SERVICE" in result["by_type"]


def test_missing_contracted_charge_zip_anchored_matches_city_label_difference() -> None:
    charges = [_charge_row(circuit_id="900028-ENET-AFN")]
    session = _setup_base_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"SERVICE_SEQUENCE": 9, "SO_ID": "2025-10001", "PRODUCT_TYPE": "EVPL",
          "MRC": "825.00", "RAW_ADDRESS": "310 West Market St, LL1 Floor, Harborview, CA 90132",
          "BANDWIDTH_MBPS": 1000}],
    )
    session.on(
        "WHERE VENDOR",
        [
            {"CIRCUIT_ID": "900028-ENET-AFN",
             "A_LOCATION_ADDRESS": "310 W Market St, LL1 Floor, Bayview, CA 90132",
             "STATUS": "Active", "SNAPSHOT_DATE": "2026-03-01"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "MISSING_CONTRACTED_CHARGE" not in result.get("by_type", {})


def _charge_row_with_ship_to(
    ship_to_location: str,
    *,
    charge_id: str = "CHG-1",
    circuit_id: str = "900212-INET-AFN",
    invoiced: str = "1500.00",
    description: str = "1Gbps DIA Internet",
    match_status: str = "matched",
) -> dict[str, Any]:
    row = _charge_row(
        charge_id=charge_id,
        circuit_id=circuit_id,
        invoiced=invoiced,
        contracted="1325.00",
        delta_pct="13.21",
        description=description,
        match_status=match_status,
    )
    row["SHIP_TO_LOCATION"] = ship_to_location
    return row


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1Gbps EVPL Ethernet service", "ETHERNET"),
        ("Metro-E 100Mbps", "ETHERNET"),
        ("E-Line handoff", "ETHERNET"),
        ("Dedicated Internet Access 500Mbps", "INTERNET"),
        ("DIA circuit", "INTERNET"),
        ("Broadband service", "INTERNET"),
        ("MPLS VPN backbone", "MPLS"),
        ("IP-VPN transport", "MPLS"),
        ("SIP trunk 24 channels", "VOICE"),
        ("PRI service", "VOICE"),
        ("POTS line", "VOICE"),
        ("LTE failover", "WIRELESS"),
        ("5G access", "WIRELESS"),
        ("Wireless backup", "WIRELESS"),
    ],
)
def test_infer_product_family_maps_keywords_to_family(text: str, expected: str) -> None:
    assert sut._infer_product_family(text) == expected


@pytest.mark.parametrize("text", [None, "", "   ", "Miscellaneous fee", "Late payment"])
def test_infer_product_family_returns_none_for_unmapped_or_empty(text: str | None) -> None:
    assert sut._infer_product_family(text) is None


def _setup_sof_session(charges: list[dict[str, Any]]) -> FakeSession:
    """Base session for PRICE_VARIANCE_SOF tests. Callers set FROM SA_ORDER_SERVICE os."""
    session = _setup_base_session(charges)
    return session


def test_price_variance_sof_fires_when_invoiced_exceeds_sof_mrc_beyond_threshold() -> None:
    charges = [_charge_row_with_ship_to("123 Main St, Portland, OR 97201", invoiced="2000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St, Portland, OR 97201", "MRC": "1000.00",
          "PRODUCT_TYPE": "Dedicated Internet Access"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" in result["by_type"]


def test_price_variance_sof_silent_when_within_threshold() -> None:
    charges = [_charge_row_with_ship_to("123 Main St, Portland, OR 97201", invoiced="1000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St, Portland, OR 97201", "MRC": "1000.00",
          "PRODUCT_TYPE": "Dedicated Internet Access"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" not in result.get("by_type", {})


def test_price_variance_sof_details_include_sof_mrc_invoiced_and_variance() -> None:
    charges = [_charge_row_with_ship_to("123 Main St, Portland, OR 97201", invoiced="2000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St, Portland, OR 97201", "MRC": "1000.00",
          "PRODUCT_TYPE": "DIA"}],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings, "expected at least one PRICE_VARIANCE_SOF anomaly persisted"
    description = findings[0]["params"][7]
    invoice_amount = findings[0]["params"][8]
    expected_amount = findings[0]["params"][9]
    delta_pct = findings[0]["params"][10]
    assert "2000" in str(invoice_amount)
    assert "1000" in str(expected_amount)
    assert Decimal(str(delta_pct)) == Decimal("100.0000")
    assert "SOF" in description or "sof" in description.lower()
    assert "Circuit 900212INETAFN" in description


def test_price_variance_sof_description_falls_back_to_unknown_when_circuit_id_missing() -> None:
    charges = [_charge_row_with_ship_to("123 Main St, Portland, OR 97201", invoiced="2000.00", circuit_id="")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St, Portland, OR 97201", "MRC": "1000.00",
          "PRODUCT_TYPE": "DIA"}],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings, "expected at least one PRICE_VARIANCE_SOF anomaly persisted"
    description = findings[0]["params"][7]
    assert "Circuit (unknown):" in description
    assert "Circuit None:" not in description


def test_price_variance_sof_severity_matches_existing_price_variance_severity() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="1500.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St", "MRC": "1000.00", "PRODUCT_TYPE": "DIA"}],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    severity = findings[0]["params"][6]
    assert severity == sut._severity_for_price_variance(Decimal("50"))


def test_price_variance_sof_skips_when_sof_mrc_missing() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="2000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St", "MRC": None, "PRODUCT_TYPE": "DIA"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" not in result.get("by_type", {})


def test_price_variance_sof_skips_when_sof_mrc_zero() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="2000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St", "MRC": "0", "PRODUCT_TYPE": "DIA"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" not in result.get("by_type", {})


def test_price_variance_sof_skips_when_ship_to_location_missing() -> None:
    charges = [_charge_row_with_ship_to("", invoiced="2000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St", "MRC": "1000.00", "PRODUCT_TYPE": "DIA"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" not in result.get("by_type", {})


def test_price_variance_sof_flags_when_multiple_distinct_mrcs_and_invoice_matches_none() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="2000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "1000.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "1500.00", "PRODUCT_TYPE": "Internet Access"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["by_type"].get("PRICE_VARIANCE_SOF") == 1


def test_price_variance_sof_uses_mrc_when_multiple_sof_rows_share_same_mrc() -> None:
    charges = [_charge_row_with_ship_to("101 E Medical Plaza Dr, Riverdale, CA 90210",
                                        invoiced="2000.00",
                                        description="1Gbps EVPL Ethernet")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "101 E Medical Plaza Dr, Riverdale, CA 90210",
             "MRC": "1325.00", "PRODUCT_TYPE": "EVPL"},
            {"RAW_ADDRESS": "101 E Medical Plaza Dr, Riverdale, CA 90210",
             "MRC": "1325.00", "PRODUCT_TYPE": "EVPL"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["by_type"].get("PRICE_VARIANCE_SOF") == 1


def test_price_variance_sof_matches_by_product_family_at_multi_service_location() -> None:
    charges = [_charge_row_with_ship_to("101 E Medical Plaza Dr, Riverdale, CA 90210",
                                        invoiced="2000.00",
                                        description="Dedicated Internet 1Gbps")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "101 E Medical Plaza Dr, Riverdale, CA 90210",
             "MRC": "1325.00", "PRODUCT_TYPE": "EVPL"},
            {"RAW_ADDRESS": "101 E Medical Plaza Dr, Riverdale, CA 90210",
             "MRC": "1350.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    expected_amount = findings[0]["params"][9]
    assert Decimal(str(expected_amount)) == Decimal("1350.00")


def test_price_variance_sof_falls_back_to_parsed_address_match_when_prefix_differs() -> None:
    charges = [_charge_row_with_ship_to("123 N Main St, Portland, OR 97201",
                                        invoiced="2000.00",
                                        description="1Gbps DIA")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 North Main Street, Portland, OR 97201",
          "MRC": "1000.00", "PRODUCT_TYPE": "DIA"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" in result["by_type"]


def test_price_variance_sof_prefers_vendor_mrc_when_present_in_candidate_set() -> None:
    charge = _charge_row(
        invoiced="6000.00",
        contracted="16000.00",
        description="DIA",
        invoiced_bw=None,
    )
    charge["SHIP_TO_LOCATION"] = "18300 Sr-42, Pinecrest, CA 92399"
    session = _setup_sof_session([charge])
    session.on("AS TS", [{"TS": "2024-01-01"}])
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [{"CIRCUIT_ID": "900212-INET-AFN", "MRC": "16000.00",
          "SNAPSHOT_DATE": "2024-01-01"}],
    )
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "4175.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "5850.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "16000.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "22100.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings, "expected PRICE_VARIANCE_SOF anomaly persisted"
    description = findings[0]["params"][7]
    expected_amount = findings[0]["params"][9]
    delta_pct = findings[0]["params"][10]
    assert Decimal(str(expected_amount)) == Decimal("16000.00")
    assert Decimal(str(delta_pct)) == Decimal("-62.5")
    assert "expected $16000" in str(description)


def test_price_variance_sof_uses_vendor_mrc_even_when_charge_amount_is_prorated() -> None:
    charge = _charge_row(
        invoiced="6000.00",
        contracted="8774.19",
        description="DIA",
        invoiced_bw=None,
        billing_period_start="2024-01-15",
        billing_period_end="2024-01-31",
    )
    charge["SHIP_TO_LOCATION"] = "18300 Sr-42, Pinecrest, CA 92399"
    session = _setup_sof_session([charge])
    session.on("AS TS", [{"TS": "2024-01-01"}])
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [{"CIRCUIT_ID": "900212-INET-AFN", "MRC": "16000.00",
          "SNAPSHOT_DATE": "2024-01-15"}],
    )
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "4175.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "5850.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "16000.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "22100.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    expected_amount = findings[0]["params"][9]
    assert Decimal(str(expected_amount)) == Decimal("16000.00")

    vendor_calls = [
        call for call in session.calls
        if "VENDOR_INVENTORY.SERVICE_INVENTORY" in call["sql"]
        and "MRC" in call["sql"]
        and "QUALIFY" in call["sql"]
    ]
    assert vendor_calls, "expected the vendor-MRC lookup to be issued"
    sql = vendor_calls[0]["sql"]
    assert "PARTITION BY" in sql
    assert "DATE_TRUNC('MONTH', SNAPSHOT_DATE)" in sql
    assert "SNAPSHOT_DATE DESC, LOAD_TIMESTAMP DESC, CIRCUIT_ID ASC" in sql
    assert "SNAPSHOT_DATE <= ?" not in sql


def test_price_variance_sof_tie_break_uses_invoice_month_not_line_month() -> None:
    charge = _charge_row(
        invoiced="6000.00",
        contracted="16000.00",
        description="DIA",
        invoiced_bw=None,
        billing_period_start="2024-01-01",
        billing_period_end="2024-01-31",
    )
    charge["SHIP_TO_LOCATION"] = "18300 Sr-42, Pinecrest, CA 92399"
    session = _setup_sof_session([charge])
    invoice_row = _invoice_extract_row()
    invoice_row[0]["INVOICE_DATE"] = "2024-03-15"
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", invoice_row)
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [
            {"CIRCUIT_ID": "900212-INET-AFN", "MRC": "16000.00",
             "SNAPSHOT_DATE": "2024-01-01"},
            {"CIRCUIT_ID": "900212-INET-AFN", "MRC": "22100.00",
             "SNAPSHOT_DATE": "2024-03-01"},
        ],
    )
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "4175.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "5850.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "16000.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "18300 Sr-42, Pinecrest, CA 92399",
             "MRC": "22100.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    ts_calls = [c for c in session.calls if "AS TS" in c["sql"]]
    assert ts_calls, "handler must derive target_snapshot from invoice_date"
    assert str(ts_calls[0]["params"][0]).startswith("2024-03"), (
        f"handler must pass invoice_date (March) to AS TS, got {ts_calls[0]['params']}"
    )
    assert findings
    expected_amount = findings[0]["params"][9]
    assert Decimal(str(expected_amount)) == Decimal("22100.00")


def test_price_variance_sof_falls_back_to_nearest_when_vendor_mrc_not_in_candidate_set() -> None:
    charge = _charge_row(
        invoiced="6000.00",
        contracted="9999.00",
        description="DIA",
        invoiced_bw=None,
    )
    charge["SHIP_TO_LOCATION"] = "123 Main St"
    session = _setup_sof_session([charge])
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [{"CIRCUIT_ID": "900212-INET-AFN", "MRC": "9999.00",
          "SNAPSHOT_DATE": "2024-01-01"}],
    )
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "5850.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "16000.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    expected_amount = findings[0]["params"][9]
    assert Decimal(str(expected_amount)) == Decimal("5850.00")


def test_price_variance_sof_falls_back_to_nearest_when_vendor_inventory_mrc_is_zero() -> None:
    charge = _charge_row(
        invoiced="6000.00",
        contracted="0",
        description="DIA",
        invoiced_bw=None,
        match_status="unmatched",
        delta_pct=None,
    )
    charge["SHIP_TO_LOCATION"] = "123 Main St"
    session = _setup_sof_session([charge])
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [{"CIRCUIT_ID": "900212-INET-AFN", "MRC": "0",
          "SNAPSHOT_DATE": "2024-01-01"}],
    )
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "5850.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "16000.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    expected_amount = findings[0]["params"][9]
    assert Decimal(str(expected_amount)) == Decimal("5850.00")


def test_price_variance_sof_falls_back_to_nearest_when_vendor_inventory_mrc_is_null() -> None:
    charge = _charge_row(
        invoiced="6000.00",
        contracted="0",
        description="DIA",
        invoiced_bw=None,
        match_status="unmatched",
        delta_pct=None,
    )
    charge["SHIP_TO_LOCATION"] = "123 Main St"
    session = _setup_sof_session([charge])
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [{"CIRCUIT_ID": "900212-INET-AFN", "MRC": None,
          "SNAPSHOT_DATE": "2024-01-01"}],
    )
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "5850.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "16000.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    expected_amount = findings[0]["params"][9]
    assert Decimal(str(expected_amount)) == Decimal("5850.00")


def test_price_variance_sof_scopes_vendor_mrc_lookup_to_invoice_vendor() -> None:
    """If two providers reuse the same circuit ID, Rule 12 must only see the
    invoice vendor's monthly MRC. Without the VENDOR = ? bind, the QUALIFY
    could return another provider's row and pin expected_amount to a
    distractor SOF MRC."""
    charge = _charge_row(
        invoiced="6000.00",
        contracted="0",
        description="DIA",
        invoiced_bw=None,
        match_status="unmatched",
        delta_pct=None,
    )
    charge["SHIP_TO_LOCATION"] = "123 Main St"
    session = _setup_sof_session([charge])
    session.on("AS TS", [{"TS": "2024-01-01"}])

    inventory_by_vendor = {
        "Apex Fiber": [
            {"CIRCUIT_ID": "900212-INET-AFN", "MRC": "16000.00",
             "SNAPSHOT_DATE": "2024-01-01"},
        ],
        "Rival Telco": [
            {"CIRCUIT_ID": "900212-INET-AFN", "MRC": "5850.00",
             "SNAPSHOT_DATE": "2024-01-01"},
        ],
    }

    def _vendor_scoped_inventory(query: str, params: list[Any]) -> list[dict[str, Any]]:
        for vendor, rows in inventory_by_vendor.items():
            if vendor in params:
                return rows
        return [row for rows in inventory_by_vendor.values() for row in rows]

    session.on("FROM VENDOR_INVENTORY.SERVICE_INVENTORY", _vendor_scoped_inventory)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "5850.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "16000.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    expected_amount = findings[0]["params"][9]
    assert Decimal(str(expected_amount)) == Decimal("16000.00")


def test_price_variance_sof_uses_invoice_month_vendor_mrc_for_every_charge() -> None:
    location = "18300 Sr-42, Pinecrest, CA 92399"
    january_charge = _charge_row(
        charge_id="CHG-JAN",
        invoiced="6000.00",
        contracted="0",
        description="DIA",
        invoiced_bw=None,
        match_status="unmatched",
        delta_pct=None,
        billing_period_start="2024-01-01",
        billing_period_end="2024-01-31",
    )
    february_charge = _charge_row(
        charge_id="CHG-FEB",
        invoiced="6000.00",
        contracted="0",
        description="DIA",
        invoiced_bw=None,
        match_status="unmatched",
        delta_pct=None,
        billing_period_start="2024-02-01",
        billing_period_end="2024-02-29",
    )
    january_charge["SHIP_TO_LOCATION"] = location
    february_charge["SHIP_TO_LOCATION"] = location
    session = _setup_sof_session([january_charge, february_charge])
    invoice_row = _invoice_extract_row()
    invoice_row[0]["INVOICE_DATE"] = "2024-02-15"
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", invoice_row)
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [
            {"CIRCUIT_ID": "900212-INET-AFN", "MRC": "16000.00",
             "SNAPSHOT_DATE": "2024-01-15"},
            {"CIRCUIT_ID": "900212-INET-AFN", "MRC": "22100.00",
             "SNAPSHOT_DATE": "2024-02-15"},
        ],
    )
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": location, "MRC": "4175.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": location, "MRC": "5850.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": location, "MRC": "16000.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": location, "MRC": "22100.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    ts_calls = [c for c in session.calls if "AS TS" in c["sql"]]
    assert ts_calls, "handler must derive target_snapshot from invoice_date"
    assert str(ts_calls[0]["params"][0]).startswith("2024-02"), (
        f"handler must pass invoice_date (Feb) to AS TS, got {ts_calls[0]['params']}"
    )
    assert len(findings) == 2
    expected_amounts = sorted(Decimal(str(f["params"][9])) for f in findings)
    assert expected_amounts == [Decimal("22100.00"), Decimal("22100.00")]


def test_price_variance_sof_does_not_leak_prior_month_mrc_when_charge_month_is_invalid() -> None:
    charge = _charge_row(
        invoiced="6000.00",
        contracted="0",
        description="DIA",
        invoiced_bw=None,
        match_status="unmatched",
        delta_pct=None,
        billing_period_start="2024-02-01",
        billing_period_end="2024-02-29",
    )
    charge["SHIP_TO_LOCATION"] = "123 Main St"
    session = _setup_sof_session([charge])
    invoice_row = _invoice_extract_row()
    invoice_row[0]["INVOICE_DATE"] = "2024-02-15"
    session.on("FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT", invoice_row)
    session.on(
        "FROM VENDOR_INVENTORY.SERVICE_INVENTORY",
        [
            {"CIRCUIT_ID": "900212-INET-AFN", "MRC": "16000.00",
             "SNAPSHOT_DATE": "2024-01-15"},
            {"CIRCUIT_ID": "900212-INET-AFN", "MRC": None,
             "SNAPSHOT_DATE": "2024-02-15"},
        ],
    )
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "5850.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "16000.00", "PRODUCT_TYPE": "DIA"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    expected_amount = findings[0]["params"][9]
    assert Decimal(str(expected_amount)) == Decimal("5850.00")


def test_price_variance_sof_description_uses_expected_label_when_tiebreaker_does_not_fire() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="2000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St", "MRC": "1000.00", "PRODUCT_TYPE": "DIA"}],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    description = findings[0]["params"][7]
    assert "expected $1000" in str(description)
    assert "nearest $" not in str(description)


def test_price_variance_sof_and_price_variance_coexist_independently() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="1500.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [{"RAW_ADDRESS": "123 Main St", "MRC": "1000.00", "PRODUCT_TYPE": "DIA"}],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE" in result["by_type"]
    assert "PRICE_VARIANCE_SOF" in result["by_type"]


def test_financial_exposure_counts_price_variance_sof_overcharge() -> None:
    anomaly = sut._DetectedAnomaly(
        anomaly_type="PRICE_VARIANCE_SOF",
        severity=sut._SEVERITY_HIGH,
        description="SOF price variance",
        invoice_amount=Decimal("2000"),
        expected_amount=Decimal("1000"),
        delta_pct=Decimal("100"),
        detection_method=sut._DETECTION_RULE,
    )

    overcharge, underbilling = sut._financial_exposure(anomaly)

    assert overcharge == Decimal("1000")
    assert underbilling == Decimal("0")


def test_financial_exposure_counts_price_variance_sof_underbilling() -> None:
    anomaly = sut._DetectedAnomaly(
        anomaly_type="PRICE_VARIANCE_SOF",
        severity=sut._SEVERITY_LOW,
        description="SOF price variance",
        invoice_amount=Decimal("800"),
        expected_amount=Decimal("1000"),
        delta_pct=Decimal("-20"),
        detection_method=sut._DETECTION_RULE,
    )

    overcharge, underbilling = sut._financial_exposure(anomaly)

    assert overcharge == Decimal("0")
    assert underbilling == Decimal("200")


def _pv_anomaly(
    anomaly_type: str,
    circuit_id: str,
    source_charge_id: str,
    invoiced: str,
    expected: str,
) -> Any:
    invoice_amount = Decimal(invoiced)
    expected_amount = Decimal(expected)
    delta = invoice_amount - expected_amount
    return sut._DetectedAnomaly(
        anomaly_type=anomaly_type,
        severity=sut._SEVERITY_HIGH,
        description=f"{anomaly_type} on {circuit_id}",
        invoice_amount=invoice_amount,
        expected_amount=expected_amount,
        delta_pct=(delta / expected_amount * Decimal("100")) if expected_amount else None,
        detection_method=sut._DETECTION_RULE,
        source_charge_id=source_charge_id,
        circuit_id=circuit_id,
    )


def test_price_variance_dedup_circuits_requires_both_rule_types() -> None:
    both_types = [
        _pv_anomaly("PRICE_VARIANCE", "900212-INET-AFN", "CHG-A", "1500.00", "1325.00"),
        _pv_anomaly("PRICE_VARIANCE_SOF", " 900212-inet-afn ", "CHG-B", "1500.00", "1400.00"),
    ]

    assert sut._price_variance_dedup_circuits(both_types) == {"900212INETAFN"}


def test_price_variance_dedup_circuits_ignores_single_rule_type() -> None:
    only_pv = [
        _pv_anomaly("PRICE_VARIANCE", "CIRCUIT-A", "CHG-A", "1500.00", "1325.00"),
        _pv_anomaly("PRICE_VARIANCE", "CIRCUIT-A", "CHG-B", "1200.00", "1000.00"),
    ]

    assert sut._price_variance_dedup_circuits(only_pv) == set()


def test_price_variance_dedup_circuits_ignores_different_circuits() -> None:
    cross_circuit = [
        _pv_anomaly("PRICE_VARIANCE", "CIRCUIT-A", "CHG-A", "1500.00", "1325.00"),
        _pv_anomaly("PRICE_VARIANCE_SOF", "CIRCUIT-B", "CHG-B", "1500.00", "1400.00"),
    ]

    assert sut._price_variance_dedup_circuits(cross_circuit) == set()


def test_finance_summary_collapses_price_variance_and_sof_on_same_circuit() -> None:
    """Same circuit flagged by both rules on different charges -> one exposure (max)."""
    anomalies = [
        _pv_anomaly("PRICE_VARIANCE", "900212-INET-AFN", "CHG-A", "1500.00", "1325.00"),
        _pv_anomaly("PRICE_VARIANCE_SOF", "900212-INET-AFN", "CHG-B", "1500.00", "1400.00"),
    ]

    summary = sut._build_finance_summary("INV-001", Decimal("1500.00"), [], anomalies)

    assert summary["potential_financial_impact"] == "175.00"
    assert summary["potential_underbilling"] == "0.00"
    assert summary["anomalies_detected"] == 1


def test_finance_summary_collapses_same_circuit_underbilling_to_max() -> None:
    anomalies = [
        _pv_anomaly("PRICE_VARIANCE", "900212-INET-AFN", "CHG-A", "1200.00", "1325.00"),
        _pv_anomaly("PRICE_VARIANCE_SOF", "900212-INET-AFN", "CHG-B", "1250.00", "1400.00"),
    ]

    summary = sut._build_finance_summary("INV-001", Decimal("1200.00"), [], anomalies)

    assert summary["potential_underbilling"] == "150.00"
    assert summary["potential_financial_impact"] == "0.00"
    assert summary["anomalies_detected"] == 1


def test_finance_summary_keeps_price_variance_and_sof_on_different_circuits_separate() -> None:
    anomalies = [
        _pv_anomaly("PRICE_VARIANCE", "CIRCUIT-A", "CHG-A", "1500.00", "1325.00"),
        _pv_anomaly("PRICE_VARIANCE_SOF", "CIRCUIT-B", "CHG-B", "1500.00", "1400.00"),
    ]

    summary = sut._build_finance_summary("INV-001", Decimal("3000.00"), [], anomalies)

    assert summary["potential_financial_impact"] == "275.00"
    assert summary["anomalies_detected"] == 2


def test_finance_summary_keeps_two_price_variances_on_same_circuit_separate() -> None:
    """Only cross-rule duplicates collapse; two PRICE_VARIANCE charges stay distinct."""
    anomalies = [
        _pv_anomaly("PRICE_VARIANCE", "CIRCUIT-A", "CHG-A", "1500.00", "1325.00"),
        _pv_anomaly("PRICE_VARIANCE", "CIRCUIT-A", "CHG-B", "1200.00", "1000.00"),
    ]

    summary = sut._build_finance_summary("INV-001", Decimal("2700.00"), [], anomalies)

    assert summary["potential_financial_impact"] == "375.00"
    assert summary["anomalies_detected"] == 2


def test_finance_summary_collapses_multiple_price_variances_with_sof_on_same_circuit() -> None:
    anomalies = [
        _pv_anomaly("PRICE_VARIANCE", "900212-INET-AFN", "CHG-A", "1500.00", "1325.00"),
        _pv_anomaly("PRICE_VARIANCE", "900212-INET-AFN", "CHG-B", "1200.00", "1000.00"),
        _pv_anomaly("PRICE_VARIANCE_SOF", "900212-INET-AFN", "CHG-C", "1500.00", "1400.00"),
    ]

    summary = sut._build_finance_summary("INV-001", Decimal("4200.00"), [], anomalies)

    assert summary["anomalies_detected"] == 1
    assert summary["potential_financial_impact"] == "200.00"


def test_finance_summary_dedups_llm_price_variance_with_rule_on_same_circuit() -> None:
    rule_pv = _pv_anomaly("PRICE_VARIANCE", "900212-INET-AFN", "CHG-A", "1500.00", "1325.00")
    pv_sof = _pv_anomaly("PRICE_VARIANCE_SOF", "900212-INET-AFN", "CHG-B", "1500.00", "1400.00")
    llm_pv = sut._DetectedAnomaly(
        anomaly_type="PRICE_VARIANCE",
        severity=sut._SEVERITY_HIGH,
        description="LLM review of circuit 900212-INET-AFN",
        invoice_amount=Decimal("1500.00"),
        expected_amount=Decimal("1325.00"),
        delta_pct=Decimal("13.21"),
        detection_method=sut._DETECTION_LLM,
        source_charge_id="CHG-C",
        circuit_id="900212-INET-AFN",
    )

    summary = sut._build_finance_summary(
        "INV-001", Decimal("1500.00"), [], [rule_pv, pv_sof, llm_pv]
    )

    assert summary["anomalies_detected"] == 1
    assert summary["potential_financial_impact"] == "175.00"


def test_llm_review_price_variances_populates_circuit_id(monkeypatch: Any) -> None:
    charge = sut._ChargeRow(
        charge_id="CHG-A",
        invoice_id="INV-001",
        so_id="SO-1",
        service_id=None,
        circuit_id="900212INETAFN",
        description="1Gbps DIA Internet",
        charge_type="MRC",
        invoiced_amount=Decimal("1500.00"),
        contracted_amount=Decimal("1325.00"),
        delta_pct=Decimal("13.21"),
        match_status="matched",
        invoiced_bandwidth_mbps=None,
        contracted_bandwidth_mbps=None,
        billing_period_start=None,
        billing_period_end=None,
    )
    rule_pv = _pv_anomaly("PRICE_VARIANCE", "900212INETAFN", "CHG-A", "1500.00", "1325.00")
    captured_kwargs: list[dict[str, Any]] = []

    def _capture_excerpt(*_args: Any, **kwargs: Any) -> str:
        captured_kwargs.append(kwargs)
        return "excerpt"

    monkeypatch.setattr(sut, "_fetch_inventory_excerpt", _capture_excerpt)
    monkeypatch.setattr(
        sut,
        "_call_cortex_for_variance",
        lambda *args, **kwargs: {"legitimate": False, "reasoning": "overcharge", "severity": "high"},
    )

    invoice_month_snapshot = "2024-03-01"
    result = sut._llm_review_price_variances(
        object(), [rule_pv], {"CHG-A": charge},
        target_snapshot=invoice_month_snapshot,
    )

    assert len(result) == 1
    assert result[0].detection_method == sut._DETECTION_LLM
    assert result[0].circuit_id == "900212INETAFN"
    assert captured_kwargs, "expected _fetch_inventory_excerpt to be called"
    assert captured_kwargs[0].get("target_snapshot") == invoice_month_snapshot, (
        "LLM inventory excerpt must be anchored on the invoice-month snapshot, "
        f"got {captured_kwargs[0]!r}"
    )


def test_price_variance_sof_multi_mrc_hit_clears_when_invoice_matches_a_contracted_price() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="1500.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "1000.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "1500.00", "PRODUCT_TYPE": "Internet Access"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" not in result.get("by_type", {})


def test_price_variance_sof_multi_mrc_miss_uses_nearest_as_expected_amount() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="1900.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "1000.00", "PRODUCT_TYPE": "DIA"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "2000.00", "PRODUCT_TYPE": "Internet Access"},
        ],
    )

    json.loads(sut.handler(session, "INV-001"))
    findings = _persisted_anomalies(session, "PRICE_VARIANCE_SOF")

    assert findings
    expected_amount = findings[0]["params"][9]
    assert Decimal(str(expected_amount)) == Decimal("2000.00")


def test_price_variance_sof_narrows_by_bandwidth_when_multiple_speeds_at_same_location() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="4175.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00",
             "PRODUCT_TYPE": "DIA", "BANDWIDTH_MBPS": "1000.00"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "16000.00",
             "PRODUCT_TYPE": "DIA", "BANDWIDTH_MBPS": "10000.00"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" not in result.get("by_type", {})


def test_price_variance_sof_bandwidth_narrowing_flags_when_amount_matches_wrong_speed() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="16000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00",
             "PRODUCT_TYPE": "DIA", "BANDWIDTH_MBPS": "1000.00"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "16000.00",
             "PRODUCT_TYPE": "DIA", "BANDWIDTH_MBPS": "10000.00"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["by_type"].get("PRICE_VARIANCE_SOF") == 1


def test_price_variance_sof_falls_back_to_full_set_when_line_bandwidth_matches_no_sof_row() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="9000.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00",
             "PRODUCT_TYPE": "DIA", "BANDWIDTH_MBPS": "10000.00"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "16000.00",
             "PRODUCT_TYPE": "DIA", "BANDWIDTH_MBPS": "100000.00"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["by_type"].get("PRICE_VARIANCE_SOF") == 1


def test_price_variance_sof_fallback_clears_when_amount_matches_any_full_set_mrc() -> None:
    charges = [_charge_row_with_ship_to("123 Main St", invoiced="4175.00")]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00",
             "PRODUCT_TYPE": "DIA", "BANDWIDTH_MBPS": "10000.00"},
            {"RAW_ADDRESS": "123 Main St", "MRC": "16000.00",
             "PRODUCT_TYPE": "DIA", "BANDWIDTH_MBPS": "100000.00"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" not in result.get("by_type", {})


def test_price_variance_sof_unknown_family_with_bandwidth_still_checks_membership() -> None:
    charges = [
        _charge_row_with_ship_to(
            "123 Main St",
            invoiced="9000.00",
            description="Wavelength 100G Transport",
        )
    ]
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4300.00",
             "PRODUCT_TYPE": "Ethernet LAN (E-LAN)", "BANDWIDTH_MBPS": "1000.00"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert result["by_type"].get("PRICE_VARIANCE_SOF") == 1


def test_price_variance_sof_skips_when_no_family_and_no_bandwidth_signal() -> None:
    charges = [
        _charge_row_with_ship_to(
            "123 Main St",
            invoiced="250.00",
            description="Cross-connect Fee",
        )
    ]
    charges[0]["INVOICED_BANDWIDTH_MBPS"] = None
    session = _setup_sof_session(charges)
    session.on(
        "FROM SA_ORDER_SERVICE os",
        [
            {"RAW_ADDRESS": "123 Main St", "MRC": "4175.00",
             "PRODUCT_TYPE": "DIA", "BANDWIDTH_MBPS": "1000.00"},
        ],
    )

    result = json.loads(sut.handler(session, "INV-001"))

    assert "PRICE_VARIANCE_SOF" not in result.get("by_type", {})
