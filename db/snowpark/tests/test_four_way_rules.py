from __future__ import annotations

import hashlib
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

_PROCEDURES_PATH = Path(__file__).resolve().parent.parent / "procedures"
if str(_PROCEDURES_PATH) not in sys.path:
    sys.path.insert(0, str(_PROCEDURES_PATH))

import four_way_rules as fw
import sp_detect_anomalies as sp


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def collect(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, rows: list[dict[str, Any]] | None = None, *, raise_exc: Exception | None = None) -> None:
        self._rows = rows or []
        self._raise_exc = raise_exc
        self.queries: list[str] = []

    def sql(self, query: str, params: list[Any] | None = None) -> _FakeResult:
        self.queries.append(query)
        if self._raise_exc is not None:
            raise self._raise_exc
        return _FakeResult(self._rows)


# ---------------------------------------------------------------------------
# RuleThresholds & load_rule_thresholds
# ---------------------------------------------------------------------------


def test_rule_thresholds_defaults_match_migration_seed() -> None:
    cfg = fw.RuleThresholds()
    assert cfg.price_variance_low_pct == Decimal("5.0")
    assert cfg.price_variance_medium_pct == Decimal("15.0")
    assert cfg.price_variance_high_pct == Decimal("30.0")
    assert cfg.price_variance_critical_pct == Decimal("50.0")
    assert cfg.underbilling_severity == "low"
    assert cfg.extraction_review_threshold == 0.95
    assert cfg.match_auto_approve_threshold == 0.95
    assert cfg.idle_circuit_days == 30
    assert cfg.idle_circuit_max_utilization_pct == Decimal("1.0")
    assert cfg.sla_min_qoe_score == Decimal("6.0")
    assert cfg.invoice_approval_threshold_usd == Decimal("25000.0")


def test_load_rule_thresholds_handles_none_and_empty_rows() -> None:
    assert fw.load_rule_thresholds(None) == fw.RuleThresholds()
    session = _FakeSession([])
    assert fw.load_rule_thresholds(session) == fw.RuleThresholds()
    assert any("SA_RULE_CONFIG" in q for q in session.queries)


def test_load_rule_thresholds_parses_custom_db_rows_and_falls_back_on_bad_values() -> None:
    session = _FakeSession([
        {"CONFIG_KEY": "price_variance_low_pct", "CONFIG_VALUE": "3.5"},
        {"config_key": "price_variance_medium_pct", "config_value": "12.0"},
        {"CONFIG_KEY": "price_variance_high_pct", "CONFIG_VALUE": "25.0"},
        {"CONFIG_KEY": "price_variance_critical_pct", "CONFIG_VALUE": "45.0"},
        {"CONFIG_KEY": "underbilling_severity", "CONFIG_VALUE": "MEDIUM"},
        {"CONFIG_KEY": "extraction_review_threshold", "CONFIG_VALUE": "0.97"},
        {"CONFIG_KEY": "match_auto_approve_threshold", "CONFIG_VALUE": "0.98"},
        {"CONFIG_KEY": "idle_circuit_days", "CONFIG_VALUE": "45"},
        {"CONFIG_KEY": "idle_circuit_max_utilization_pct", "CONFIG_VALUE": "2.5"},
        {"CONFIG_KEY": "sla_min_qoe_score", "CONFIG_VALUE": "7.2"},
        {"CONFIG_KEY": "invoice_approval_threshold_usd", "CONFIG_VALUE": "50000.0"},
        {"CONFIG_KEY": "unknown_extra_key", "CONFIG_VALUE": "ignored"},
    ])
    cfg = fw.load_rule_thresholds(session)
    assert cfg.price_variance_low_pct == Decimal("3.5")
    assert cfg.price_variance_medium_pct == Decimal("12.0")
    assert cfg.price_variance_high_pct == Decimal("25.0")
    assert cfg.price_variance_critical_pct == Decimal("45.0")
    assert cfg.underbilling_severity == "medium"
    assert cfg.extraction_review_threshold == 0.97
    assert cfg.match_auto_approve_threshold == 0.98
    assert cfg.idle_circuit_days == 45
    assert cfg.idle_circuit_max_utilization_pct == Decimal("2.5")
    assert cfg.sla_min_qoe_score == Decimal("7.2")
    assert cfg.invoice_approval_threshold_usd == Decimal("50000.0")

    bad_session = _FakeSession([
        {"CONFIG_KEY": "idle_circuit_days", "CONFIG_VALUE": "not_an_int"},
        {"CONFIG_KEY": "underbilling_severity", "CONFIG_VALUE": "bogus"},
    ])
    assert fw.load_rule_thresholds(bad_session) == fw.RuleThresholds()

    err_session = _FakeSession(raise_exc=RuntimeError("table missing"))
    assert fw.load_rule_thresholds(err_session) == fw.RuleThresholds()


# ---------------------------------------------------------------------------
# classify_price_variance_severity
# ---------------------------------------------------------------------------


def test_classify_price_variance_severity_overbilling_underbilling_and_zero() -> None:
    assert fw.classify_price_variance_severity(Decimal("0")) == ("low", "neutral")
    assert fw.classify_price_variance_severity(Decimal("2.5")) == ("low", "overbilling")
    assert fw.classify_price_variance_severity(Decimal("14.99")) == ("low", "overbilling")
    assert fw.classify_price_variance_severity(Decimal("15.0")) == ("medium", "overbilling")
    assert fw.classify_price_variance_severity(Decimal("29.9")) == ("medium", "overbilling")
    assert fw.classify_price_variance_severity(Decimal("30.0")) == ("high", "overbilling")
    assert fw.classify_price_variance_severity(Decimal("49.9")) == ("high", "overbilling")
    assert fw.classify_price_variance_severity(Decimal("50.0")) == ("critical", "overbilling")
    assert fw.classify_price_variance_severity(Decimal("120.0")) == ("critical", "overbilling")

    # Asymmetric underbilling does not emit false critical alerts.
    assert fw.classify_price_variance_severity(Decimal("-80.0")) == ("low", "underbilling")
    assert fw.classify_price_variance_severity(Decimal("-5.0")) == ("low", "underbilling")

    custom = fw.RuleThresholds(
        price_variance_medium_pct=Decimal("10.0"),
        price_variance_high_pct=Decimal("20.0"),
        price_variance_critical_pct=Decimal("40.0"),
        underbilling_severity="medium",
    )
    assert fw.classify_price_variance_severity(Decimal("10.0"), custom) == ("medium", "overbilling")
    assert fw.classify_price_variance_severity(Decimal("40.0"), custom) == ("critical", "overbilling")
    assert fw.classify_price_variance_severity(Decimal("-25.0"), custom) == ("medium", "underbilling")


# ---------------------------------------------------------------------------
# compute_match_confidence & requires_match_review
# ---------------------------------------------------------------------------


def test_compute_match_confidence_weights_and_review_gate() -> None:
    assert (
        fw.compute_match_confidence(
            circuit_id_matched=True,
            provider_matched=True,
            bandwidth_matched=True,
            location_matched=True,
            amount_within_tolerance=True,
        )
        == 1.0
    )
    assert (
        fw.compute_match_confidence(
            circuit_id_matched=False,
            provider_matched=False,
            bandwidth_matched=False,
            location_matched=False,
            amount_within_tolerance=False,
        )
        == 0.0
    )
    # Full match (1.00) clears the 0.95 auto-approve gate; missing even one signal requires review
    full = fw.compute_match_confidence(
        circuit_id_matched=True,
        provider_matched=True,
        bandwidth_matched=True,
        location_matched=True,
        amount_within_tolerance=True,
    )
    assert full == 1.0
    assert fw.requires_match_review(full) is False
    assert fw.requires_match_review(0.95) is False

    below = fw.compute_match_confidence(
        circuit_id_matched=True,
        provider_matched=True,
        bandwidth_matched=True,
        location_matched=True,
        amount_within_tolerance=False,
    )
    assert below == 0.90
    assert fw.requires_match_review(below) is True
    assert fw.requires_match_review(below, threshold=0.90) is False


# ---------------------------------------------------------------------------
# evaluate_extraction_gate
# ---------------------------------------------------------------------------


def test_evaluate_extraction_gate_validates_and_quarantines() -> None:
    status_pass, exc_pass = fw.evaluate_extraction_gate("SA_DOCUMENT", "DOC-1", 0.98)
    assert status_pass == "validated"
    assert exc_pass is None

    status_boundary, exc_boundary = fw.evaluate_extraction_gate("SA_DOCUMENT", "DOC-2", 0.95)
    assert status_boundary == "validated"
    assert exc_boundary is None

    status_low, exc_low = fw.evaluate_extraction_gate("SA_ORDER_SERVICE", "SVC-9", 0.91)
    assert status_low == "needs_review"
    assert isinstance(exc_low, fw.DataQualityException)
    assert exc_low.source_table == "SA_ORDER_SERVICE"
    assert exc_low.source_record_id == "SVC-9"
    assert exc_low.rule_code == "LOW_EXTRACTION_CONFIDENCE"
    assert exc_low.field_name == "extraction_confidence"
    assert exc_low.status == "open"

    status_none, exc_none = fw.evaluate_extraction_gate("SA_DOCUMENT", "DOC-3", None)
    assert status_none == "needs_review"
    assert exc_none is not None
    assert exc_none.rule_code == "MISSING_EXTRACTION_CONFIDENCE"


# ---------------------------------------------------------------------------
# 4-way detection rules
# ---------------------------------------------------------------------------


def test_detect_inventory_drift_flags_bandwidth_status_and_location() -> None:
    order_services = [
        {
            "so_id": "SO-1",
            "service_id": "SVC-1",
            "circuit_id": "900100-INET-AFN",
            "bandwidth_mbps": 1000,
            "mrc": "1500.00",
            "status": "active",
            "raw_address": "100 Main St, Austin, TX 78701",
        },
        {
            "so_id": "SO-2",
            "service_id": "SVC-2",
            "circuit_id": "900200-INET-AFN",
            "bandwidth_mbps": 500,
            "mrc": "800.00",
            "status": "active",
            "raw_address": "200 Oak Ave, Dallas, TX 75201",
        },
    ]
    inventory_rows = [
        {
            "CIRCUIT_ID": "900100INETAFN",
            "SERVICE_SPEED_MBPS": 500,
            "STATUS": "Suspended",
            "A_LOCATION_ADDRESS": "999 Elm Blvd, Houston, TX 77001",
        },
        {
            "CIRCUIT_ID": "900200-INET-AFN",
            "SERVICE_SPEED_MBPS": 500,
            "STATUS": "Active",
            "A_LOCATION_ADDRESS": "200 Oak Ave, Dallas, TX 75201",
        },
    ]

    findings = fw.detect_inventory_drift(order_services, inventory_rows)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.anomaly_type == "INVENTORY_DRIFT"
    assert finding.severity == "medium"
    assert finding.circuit_id == "900100INETAFN"
    assert finding.expected_amount == Decimal("1500.00")
    assert set(finding.evidence["drift_fields"]) == {"bandwidth", "status", "location"}


def test_detect_disconnected_still_billed_flags_inventory_and_instance_disconnects() -> None:
    charges = [
        {
            "charge_id": "CHG-1",
            "circuit_id": "CKT-DISC-1",
            "charge_type": "MRC",
            "invoiced_amount": "1200.00",
            "match_status": "matched",
        },
        {
            "charge_id": "CHG-2",
            "circuit_id": "CKT-DEACT-2",
            "service_instance_id": "INST-2",
            "charge_type": "MRC",
            "invoiced_amount": "950.00",
            "match_status": "matched",
        },
        {
            "charge_id": "CHG-3",
            "circuit_id": "CKT-ACTIVE-3",
            "charge_type": "MRC",
            "invoiced_amount": "600.00",
            "match_status": "matched",
        },
        {
            "charge_id": "CHG-NRC",
            "circuit_id": "CKT-DISC-1",
            "charge_type": "NRC",
            "invoiced_amount": "250.00",
            "match_status": "matched",
        },
    ]
    inventory_rows = [
        {"CIRCUIT_ID": "CKTDISC1", "STATUS": "Disconnected"},
        {"CIRCUIT_ID": "CKTACTIVE3", "STATUS": "Active"},
    ]
    service_instances = [
        {
            "instance_id": "INST-2",
            "circuit_id": "CKT-DEACT-2",
            "status": "deactivated",
            "deactivated_date": "2025-12-01",
        },
    ]

    findings = fw.detect_disconnected_still_billed(charges, inventory_rows, service_instances)
    assert len(findings) == 2
    assert all(f.anomaly_type == "DISCONNECTED_STILL_BILLED" for f in findings)
    assert all(f.severity == "critical" for f in findings)
    assert all(f.billing_direction == "overbilling" for f in findings)
    assert {f.circuit_id for f in findings} == {"CKTDISC1", "CKTDEACT2"}


def test_detect_idle_circuits_flags_zero_active_days_and_low_utilization() -> None:
    charges = [
        {"charge_id": "C1", "circuit_id": "CKT-IDLE-DAYS", "charge_type": "MRC", "invoiced_amount": "700.00"},
        {"charge_id": "C2", "circuit_id": "CKT-LOW-UTIL", "charge_type": "MRC", "invoiced_amount": "800.00"},
        {"charge_id": "C3", "circuit_id": "CKT-BUSY", "charge_type": "MRC", "invoiced_amount": "900.00"},
    ]
    telemetry_rows = [
        {
            "normalized_circuit_id": "CKTIDLEDAYS",
            "active_days_30d": 0,
            "avg_utilization_pct": "5.0",
            "window_end": "2026-01-31T00:00:00Z",
        },
        {
            "normalized_circuit_id": "CKTLOWUTIL",
            "active_days_30d": 10,
            "avg_utilization_pct": "0.85",
            "window_end": "2026-01-31T00:00:00Z",
        },
        {
            "normalized_circuit_id": "CKTBUSY",
            "active_days_30d": 28,
            "avg_utilization_pct": "42.5",
            "window_end": "2026-01-31T00:00:00Z",
        },
    ]

    findings = fw.detect_idle_circuits(charges, telemetry_rows)
    assert len(findings) == 2
    assert all(f.anomaly_type == "IDLE_CIRCUIT" for f in findings)
    assert all(f.severity == "medium" for f in findings)
    assert {f.circuit_id for f in findings} == {"CKTIDLEDAYS", "CKTLOWUTIL"}


def test_detect_sla_mismatch_flags_availability_and_qoe_breaches() -> None:
    order_services = [
        {
            "circuit_id": "CKT-AVAIL-FAIL",
            "contracted_sla_pct": "99.95",
            "mrc": "1400.00",
        },
        {
            "circuit_id": "CKT-QOE-FAIL",
            "service_level": "99.0%",
            "mrc": "1100.00",
        },
        {
            "circuit_id": "CKT-HEALTHY",
            "contracted_sla_pct": "99.50",
            "mrc": "1000.00",
        },
    ]
    telemetry_rows = [
        {"normalized_circuit_id": "CKTAVAILFAIL", "availability_pct": "98.200", "mean_qoe_score": "8.40"},
        {"normalized_circuit_id": "CKTQOEFAIL", "availability_pct": "99.900", "mean_qoe_score": "4.80"},
        {"normalized_circuit_id": "CKTHEALTHY", "availability_pct": "99.950", "mean_qoe_score": "8.90"},
    ]

    findings = fw.detect_sla_mismatch(order_services, telemetry_rows)
    assert len(findings) == 2
    assert all(f.anomaly_type == "SLA_MISMATCH" for f in findings)
    assert all(f.severity == "high" for f in findings)
    by_cid = {f.circuit_id: f for f in findings}
    assert by_cid["CKTAVAILFAIL"].delta_pct == Decimal("-1.7500")
    assert "mean QoE" in by_cid["CKTQOEFAIL"].description


def test_detect_usac_reimbursement_anomalies_covers_all_four_rules() -> None:
    charges = [
        # Eligible circuit with missing USAC credit -> REIMBURSEMENT_GAP
        {
            "charge_id": "CHG-GAP",
            "circuit_id": "CKT-GAP",
            "charge_type": "MRC",
            "invoiced_amount": "1000.00",
            "usac_eligible": True,
            "expected_credit": "650.00",
        },
        # Circuit with duplicate credits -> DOUBLE_REIMBURSEMENT
        {
            "charge_id": "CHG-DUP",
            "circuit_id": "CKT-DUP",
            "charge_type": "MRC",
            "invoiced_amount": "1000.00",
        },
        # Circuit with invoice USAC credit line differing from USAC_CREDIT -> CREDIT_VS_INVOICE_MISMATCH
        {
            "charge_id": "CHG-MIS",
            "circuit_id": "CKT-MIS",
            "charge_type": "MRC",
            "invoiced_amount": "1000.00",
        },
        {
            "charge_id": "CHG-MIS-CR",
            "circuit_id": "CKT-MIS",
            "charge_type": "credit",
            "description": "USAC RHC credit",
            "invoiced_amount": "-400.00",
        },
        # Clean 65% RHC subsidized circuit -> NO anomaly
        {
            "charge_id": "CHG-OK",
            "circuit_id": "CKT-OK",
            "charge_type": "MRC",
            "invoiced_amount": "1000.00",
        },
    ]
    credits = [
        {"credit_id": "CR-DUP-1", "circuit_id": "CKT-DUP", "credit_amount": "650.00", "release_invoice": "INV-1"},
        {"credit_id": "CR-DUP-2", "circuit_id": "CKT-DUP", "credit_amount": "650.00", "release_invoice": "INV-1"},
        {"credit_id": "CR-MIS-1", "circuit_number": "CKT-MIS", "credit_amount": "650.00"},
        {"credit_id": "CR-OK-1", "circuit_id": "CKT-OK", "credit_amount": "650.00"},
        {"credit_id": "CR-ORPHAN", "circuit_account_number": "CKT-UNKNOWN", "credit_amount": "325.00"},
    ]

    findings = fw.detect_usac_reimbursement_anomalies(charges, credits, inventory_rows=[])
    by_type = {f.anomaly_type: f for f in findings}

    assert set(by_type) == {
        "REIMBURSEMENT_GAP",
        "DOUBLE_REIMBURSEMENT",
        "CREDIT_VS_INVOICE_MISMATCH",
        "ORPHAN_CREDIT",
    }
    assert by_type["REIMBURSEMENT_GAP"].circuit_id == "CKTGAP"
    assert by_type["REIMBURSEMENT_GAP"].billing_direction == "underbilling"
    assert by_type["DOUBLE_REIMBURSEMENT"].circuit_id == "CKTDUP"
    assert by_type["DOUBLE_REIMBURSEMENT"].severity == "critical"
    assert by_type["CREDIT_VS_INVOICE_MISMATCH"].circuit_id == "CKTMIS"
    assert by_type["ORPHAN_CREDIT"].circuit_id == "CKTUNKNOWN"


# ---------------------------------------------------------------------------
# sp_detect_anomalies prompt versioning (ADR-004)
# ---------------------------------------------------------------------------


def test_sp_detect_anomalies_prompt_version_and_hash_determinism() -> None:
    expected_hash = hashlib.sha256(sp._LLM_PROMPT.encode("utf-8")).hexdigest()[:16]
    assert sp._PROMPT_VERSION == "v2.0.0"
    assert sp._PROMPT_HASH == expected_hash
    assert len(sp._PROMPT_HASH) == 16

    session = _FakeSession([
        {"RESPONSE": '{"legitimate": false, "reasoning": "rate mismatch", "severity": "high"}'}
    ])
    payload = sp._call_cortex_for_variance(
        session, contract_excerpt="MRC=$100", invoice_excerpt="invoiced=$150"
    )
    assert payload["legitimate"] is False
    assert payload["severity"] == "high"
    assert payload["prompt_version"] == "v2.0.0"
    assert payload["prompt_hash"] == expected_hash
    assert payload["model_id"] == sp._CORTEX_MODEL

    empty_payload = sp._call_cortex_for_variance(
        _FakeSession([]), contract_excerpt="", invoice_excerpt=""
    )
    assert empty_payload["prompt_version"] == "v2.0.0"
    assert empty_payload["prompt_hash"] == expected_hash
    assert empty_payload["model_id"] == sp._CORTEX_MODEL
