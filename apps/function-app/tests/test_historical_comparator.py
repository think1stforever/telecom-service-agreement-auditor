from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import hashlib

import pytest

from src.shared import ConfigError
from src.functions.historical_comparator import (
    ComparatorInputError,
    ComparisonPeriod,
    COMPARATOR_CONTRACT_VERSION,
    HistoricalLine,
    NORMALIZER_VERSION,
    OUTPUT_CONTRACT_VERSION,
    RULE_VERSION,
    SCHEMA_VERSION,
    compare_historical_lines,
)


def test_compatibility_module_delegates_to_runtime_comparator():
    from src.functions import historical_comparator, historical_line_items

    assert historical_comparator.compare_historical_lines is historical_line_items.compare_historical_lines


def test_comparator_uses_approved_historical_contract_versions():
    assert COMPARATOR_CONTRACT_VERSION == "SA-HIST-01-CAND-1.0.0"
    assert OUTPUT_CONTRACT_VERSION == "SA-HIST-OUT-CAND-1.0.0"
    assert RULE_VERSION == "SA-HIST-00-CAND-1.0.0"
    assert NORMALIZER_VERSION == "SA-HIST-NORM-1.0.0"
    assert SCHEMA_VERSION == "SA-HIST-SCHEMA-CAND-1.0.0"


def test_public_result_and_events_use_the_approved_output_contract():
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [{"line_ref": "current", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.to_dict()["contract_version"] == OUTPUT_CONTRACT_VERSION
    assert result.to_dict()["findings"][0]["contract_version"] == OUTPUT_CONTRACT_VERSION
    assert result.to_dict()["events"][0]["contract_version"] == OUTPUT_CONTRACT_VERSION


def test_public_scope_pseudonyms_use_the_rotatable_environment_key(monkeypatch):
    prior = _period(
        [{"line_ref": "prior", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-01-01",
        "2026-01-31",
        "2026-04-30T00:00:00Z",
        sequence=1,
    )
    current = _period(
        [{"line_ref": "current", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
        "2026-02-01",
        "2026-02-28",
        "2026-05-29T00:00:00Z",
        sequence=2,
    )

    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "first-test-key-with-at-least-32-bytes")
    first = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    ).to_dict()["account_scope_key"]
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "second-test-key-with-at-least-32-bytes")
    second = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    ).to_dict()["account_scope_key"]

    assert first != second


def test_public_scope_and_run_ids_use_the_rotatable_environment_key(monkeypatch):
    prior = _period(
        [{"line_ref": "prior", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-01-01",
        "2026-01-31",
        "2026-04-30T00:00:00Z",
        sequence=1,
    )
    current = _period(
        [{"line_ref": "current", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
        "2026-02-01",
        "2026-02-28",
        "2026-05-29T00:00:00Z",
        sequence=2,
    )

    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "first-test-key-with-at-least-32-bytes")
    first = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    ).to_dict()
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "second-test-key-with-at-least-32-bytes")
    second = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    ).to_dict()

    assert first["scope_key"] != second["scope_key"]
    assert first["run_id"] != second["run_id"]


def test_enabled_pseudonyms_reject_unresolved_key_vault_reference(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv(
        "SA_HIST_PSEUDONYM_KEY",
        "@Microsoft.KeyVault(VaultName=kv-test;SecretName=SA-HIST-PSEUDONYM-KEY)",
    )

    with pytest.raises(ConfigError, match="SA_HIST_PSEUDONYM_KEY"):
        compare_historical_lines(
            _period(
                [{"line_ref": "prior", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
                "2026-01-01",
                "2026-01-31",
                "2026-04-30T00:00:00Z",
                sequence=1,
            ),
            _period(
                [{"line_ref": "current", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
                "2026-02-01",
                "2026-02-28",
                "2026-05-29T00:00:00Z",
                sequence=2,
            ),
            account_scope_key="account-a",
            vendor_scope_key="vendor-a",
        ).to_dict()


def test_finding_natural_key_uses_the_approved_versioned_formula():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior",
                    "service_id": "svc-1",
                    "source_fingerprint": "prior-fingerprint",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                }
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [
                {
                    "line_ref": "current",
                    "service_id": "svc-1",
                    "source_fingerprint": "current-fingerprint",
                    "speed_mbps": "106",
                    "unit_cost": "10",
                }
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    expected_components = (
        "SA-HIST-01",
        "account-a",
        "vendor-a",
        "2026-01-01",
        "2026-01-31",
        "2026-02-01",
        "2026-02-28",
        "service_id:svc-1",
        "CHANGE_IN_SPEED_OR_COST",
        RULE_VERSION,
        NORMALIZER_VERSION,
        "prior-fingerprint",
        "current-fingerprint",
    )
    expected_natural_key = hashlib.sha256("|".join(expected_components).encode()).hexdigest()
    finding = result.findings[0]
    assert finding.natural_key == expected_natural_key
    assert finding.finding_id == "hf_" + hashlib.sha256(expected_natural_key.encode()).hexdigest()[:32]


def test_change_finding_projects_both_metric_decisions_and_tolerances():
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [{"line_ref": "current", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10.20"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    finding = result.findings[0]
    assert finding.speed_changed is True
    assert finding.cost_changed is True
    assert finding.to_dict()["speed_changed"] is True
    assert finding.to_dict()["cost_changed"] is True
    assert result.events[0].to_dict()["tags"] == ["sa_historical_anomaly_v1"]


def test_public_result_masks_restricted_scope_identity_line_and_source_references():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior-restricted-line",
                    "service_id": "svc-1",
                    "source_ref": "prior-restricted-source",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                }
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [
                {
                    "line_ref": "current-restricted-line",
                    "service_id": "svc-1",
                    "source_ref": "current-restricted-source",
                    "speed_mbps": "106",
                    "unit_cost": "10",
                }
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="restricted-account",
        vendor_scope_key="restricted-vendor",
    )

    payload = result.to_dict()
    serialized = str(payload)
    assert "restricted-account" not in serialized
    assert "restricted-vendor" not in serialized
    assert "prior-restricted-line" not in serialized
    assert "prior-restricted-source" not in serialized
    assert "current-restricted-source" not in serialized
    assert payload["findings"][0]["account_scope_key"] != "restricted-account"
    assert payload["findings"][0]["identity_key"] != "service_id:svc-1"


def _period(lines, start, end, watermark, *, sequence=None):
    return ComparisonPeriod(
        period_start=start,
        period_end=end,
        lines=tuple(lines),
        period_sequence=sequence,
        source_manifest_complete=True,
        expected_source_count=1,
        observed_source_count=1,
        watermark_at=watermark,
    )


def test_clean_adjacent_pair_is_a_stable_public_result():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior-1",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "unit_cost": "10.00",
                }
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [
                {
                    "line_ref": "current-1",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "unit_cost": "10.00",
                }
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.data_quality_state == "COMPLETE"
    assert result.status == "COMPLETE"
    assert result.clean is True
    assert result.findings == ()
    assert result.events == ()
    assert result.to_dict()["findings"] == []
    assert result.to_dict()["affects_payment"] is False


def test_missing_and_new_items_are_distinct_public_findings():
    prior = _period(
        [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-01-01",
        "2026-01-31",
        "2026-04-30T00:00:00Z",
        sequence=1,
    )
    current = _period(
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-02-01",
        "2026-02-28",
        "2026-05-29T00:00:00Z",
        sequence=2,
    )

    missing = compare_historical_lines(
        prior,
        _period([], "2026-02-01", "2026-02-28", "2026-05-29T00:00:00Z", sequence=2),
        account_scope_key="a",
        vendor_scope_key="v",
    )
    added = compare_historical_lines(
        _period([], "2026-01-01", "2026-01-31", "2026-04-30T00:00:00Z", sequence=1),
        current,
        account_scope_key="a",
        vendor_scope_key="v",
    )

    assert missing.findings[0].finding_type == "MISSING"
    assert added.findings[0].finding_type == "NEW_ITEM_ADDED"
    assert missing.findings[0].affects_payment is False
    assert added.findings[0].affects_payment is False


def test_speed_and_cost_thresholds_are_strict_and_emit_one_combined_finding():
    cases = (
        ({"speed_mbps": "104.99", "unit_cost": "10"}, False),
        ({"speed_mbps": "105", "unit_cost": "10"}, False),
        ({"speed_mbps": "105.01", "unit_cost": "10"}, True),
        ({"speed_mbps": "100", "unit_cost": "10.0999"}, False),
        ({"speed_mbps": "100", "unit_cost": "10.10"}, False),
        ({"speed_mbps": "100", "unit_cost": "10.1001"}, True),
        ({"speed_mbps": "106", "unit_cost": "10.20"}, True),
    )
    for values, changed in cases:
        result = compare_historical_lines(
            _period(
                [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
                "2026-01-01",
                "2026-01-31",
                "2026-04-30T00:00:00Z",
                sequence=1,
            ),
            _period(
                [{"line_ref": "current-1", "service_id": "svc-1", **values}],
                "2026-02-01",
                "2026-02-28",
                "2026-05-29T00:00:00Z",
                sequence=2,
            ),
            account_scope_key="a",
            vendor_scope_key="v",
        )
        assert bool(result.findings) is changed, values
        if changed:
            assert len(result.findings) == 1
            assert result.findings[0].finding_type == "CHANGE_IN_SPEED_OR_COST"


def test_equal_period_totals_do_not_suppress_line_finding():
    prior = _period(
        [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "100"}],
        "2026-01-01",
        "2026-01-31",
        "2026-04-30T00:00:00Z",
        sequence=1,
    )
    current = _period(
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "100"}],
        "2026-02-01",
        "2026-02-28",
        "2026-05-29T00:00:00Z",
        sequence=2,
    )
    prior = replace(prior, total_amount="100")
    current = replace(current, total_amount="100")

    result = compare_historical_lines(prior, current, account_scope_key="a", vendor_scope_key="v")

    assert [finding.finding_type for finding in result.findings] == ["CHANGE_IN_SPEED_OR_COST"]


def test_completeness_manifest_and_inclusive_watermark_fail_closed():
    prior = _period(
        [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-01-01",
        "2026-01-31",
        "2026-04-30T00:00:00Z",
        sequence=1,
    )
    current = _period(
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-02-01",
        "2026-02-28",
        "2026-05-29T00:00:00Z",
        sequence=2,
    )

    for period, expected in (
        (replace(prior, source_manifest_complete=False), "DATA_PENDING"),
        (replace(prior, expected_source_count=2), "DATA_PENDING"),
        (replace(prior, watermark_at="2026-02-02T23:59:59Z"), "DATA_PENDING"),
    ):
        result = compare_historical_lines(period, current, account_scope_key="a", vendor_scope_key="v")
        assert result.data_quality_state == expected
        assert not result.findings

    exact = compare_historical_lines(
        replace(prior, watermark_at="2026-04-03T00:00:00Z"),
        replace(current, watermark_at="2026-05-03T00:00:00Z"),
        account_scope_key="a",
        vendor_scope_key="v",
    )
    assert exact.data_quality_state == "COMPLETE"


def test_only_adjacent_pair_is_comparable():
    prior = _period([], "2026-01-01", "2026-01-31", "2026-04-30T00:00:00Z", sequence=1)
    current = _period([], "2026-03-01", "2026-03-31", "2026-06-29T00:00:00Z", sequence=3)

    result = compare_historical_lines(prior, current, account_scope_key="a", vendor_scope_key="v")

    assert result.data_quality_state == "INSUFFICIENT_HISTORY"
    assert result.quarantines[0].reason == "periods_are_not_adjacent"


def test_missing_period_sequence_fails_closed_even_when_dates_are_adjacent():
    prior = _period([], "2026-01-01", "2026-01-31", "2026-04-30T00:00:00Z")
    current = _period([], "2026-02-01", "2026-02-28", "2026-05-29T00:00:00Z")

    result = compare_historical_lines(prior, current, account_scope_key="a", vendor_scope_key="v")

    assert result.data_quality_state == "INSUFFICIENT_HISTORY"
    assert result.quarantines[0].reason == "period_sequence_required"


def test_late_data_is_quarantined_without_findings():
    prior = _period(
        [
            {
                "line_ref": "prior-1",
                "service_id": "svc-1",
                "speed_mbps": "100",
                "arrived_at": "2026-05-01T00:00:01Z",
            }
        ],
        "2026-01-01",
        "2026-01-31",
        "2026-02-03T00:00:00Z",
        sequence=1,
    )
    current = _period(
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106"}],
        "2026-02-01",
        "2026-02-28",
        "2026-05-29T00:00:00Z",
        sequence=2,
    )

    result = compare_historical_lines(prior, current, account_scope_key="a", vendor_scope_key="v")

    assert result.data_quality_state == "LATE_DATA_OUTSIDE_WINDOW"
    assert not result.findings
    assert result.quarantines[0].code == "LATE_DATA_OUTSIDE_WINDOW"


def test_line_cap_is_hard_quarantine_at_ten_thousand():
    line = {"line_ref": "line", "service_id": "svc", "speed_mbps": "1", "unit_cost": "1"}
    prior = _period([line] * 5001, "2026-01-01", "2026-01-31", "2026-04-30T00:00:00Z", sequence=1)
    current = _period([line] * 5000, "2026-02-01", "2026-02-28", "2026-05-29T00:00:00Z", sequence=2)

    result = compare_historical_lines(prior, current, account_scope_key="a", vendor_scope_key="v")

    assert result.data_quality_state == "QUARANTINED"
    assert result.quarantines[0].code == "SERVICE_LINE_LIMIT_EXCEEDED"


def test_identity_hierarchy_uses_exact_source_id_then_normalized_composite():
    circuit = compare_historical_lines(
        _period(
            [{"line_ref": "prior", "circuit_id": " CIR-1 ", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [{"line_ref": "current", "circuit_id": "cir-1", "speed_mbps": "106", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )
    composite = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior",
                    "product_type": "Ethernet",
                    "location_a": "New  York",
                    "location_z": "LA",
                    "service_sequence": "1",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                }
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [
                {
                    "line_ref": "current",
                    "product_type": "\uff45thernet",
                    "location_a": "new york",
                    "location_z": "la",
                    "service_sequence": "1",
                    "speed_mbps": "106",
                    "unit_cost": "10",
                }
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )

    assert circuit.findings[0].identity_method == "EXACT_SOURCE_ID"
    assert composite.findings[0].identity_method == "EXACT_NORMALIZED_COMPOSITE"


def test_duplicate_identity_is_quarantined_and_never_produces_a_conclusion():
    result = compare_historical_lines(
        _period(
            [
                {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100"},
                {"line_ref": "prior-2", "service_id": "svc-1", "speed_mbps": "100"},
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )

    assert result.data_quality_state == "AMBIGUOUS_IDENTITY"
    assert not result.findings
    assert result.quarantines[0].code == "AMBIGUOUS_IDENTITY"


def test_colliding_higher_priority_service_id_does_not_fallback_to_composite():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior-1",
                    "service_id": "svc-1",
                    "product_type": "ethernet",
                    "location_a": "a",
                    "location_z": "z1",
                    "service_sequence": "1",
                    "speed_mbps": "100",
                },
                {
                    "line_ref": "prior-2",
                    "service_id": "svc-1",
                    "product_type": "ethernet",
                    "location_a": "a",
                    "location_z": "z2",
                    "service_sequence": "1",
                    "speed_mbps": "100",
                },
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [
                {
                    "line_ref": "current",
                    "service_id": "svc-1",
                    "product_type": "ethernet",
                    "location_a": "a",
                    "location_z": "z1",
                    "service_sequence": "1",
                    "speed_mbps": "106",
                }
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )

    assert result.data_quality_state == "AMBIGUOUS_IDENTITY"
    assert not result.findings
    assert result.quarantines[0].identity_key == "service_id:svc-1"


def test_same_rank_different_source_evidence_is_source_conflict():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior-1",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "source_rank": 1,
                    "source_fingerprint": "a",
                },
                {
                    "line_ref": "prior-2",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "source_rank": 1,
                    "source_fingerprint": "b",
                },
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )

    assert result.data_quality_state == "SOURCE_CONFLICT"
    assert not result.findings


def test_source_rank_selects_preferred_line_before_collision_quarantine():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "preferred",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "source_rank": 1,
                    "source_fingerprint": "preferred",
                },
                {
                    "line_ref": "fallback",
                    "service_id": "svc-1",
                    "speed_mbps": "99",
                    "source_rank": 2,
                    "source_fingerprint": "fallback",
                },
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [{"line_ref": "current", "service_id": "svc-1", "speed_mbps": "106", "source_rank": 2}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )

    assert result.findings[0].previous_speed_mbps == 100
    assert result.data_quality_state == "COMPLETE"


def test_missing_identity_and_metrics_are_unavailable_evidence():
    missing_identity = compare_historical_lines(
        _period(
            [{"line_ref": "prior", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [{"line_ref": "current", "speed_mbps": "106", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )
    missing_metric = compare_historical_lines(
        _period(
            [{"line_ref": "prior", "service_id": "svc-1", "speed_mbps": "100"}],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [{"line_ref": "current", "service_id": "svc-1", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )

    assert missing_identity.data_quality_state == "UNAVAILABLE_EVIDENCE"
    assert missing_metric.data_quality_state == "UNAVAILABLE_EVIDENCE"
    assert not missing_identity.findings
    assert not missing_metric.findings


def test_currency_mismatch_is_data_pending_and_never_compared():
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10", "currency": "USD"}],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [{"line_ref": "current", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10", "currency": "EUR"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )

    assert result.data_quality_state == "DATA_PENDING"
    assert not result.findings


def test_decimal_outputs_are_quantized_and_one_finding_carries_both_deltas():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior",
                    "service_id": "svc-1",
                    "speed_mbps": "100.004",
                    "unit_cost": "10.00004",
                }
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
            sequence=1,
        ),
        _period(
            [
                {
                    "line_ref": "current",
                    "service_id": "svc-1",
                    "speed_mbps": "106.005",
                    "unit_cost": "10.10014",
                }
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
            sequence=2,
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )
    finding = result.findings[0]

    assert finding.speed_delta_mbps == Decimal("6.01")
    assert finding.unit_cost_delta == Decimal("0.1001")
    assert finding.severity == "HIGH"
    assert finding.affects_payment is False
    assert finding.to_dict()["speed_delta_mbps"] == "6.01"
    assert result.to_dict()["affects_payment"] is False


def test_replay_reordering_and_concurrent_calls_have_identical_public_output():
    prior_lines = [
        {"line_ref": "prior-2", "service_id": "svc-2", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
    ]
    current_lines = [
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        {"line_ref": "current-2", "service_id": "svc-2", "speed_mbps": "107", "unit_cost": "10"},
    ]
    prior = _period(prior_lines, "2026-01-01", "2026-01-31", "2026-04-30T00:00:00Z", sequence=1)
    current = _period(current_lines, "2026-02-01", "2026-02-28", "2026-05-29T00:00:00Z", sequence=2)
    replay = compare_historical_lines(
        replace(prior, lines=tuple(reversed(prior.lines))),
        replace(current, lines=tuple(reversed(current.lines))),
        account_scope_key="a",
        vendor_scope_key="v",
    )
    baseline = compare_historical_lines(prior, current, account_scope_key="a", vendor_scope_key="v")

    with ThreadPoolExecutor(max_workers=4) as pool:
        concurrent = list(
            pool.map(
                lambda _: compare_historical_lines(
                    prior,
                    current,
                    account_scope_key="a",
                    vendor_scope_key="v",
                ).to_dict(),
                range(4),
            )
        )

    assert replay.to_dict() == baseline.to_dict()
    assert all(item == baseline.to_dict() for item in concurrent)
    assert len({finding.finding_id for finding in baseline.findings}) == len(baseline.findings)
    assert len({event.idempotency_key for event in baseline.events}) == len(baseline.events)


def test_mapping_input_supports_manifest_aliases_and_explicit_run_id_without_random_ids():
    prior = {
        "start": "2026-01-01",
        "end": "2026-01-31",
        "period_sequence": 1,
        "manifest": {"complete": True, "expected": 1, "observed": 1},
        "watermark": "2026-04-30T00:00:00Z",
        "lines": [{"line_id": "prior", "service_id": "svc-1", "speed": "100", "cost": "10"}],
    }
    current = {
        "start": "2026-02-01",
        "end": "2026-02-28",
        "period_sequence": 2,
        "manifest": {"complete": True, "expected": 1, "observed": 1},
        "watermark": "2026-05-29T00:00:00Z",
        "lines": [{"line_id": "current", "service_id": "svc-1", "speed": "106", "cost": "10"}],
    }

    one = compare_historical_lines(prior, current, account_scope_key="a", vendor_scope_key="v", run_id="run-a")
    two = compare_historical_lines(prior, current, account_scope_key="a", vendor_scope_key="v", run_id="run-b")

    assert one.data_quality_state == "COMPLETE"
    assert one.findings[0].comparison_run_id == "run-a"
    assert one.findings[0].finding_id == two.findings[0].finding_id
    assert one.events[0].idempotency_key == two.events[0].idempotency_key


def test_missing_pair_scope_and_malformed_measurements_fail_closed():
    current = _period(
        [{"line_ref": "current", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-02-01",
        "2026-02-28",
        "2026-05-29T00:00:00Z",
        sequence=2,
    )
    missing = compare_historical_lines(None, current, account_scope_key="a", vendor_scope_key="v")
    missing_scope = compare_historical_lines(None, current)

    assert missing.data_quality_state == "INSUFFICIENT_HISTORY"
    assert missing_scope.data_quality_state == "UNAVAILABLE_EVIDENCE"
    with pytest.raises(ComparatorInputError, match="must be numeric"):
        compare_historical_lines(
            _period(
                [{"line_ref": "prior", "service_id": "svc-1", "speed_mbps": "not-a-number"}],
                "2026-01-01",
                "2026-01-31",
                "2026-04-30T00:00:00Z",
                sequence=1,
            ),
            current,
            account_scope_key="a",
            vendor_scope_key="v",
        )
    with pytest.raises(ComparatorInputError, match="must not be negative"):
        compare_historical_lines(
            _period(
                [{"line_ref": "prior", "service_id": "svc-1", "speed_mbps": "-1"}],
                "2026-01-01",
                "2026-01-31",
                "2026-04-30T00:00:00Z",
                sequence=1,
            ),
            current,
            account_scope_key="a",
            vendor_scope_key="v",
        )


@pytest.mark.parametrize("field_name", ["period_sequence", "expected_source_count", "observed_source_count"])
def test_fractional_integer_metadata_is_rejected(field_name):
    values = {
        "period_sequence": 1,
        "expected_source_count": 1,
        "observed_source_count": 1,
    }
    values[field_name] = 1.5
    period = {
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "period_sequence": values["period_sequence"],
        "source_manifest_complete": True,
        "expected_source_count": values["expected_source_count"],
        "observed_source_count": values["observed_source_count"],
        "watermark_at": "2026-04-30T00:00:00Z",
        "lines": [],
    }
    with pytest.raises(ComparatorInputError, match="integer"):
        ComparisonPeriod(**period)


def test_fractional_line_limit_is_rejected():
    with pytest.raises(ComparatorInputError, match="integer"):
        compare_historical_lines(
            None,
            None,
            account_scope_key="a",
            vendor_scope_key="v",
            max_service_lines=1.5,
        )


def test_fractional_source_rank_is_rejected():
    with pytest.raises(ComparatorInputError, match="integer"):
        HistoricalLine(line_ref="line", source_rank=1.5)


def test_malformed_period_date_is_rejected_without_prefix_coercion():
    with pytest.raises(ComparatorInputError, match="period date"):
        ComparisonPeriod(period_start="2026-01-01-not-a-date", period_end="2026-01-31")
