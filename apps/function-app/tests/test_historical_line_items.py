from decimal import Decimal
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.shared import ConfigError
from src.functions.historical_line_items import (
    AtomicCommitError,
    HistoricalLedger,
    HistoricalOrchestrator,
    HistoricalInputError,
    SnowflakeHistoricalLedger,
    compare_historical_lines,
    historical_enabled,
    mask_scope_ref,
    project_historical_finding_row,
    run_historical_comparison,
    validate_output,
)


def _compare(prior_line, current_line, **period_kwargs):
    prior_lines = [] if prior_line is None else [prior_line]
    current_lines = [] if current_line is None else [current_line]
    prior_period = {
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "period_sequence": 1,
        "source_manifest_complete": True,
        "expected_source_count": 1,
        "observed_source_count": 1,
        "watermark_at": "2026-02-03T00:00:00Z",
        "lines": prior_lines,
    }
    current_period = {
        "period_start": "2026-02-01",
        "period_end": "2026-02-28",
        "period_sequence": 2,
        "source_manifest_complete": True,
        "expected_source_count": 1,
        "observed_source_count": 1,
        "watermark_at": "2026-05-31T00:00:00Z",
        "lines": current_lines,
    }
    return compare_historical_lines(
        prior_period,
        current_period,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
        **period_kwargs,
    )


def _period(lines, start, end, watermark):
    sequence_by_start = {"2026-01-01": 1, "2026-02-01": 2, "2026-03-01": 3}
    return {
        "period_start": start,
        "period_end": end,
        "period_sequence": sequence_by_start.get(start),
        "source_manifest_complete": True,
        "expected_source_count": 1,
        "observed_source_count": 1,
        "watermark_at": watermark,
        "lines": lines,
    }


def test_clean_adjacent_pair_returns_no_findings_and_no_events():
    prior = [
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10.00",
            "currency": "USD",
        }
    ]
    current = [
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10.00",
            "currency": "USD",
        }
    ]

    result = compare_historical_lines(
        _period(prior, "2026-01-01", "2026-01-31", "2026-02-03T00:00:00Z"),
        _period(current, "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z"),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        prior_period_sequence=1,
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
        current_period_sequence=2,
        prior_source_manifest_complete=True,
        current_source_manifest_complete=True,
        prior_expected_source_count=1,
        current_expected_source_count=1,
        prior_observed_source_count=1,
        current_observed_source_count=1,
        prior_watermark_at="2026-02-03T00:00:00Z",
        current_watermark_at="2026-05-31T00:00:00Z",
    )

    assert result.data_quality_state == "COMPLETE"
    assert result.findings == ()
    assert result.events == ()
    assert result.account_scope_key == "account-a"
    assert result.vendor_scope_key == "vendor-a"
    assert result.speed_tolerance == Decimal("5.00")


def test_negative_adjustments_do_not_block_service_comparison():
    prior = [
        {
            "line_ref": "prior-service",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10.00",
            "currency": "USD",
        },
        {
            "line_ref": "prior-credit",
            "service_id": "svc-1",
            "line_class": "ADJUSTMENT",
            "unit_cost": "-5.00",
            "currency": "USD",
        },
    ]
    current = [
        {
            "line_ref": "current-service",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10.00",
            "currency": "USD",
        },
        {
            "line_ref": "current-credit",
            "service_id": "svc-1",
            "line_class": "ADJUSTMENT",
            "unit_cost": "-5.00",
            "currency": "USD",
        },
    ]

    result = compare_historical_lines(
        _period(prior, "2026-01-01", "2026-01-31", "2026-02-03T00:00:00Z"),
        _period(current, "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z"),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.data_quality_state == "COMPLETE"
    assert result.findings == ()
    assert result.quarantines == ()


def test_negative_service_cost_is_rejected():
    with pytest.raises(HistoricalInputError, match="unit_cost must not be negative"):
        _compare(
            {
                "line_ref": "prior-service",
                "service_id": "svc-1",
                "speed_mbps": "100",
                "unit_cost": "-5.00",
            },
            {
                "line_ref": "current-service",
                "service_id": "svc-1",
                "speed_mbps": "100",
                "unit_cost": "10.00",
            },
        )


def test_missing_and_new_items_are_distinct_findings():
    missing = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        None,
    )
    added = _compare(
        None,
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
    )

    assert missing.findings[0].finding_type == "MISSING"
    assert added.findings[0].finding_type == "NEW_ITEM_ADDED"
    assert missing.findings[0].rule_code == "SA-HIST-MISSING-1"
    assert added.findings[0].rule_code == "SA-HIST-NEW-1"
    assert missing.findings[0].severity == "MEDIUM"
    assert added.findings[0].severity == "MEDIUM"
    assert missing.events[0].payload["affects_payment"] is False
    assert added.events[0].payload["affects_payment"] is False
    assert missing.events[0].to_dict()["tags"] == ["sa_historical_anomaly_v1"]
    assert added.events[0].to_dict()["tags"] == ["sa_historical_anomaly_v1"]


def test_historical_result_includes_finance_summary():
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "100.00"}],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ) | {"total_amount": "462231.00", "currency": "USD"},
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "125.00"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ) | {"total_amount": "487231.00", "currency": "USD"},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
    )

    assert result.to_dict()["finance_summary"] == {
        "currency": "USD",
        "invoice_total": "487231.00",
        "line_items_analyzed": 1,
        "anomalies_detected": 1,
        "potential_financial_impact": "25.00",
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


def test_historical_finance_summary_separates_underbilling():
    result = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "125.00",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "100.00",
        },
    )

    summary = result.to_dict()["finance_summary"]

    assert summary["potential_financial_impact"] == "0.00"
    assert summary["potential_underbilling"] == "25.00"


def test_historical_finance_summary_does_not_claim_reduction_for_pending_data():
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "100.00"}],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "125", "unit_cost": "125.00"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ) | {"source_manifest_complete": False},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    summary = result.to_dict()["finance_summary"]

    assert result.data_quality_state == "DATA_PENDING"
    assert summary["review_population_reduction_count"] == 0
    assert summary["review_population_reduction_percent"] == "0.00"
    assert summary["review_population_after"] is None
    assert "unavailable" in summary["review_population_reduction_statement"]


def test_historical_line_model_preserves_charge_type_and_excludes_nrc():
    from src.functions.historical_line_items import HistoricalLine

    nrc = HistoricalLine.from_value(
        {
            "line_ref": "nrc",
            "service_id": "svc-1",
            "charge_type": "NRC",
            "unit_cost": "50.00",
        }
    )

    assert nrc.charge_type == "NRC"


def test_historical_source_line_persistence_carries_charge_type():
    from src.functions import historical_line_items as module

    assert "CHARGE_TYPE" in module._SOURCE_LINE_VALUE_COLUMNS
    assert "CHARGE_TYPE = source.CHARGE_TYPE" in module._SOURCE_LINE_MERGE_SQL


def test_historical_charge_type_column_has_forward_migration():
    migration = (
        Path(__file__).resolve().parents[3]
        / "db"
        / "migrations"
        / "V1.0.43__historical_charge_type.sql"
    )
    assert "ADD COLUMN IF NOT EXISTS CHARGE_TYPE VARCHAR" in migration.read_text(
        encoding="utf-8"
    ).upper()


def test_historical_comparison_excludes_nrc_from_monthly_service_findings():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "mrc-prior",
                    "service_id": "svc-1",
                    "charge_type": "MRC",
                    "speed_mbps": "100",
                    "unit_cost": "100.00",
                },
                {
                    "line_ref": "nrc-prior",
                    "service_id": "svc-1",
                    "charge_type": "NRC",
                    "unit_cost": "500.00",
                },
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [
                {
                    "line_ref": "mrc-current",
                    "service_id": "svc-1",
                    "charge_type": "MRC",
                    "speed_mbps": "100",
                    "unit_cost": "100.00",
                },
                {
                    "line_ref": "nrc-current",
                    "service_id": "svc-1",
                    "charge_type": "NRC",
                    "unit_cost": "900.00",
                },
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.findings == ()
    assert result.quarantines == ()


def test_colliding_service_id_does_not_fallback_to_a_lower_identity_tier():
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
            "2026-02-03T00:00:00Z",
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
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="a",
        vendor_scope_key="v",
    )

    assert result.data_quality_state == "AMBIGUOUS_IDENTITY"
    assert not result.findings
    assert result.quarantines[0].identity_key == "service_id:svc-1"


def test_fractional_period_metadata_is_rejected():
    with pytest.raises(HistoricalInputError, match="integer"):
        compare_historical_lines(
            {
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
                "period_sequence": 1.5,
                "lines": [],
            },
            {
                "period_start": "2026-02-01",
                "period_end": "2026-02-28",
                "period_sequence": 2,
                "lines": [],
            },
            account_scope_key="a",
            vendor_scope_key="v",
        )


def test_speed_and_cost_tolerances_are_strict_and_combined():
    cases = (
        ("speed-below", {"speed_mbps": "104.99", "unit_cost": "10"}, False),
        ("speed-exact", {"speed_mbps": "105", "unit_cost": "10"}, False),
        ("speed-above", {"speed_mbps": "105.01", "unit_cost": "10"}, True),
        ("cost-below", {"speed_mbps": "100", "unit_cost": "10.0999"}, False),
        ("cost-exact", {"speed_mbps": "100", "unit_cost": "10.10"}, False),
        ("cost-above", {"speed_mbps": "100", "unit_cost": "10.1001"}, True),
        ("combined", {"speed_mbps": "106", "unit_cost": "10.20"}, True),
    )

    for label, values, changed in cases:
        result = _compare(
            {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
            {"line_ref": "current-1", "service_id": "svc-1", **values},
        )
        assert bool(result.findings) is changed, label
        if changed:
            assert len(result.findings) == 1, label
            assert result.findings[0].finding_type == "CHANGE_IN_SPEED_OR_COST", label


def test_equal_invoice_totals_do_not_suppress_line_finding():
    result = compare_historical_lines(
        {
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "period_sequence": 1,
            "total_amount": "100",
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
            "watermark_at": "2026-02-04T00:00:00Z",
            "lines": [
                {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "100"}
            ],
        },
        {
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "period_sequence": 2,
            "total_amount": "100",
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
            "watermark_at": "2026-05-31T00:00:00Z",
            "lines": [
                {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "100"}
            ],
        },
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert [finding.finding_type for finding in result.findings] == ["CHANGE_IN_SPEED_OR_COST"]


def test_historical_processing_is_fail_closed_and_disabled_by_default(monkeypatch):
    monkeypatch.delenv("SA_HIST_ENABLED", raising=False)
    disabled = run_historical_comparison(
        [{"line_ref": "prior-1", "service_id": "svc-1"}],
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100"}],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert historical_enabled() is False
    assert disabled.data_quality_state == "DISABLED"
    assert disabled.findings == ()
    assert disabled.events == ()

    explicit_override = run_historical_comparison(
        [{"line_ref": "prior-1", "service_id": "svc-1"}],
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100"}],
        enabled=True,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )
    assert explicit_override.data_quality_state == "DISABLED"


def test_invalid_enablement_value_is_disabled_and_explicit_true_runs(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "not-a-boolean")
    assert historical_enabled() is False
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")
    assert historical_enabled() is True
    result = HistoricalOrchestrator().process(
        [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        prior_period_sequence=1,
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
        current_period_sequence=2,
        prior_source_manifest_complete=True,
        current_source_manifest_complete=True,
        prior_expected_source_count=1,
        current_expected_source_count=1,
        prior_observed_source_count=1,
        current_observed_source_count=1,
        prior_watermark_at="2026-02-03T00:00:00Z",
        current_watermark_at="2026-05-31T00:00:00Z",
    )
    assert result.findings[0].finding_type == "CHANGE_IN_SPEED_OR_COST"


def test_staged_period_pair_id_preserves_snowflake_identifier(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")

    result = run_historical_comparison(
        [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
        enabled=True,
        period_pair_id="hp_ABC_def-123",
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        prior_period_sequence=1,
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
        current_period_sequence=2,
        prior_source_manifest_complete=True,
        current_source_manifest_complete=True,
        prior_expected_source_count=1,
        current_expected_source_count=1,
        prior_observed_source_count=1,
        current_observed_source_count=1,
        prior_watermark_at="2026-02-03T00:00:00Z",
        current_watermark_at="2026-05-31T00:00:00Z",
    )

    assert result.period_pair_id == "hp_ABC_def-123"


def test_ledger_commit_is_idempotent_atomic_and_outbox_deduplicated():
    ledger = HistoricalLedger()
    result = _compare(
        {
            "line_ref": "prior-1",
            "source_ref": "restricted-prior-source",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
        },
        {
            "line_ref": "current-1",
            "source_ref": "restricted-current-source",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_cost": "10",
        },
    )
    committed = ledger.commit(result)
    replayed = ledger.commit(result)

    assert replayed == committed
    assert len(ledger.findings) == 1
    assert len(ledger.outbox) == 1
    ledger.acknowledge(committed.findings[0].finding_id, owner_role="reviewer", comment="reviewed")
    replay_after_review = ledger.commit(result)
    assert replay_after_review.findings[0].review_status == "ACKNOWLEDGED"
    assert replay_after_review.findings[0].review_comment == "reviewed"
    with pytest.raises(RuntimeError):
        ledger.commit(replace(result, run_id="run-failure"), failure_at="finding_persistence")
    assert len(ledger.findings) == 1
    assert len(ledger.outbox) == 1


def test_ledger_preserves_review_state_when_late_source_supersedes_finding():
    ledger = HistoricalLedger()
    first = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "source_fingerprint": "old",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_cost": "10",
            "source_fingerprint": "old-current",
        },
        run_id="run-first",
    )
    ledger.commit(first)
    old_id = first.findings[0].finding_id
    ledger.acknowledge(old_id, owner_role="reviewer", comment="checked")
    second = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "source_fingerprint": "new",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "107",
            "unit_cost": "10",
            "source_fingerprint": "new-current",
        },
        run_id="run-second",
    )
    ledger.commit(second)

    current = ledger.findings[second.findings[0].finding_id]
    assert ledger.findings[old_id].review_status == "SUPERSEDED"
    old_event = next(event for event in ledger.outbox.values() if event.finding_id == old_id)
    assert old_event.state == "SUPERSEDED"
    assert current.review_status == "ACKNOWLEDGED"
    assert current.review_owner_role == "reviewer"
    assert current.review_comment == "checked"
    assert current.supersedes_finding_id == old_id


def test_ledger_preserves_review_state_when_same_finding_replays_under_new_run():
    ledger = HistoricalLedger()
    first = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id="run-first",
    )
    ledger.commit(first)
    finding_id = first.findings[0].finding_id
    ledger.acknowledge(finding_id, owner_role="reviewer", comment="checked")

    replay = replace(first, run_id="run-second")
    ledger.commit(replay)

    finding = ledger.findings[finding_id]
    assert finding.review_status == "ACKNOWLEDGED"
    assert finding.review_owner_role == "reviewer"
    assert finding.review_comment == "checked"


def test_output_projection_is_allowlisted_and_redacted():
    result = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "source_ref": "restricted-source-ref",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_cost": "10",
            "source_ref": "restricted-current-ref",
        },
    )
    output = result.projected_findings()[0]

    assert validate_output(output) is True
    assert output["affects_payment"] is False
    assert "raw_invoice" not in output
    assert output["prior_source_ref"] != "restricted-source-ref"
    assert output["current_source_ref"] != "restricted-current-ref"
    assert output["line_ref"] != "current-1"
    assert output["identity"]["key"] != "service_id:svc-1"


def test_persisted_public_projection_rejects_unmasked_source_references():
    result = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "source_ref": "restricted-prior-ref",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_cost": "10",
            "source_ref": "restricted-current-ref",
        },
    )

    output = project_historical_finding_row(
        result.findings[0].to_dict(),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        source_refs_are_masked=True,
    )

    assert output["prior_source_ref"] != "restricted-prior-ref"
    assert output["current_source_ref"] != "restricted-current-ref"


def test_output_validator_rejects_unmasked_source_references():
    result = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "source_ref": "restricted-prior-ref",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_cost": "10",
            "source_ref": "restricted-current-ref",
        },
    )
    output = result.findings[0].output_dict()
    output["prior_source_ref"] = "restricted-prior-ref"

    with pytest.raises(HistoricalInputError, match="masked source reference"):
        validate_output(output)


def test_identity_hierarchy_uses_circuit_then_normalized_composite():
    circuit_result = _compare(
        {"line_ref": "prior-1", "circuit_id": "CIR-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "circuit_id": " cir-1 ", "speed_mbps": "106", "unit_cost": "10"},
    )
    composite_result = _compare(
        {
            "line_ref": "prior-1",
            "product_type": "Ethernet",
            "location_a": "New  York",
            "location_z": "LA",
            "service_sequence": "1",
            "speed_mbps": "100",
            "unit_cost": "10",
        },
        {
            "line_ref": "current-1",
            "product_type": "\uff45thernet",
            "location_a": "new york",
            "location_z": "la",
            "service_sequence": "1",
            "speed_mbps": "106",
            "unit_cost": "10",
        },
    )

    assert circuit_result.findings[0].identity_method == "EXACT_SOURCE_ID"
    assert composite_result.findings[0].identity_method == "EXACT_NORMALIZED_COMPOSITE"


def test_duplicate_and_source_conflict_are_quarantined_without_final_conclusions():
    duplicate = compare_historical_lines(
        _period(
            [
                {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100"},
                {"line_ref": "prior-2", "service_id": "svc-1", "speed_mbps": "100"},
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
    )
    conflict = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior-1",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "source_fingerprint": "a",
                    "effective_at": "2026-01-01T00:00:00Z",
                },
                {
                    "line_ref": "prior-2",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "source_fingerprint": "b",
                    "effective_at": "2026-01-02T00:00:00Z",
                },
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
    )

    assert duplicate.data_quality_state == "AMBIGUOUS_IDENTITY"
    assert not duplicate.findings
    assert conflict.data_quality_state == "SOURCE_CONFLICT"
    assert not conflict.findings
    assert conflict.quarantines[0].candidate_count == 2
    assert len(conflict.quarantines[0].candidate_summaries) == 2
    assert all("source_ref" not in summary for summary in conflict.quarantines[0].candidate_summaries)


def test_mixed_quarantine_preserves_findings_from_other_identities():
    prior = _period(
        [
            {
                "line_ref": "conflict-prior-a",
                "service_id": "svc-conflict",
                "source_ref": "source-a",
                "source_fingerprint": "fingerprint-a",
                "speed_mbps": "100",
            },
            {
                "line_ref": "conflict-prior-b",
                "service_id": "svc-conflict",
                "source_ref": "source-b",
                "source_fingerprint": "fingerprint-b",
                "speed_mbps": "100",
            },
            {
                "line_ref": "change-prior",
                "service_id": "svc-change",
                "speed_mbps": "100",
            },
        ],
        "2026-01-01",
        "2026-01-31",
        "2026-02-03T00:00:00Z",
    )
    current = _period(
        [
            {
                "line_ref": "conflict-current",
                "service_id": "svc-conflict",
                "source_ref": "source-current",
                "source_fingerprint": "fingerprint-current",
                "speed_mbps": "100",
            },
            {
                "line_ref": "change-current",
                "service_id": "svc-change",
                "speed_mbps": "106",
            },
        ],
        "2026-02-01",
        "2026-02-28",
        "2026-05-31T00:00:00Z",
    )

    result = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.data_quality_state == "SOURCE_CONFLICT"
    assert len(result.findings) == 1
    assert result.findings[0].finding_type == "CHANGE_IN_SPEED_OR_COST"
    assert len(result.events) == 1
    ledger = HistoricalLedger()
    committed = ledger.commit(result)
    assert len(committed.findings) == 1
    assert len(ledger.outbox) == 1


def test_duplicate_line_refs_are_quarantined_without_losing_independent_findings():
    result = compare_historical_lines(
        _period(
            [
                {"line_ref": "duplicate", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
                {"line_ref": "duplicate", "service_id": "svc-2", "speed_mbps": "100", "unit_cost": "10"},
                {"line_ref": "independent", "service_id": "svc-3", "speed_mbps": "100", "unit_cost": "10"},
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [
                {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
                {"line_ref": "current-2", "service_id": "svc-2", "speed_mbps": "100", "unit_cost": "10"},
                {"line_ref": "current-3", "service_id": "svc-3", "speed_mbps": "106", "unit_cost": "10"},
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert any(item.code == "DUPLICATE_LINE_REF" for item in result.quarantines)
    assert [finding.identity_key for finding in result.findings] == ["service_id:svc-3"]


def test_zero_finding_pair_reconciles_active_findings_and_outbox():
    ledger = HistoricalLedger()
    finding_result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id="pair-with-finding",
    )
    ledger.commit(finding_result)
    finding_id = finding_result.findings[0].finding_id

    clean_result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        run_id="pair-clean",
    )
    persisted = ledger.commit(clean_result)

    assert persisted.findings == ()
    assert persisted.events == ()
    assert ledger.findings[finding_id].review_status == "SUPERSEDED"
    assert next(event for event in ledger.outbox.values() if event.finding_id == finding_id).state == "SUPERSEDED"


def test_trusted_finding_replay_reconciles_only_findings_absent_from_current_result():
    ledger = HistoricalLedger()
    first = compare_historical_lines(
        _period(
            [
                {"line_ref": "prior-a", "service_id": "svc-a", "speed_mbps": "100", "unit_cost": "10"},
                {"line_ref": "prior-b", "service_id": "svc-b", "speed_mbps": "100", "unit_cost": "10"},
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [
                {"line_ref": "current-a", "service_id": "svc-a", "speed_mbps": "106", "unit_cost": "10"},
                {"line_ref": "current-b", "service_id": "svc-b", "speed_mbps": "106", "unit_cost": "10"},
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="mixed-finding-v1",
    )
    ledger.commit(first)
    finding_ids = {finding.identity_key: finding.finding_id for finding in first.findings}

    second = _compare(
        {"line_ref": "prior-b", "service_id": "svc-b", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-b", "service_id": "svc-b", "speed_mbps": "106", "unit_cost": "10"},
        run_id="mixed-finding-v2",
    )
    persisted = ledger.commit(second)

    assert {finding.finding_id for finding in persisted.findings} == {finding_ids["service_id:svc-b"]}
    assert ledger.findings[finding_ids["service_id:svc-a"]].review_status == "SUPERSEDED"
    assert ledger.findings[finding_ids["service_id:svc-b"]].review_status == "OPEN"
    assert next(
        event for event in ledger.outbox.values() if event.finding_id == finding_ids["service_id:svc-a"]
    ).state == "SUPERSEDED"
    assert next(
        event for event in ledger.outbox.values() if event.finding_id == finding_ids["service_id:svc-b"]
    ).state == "PENDING"


def test_trusted_clean_zero_reconciles_all_findings_from_the_authoritative_pair():
    ledger = HistoricalLedger()
    finding_result = compare_historical_lines(
        _period(
            [
                {"line_ref": "prior-a", "service_id": "svc-a", "speed_mbps": "100", "unit_cost": "10"},
                {"line_ref": "prior-b", "service_id": "svc-b", "speed_mbps": "100", "unit_cost": "10"},
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [
                {"line_ref": "current-a", "service_id": "svc-a", "speed_mbps": "106", "unit_cost": "10"},
                {"line_ref": "current-b", "service_id": "svc-b", "speed_mbps": "106", "unit_cost": "10"},
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="mixed-clean-v1",
    )
    ledger.commit(finding_result)

    clean_result = compare_historical_lines(
        _period(
            [
                {"line_ref": "prior-a", "service_id": "svc-a", "speed_mbps": "100", "unit_cost": "10"},
                {"line_ref": "prior-b", "service_id": "svc-b", "speed_mbps": "100", "unit_cost": "10"},
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [
                {"line_ref": "current-a", "service_id": "svc-a", "speed_mbps": "100", "unit_cost": "10"},
                {"line_ref": "current-b", "service_id": "svc-b", "speed_mbps": "100", "unit_cost": "10"},
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="mixed-clean-v2",
    )
    ledger.commit(clean_result)

    assert all(finding.review_status == "SUPERSEDED" for finding in ledger.findings.values())
    assert all(event.state == "SUPERSEDED" for event in ledger.outbox.values())


@pytest.mark.parametrize("untrusted_state", ("DATA_PENDING", "SOURCE_CONFLICT", "LATE_DATA_OUTSIDE_WINDOW"))
def test_untrusted_zero_finding_pair_preserves_active_findings_and_outbox(untrusted_state):
    ledger = HistoricalLedger()
    finding_result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id=f"untrusted-finding-{untrusted_state}",
    )
    ledger.commit(finding_result)
    finding_id = finding_result.findings[0].finding_id

    prior = _period(
        [
            {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        ],
        "2026-01-01",
        "2026-01-31",
        "2026-02-03T00:00:00Z",
    )
    current = _period(
        [
            {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        ],
        "2026-02-01",
        "2026-02-28",
        "2026-05-31T00:00:00Z",
    )
    if untrusted_state == "DATA_PENDING":
        prior = {**prior, "source_manifest_complete": False}
    elif untrusted_state == "SOURCE_CONFLICT":
        prior = {
            **prior,
            "lines": [
                {
                    "line_ref": "prior-a",
                    "service_id": "svc-1",
                    "source_fingerprint": "source-a",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                },
                {
                    "line_ref": "prior-b",
                    "service_id": "svc-1",
                    "source_fingerprint": "source-b",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                },
            ],
        }
    else:
        prior = {
            **prior,
            "lines": [
                {
                    "line_ref": "prior-1",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                    "arrived_at": "2026-05-10T00:00:00Z",
                }
            ],
        }

    untrusted = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id=f"untrusted-zero-{untrusted_state}",
    )

    assert untrusted.data_quality_state == untrusted_state
    assert not untrusted.findings
    ledger.commit(untrusted)

    assert ledger.findings[finding_id].review_status == "OPEN"
    assert next(event for event in ledger.outbox.values() if event.finding_id == finding_id).state == "PENDING"


def test_finding_can_become_current_again_after_a_zero_finding_reconciliation():
    ledger = HistoricalLedger()
    first = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id="recovery-finding",
    )
    ledger.commit(first)
    clean = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        run_id="recovery-clean",
    )
    ledger.commit(clean)
    recovered = ledger.commit(
        _compare(
            {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
            {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
            run_id="recovery-again",
        )
    )

    assert recovered.findings[0].review_status == "OPEN"
    recovered_event = next(
        event for event in ledger.outbox.values() if event.finding_id == recovered.findings[0].finding_id
    )
    assert recovered_event.state == "PENDING"


def test_preferred_source_rank_wins_before_identity_collision_quarantine():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior-preferred",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "source_rank": 1,
                    "source_fingerprint": "preferred",
                },
                {
                    "line_ref": "prior-fallback",
                    "service_id": "svc-1",
                    "speed_mbps": "99",
                    "source_rank": 2,
                    "source_fingerprint": "fallback",
                },
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [
                {
                    "line_ref": "current-1",
                    "service_id": "svc-1",
                    "speed_mbps": "106",
                    "source_rank": 2,
                    "source_fingerprint": "current",
                }
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.data_quality_state == "COMPLETE"
    assert result.findings[0].previous_speed_mbps == Decimal("100.00")


def test_source_rank_defaults_to_lowest_approved_precedence():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior-invoice",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "source_rank": 1,
                },
                {
                    "line_ref": "prior-unclassified",
                    "service_id": "svc-1",
                    "speed_mbps": "99",
                },
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [
                {
                    "line_ref": "current-1",
                    "service_id": "svc-1",
                    "speed_mbps": "106",
                    "source_rank": 2,
                }
            ],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.findings[0].previous_speed_mbps == Decimal("100.00")


def test_manifest_watermark_and_history_states_fail_closed(monkeypatch):
    pending = compare_historical_lines(
        {
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "period_sequence": 1,
            "source_manifest_complete": False,
            "lines": [{"line_ref": "prior-1", "service_id": "svc-1"}],
        },
        {
            "period_start": "2026-02-01",
            "period_end": "2026-02-28",
            "period_sequence": 2,
            "lines": [{"line_ref": "current-1", "service_id": "svc-1"}],
        },
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")
    missing_history = run_historical_comparison(
        None,
        [{"line_ref": "current-1", "service_id": "svc-1"}],
        enabled=True,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )
    non_adjacent = compare_historical_lines(
        {"period_sequence": 1, "period_start": "2026-01-01", "period_end": "2026-01-31", "lines": []},
        {"period_sequence": 3, "period_start": "2026-03-01", "period_end": "2026-03-31", "lines": []},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert pending.data_quality_state == "DATA_PENDING"
    assert missing_history.data_quality_state == "INSUFFICIENT_HISTORY"
    assert non_adjacent.data_quality_state == "INSUFFICIENT_HISTORY"


def test_period_gap_without_adjacent_sequence_is_insufficient_history():
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
            "2026-03-01",
            "2026-03-31",
            "2026-06-29T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.data_quality_state == "INSUFFICIENT_HISTORY"
    assert not result.findings


def test_missing_period_sequence_fails_closed_even_when_dates_are_adjacent():
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
        )
        | {"period_sequence": None},
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-29T00:00:00Z",
        )
        | {"period_sequence": None},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.data_quality_state == "INSUFFICIENT_HISTORY"
    assert result.quarantines[0].reason == "period_sequence_required"


def test_period_sequence_values_are_normalized_before_adjacency_check():
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-01-01",
            "2026-01-31",
            "2026-04-30T00:00:00Z",
        )
        | {"period_sequence": "1"},
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        )
        | {"period_sequence": "2"},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.data_quality_state == "COMPLETE"
    assert not result.findings


def test_completeness_is_explicit_and_watermark_boundary_is_inclusive():
    incomplete = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
    )
    assert incomplete.data_quality_state == "COMPLETE"

    no_manifest = compare_historical_lines(
        [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        prior_period_sequence=1,
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
        current_period_sequence=2,
    )
    assert no_manifest.data_quality_state == "DATA_PENDING"

    at_boundary = compare_historical_lines(
        _period(
            [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )
    assert at_boundary.data_quality_state == "COMPLETE"


def test_quantization_rejects_negative_values_and_signed_deltas_are_decimal_safe():
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100.004", "unit_cost": "10.00004"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106.005", "unit_cost": "10.10014"},
    )
    finding = result.findings[0]
    assert finding.speed_delta_mbps == Decimal("6.01")
    assert finding.unit_cost_delta == Decimal("0.1001")
    assert finding.rule_code == "SA-HIST-SPEED-COST-1"
    assert finding.severity == "HIGH"
    assert finding.affects_payment is False

    with pytest.raises(HistoricalInputError, match="must not be negative"):
        _compare(
            {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "-1", "unit_cost": "10"},
            {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "1", "unit_cost": "10"},
        )


def test_late_data_outside_grace_is_quarantined_without_findings():
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior-1",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "arrived_at": "2026-05-10T00:00:00Z",
                }
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )
    assert result.data_quality_state == "LATE_DATA_OUTSIDE_WINDOW"
    assert not result.findings
    assert result.quarantines[0].code == "LATE_DATA_OUTSIDE_WINDOW"


def test_missing_metrics_emit_unavailable_evidence_not_change_finding():
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100"},
        {"line_ref": "current-1", "service_id": "svc-1", "unit_cost": "10"},
    )

    assert not result.findings
    assert result.data_quality_state == "UNAVAILABLE_EVIDENCE"
    assert result.quarantines[0].code == "UNAVAILABLE_EVIDENCE"


def test_missing_identity_is_unavailable_evidence_not_ambiguous_collision():
    result = _compare(
        {"line_ref": "prior-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "speed_mbps": "106", "unit_cost": "10"},
    )

    assert not result.findings
    assert result.data_quality_state == "UNAVAILABLE_EVIDENCE"
    assert result.quarantines[0].code == "UNAVAILABLE_EVIDENCE"


def test_missing_scope_is_unavailable_evidence():
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100"}],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
    )

    assert result.data_quality_state == "UNAVAILABLE_EVIDENCE"
    assert not result.findings
    assert result.quarantines[0].reason == "account_and_vendor_scope_required"


def test_scope_pseudonyms_use_the_rotatable_environment_key(monkeypatch):
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "first-test-key-with-at-least-32-bytes")
    first = mask_scope_ref("account-a")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "second-test-key-with-at-least-32-bytes")
    second = mask_scope_ref("account-a")

    assert first != second


def test_public_scope_and_run_ids_use_the_rotatable_environment_key(monkeypatch):
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "first-test-key-with-at-least-32-bytes")
    first = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
    ).to_dict()
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "second-test-key-with-at-least-32-bytes")
    second = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
    ).to_dict()

    assert first["scope_key"] != second["scope_key"]
    assert first["run_id"] != second["run_id"]


def test_enabled_scope_pseudonyms_require_a_configured_key(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.delenv("SA_HIST_PSEUDONYM_KEY", raising=False)

    with pytest.raises(ConfigError, match="SA_HIST_PSEUDONYM_KEY"):
        mask_scope_ref("account-a")


def test_enabled_scope_pseudonyms_reject_unresolved_key_vault_reference(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv(
        "SA_HIST_PSEUDONYM_KEY",
        "@Microsoft.KeyVault(VaultName=kv-test;SecretName=SA-HIST-PSEUDONYM-KEY)",
    )

    with pytest.raises(ConfigError, match="SA_HIST_PSEUDONYM_KEY"):
        mask_scope_ref("account-a")


def test_mixed_currency_is_data_pending_and_never_compared():
    result = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "currency": "USD",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_cost": "10",
            "currency": "EUR",
        },
    )
    assert result.data_quality_state == "DATA_PENDING"
    assert not result.findings


def test_outbox_retries_then_publishes_and_moves_permanent_failure_to_dlq():
    ledger = HistoricalLedger()
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id="outbox-retry",
    )
    ledger.commit(result)
    attempts = []

    def fail_once(payload):
        attempts.append(payload["finding_id"])
        if len(attempts) == 1:
            raise RuntimeError("transient")

    first = ledger.send_pending(fail_once, max_attempts=2)
    second = ledger.send_pending(lambda payload: attempts.append(payload["finding_id"]), max_attempts=2)
    assert first[0].state == "RETRY"
    assert second[0].state == "PUBLISHED"
    assert len(attempts) == 2

    dlq = []
    failed_ledger = HistoricalLedger()
    failed_ledger.commit(replace(result, run_id="outbox-dlq"))
    failed = failed_ledger.send_pending(
        lambda payload: (_ for _ in ()).throw(RuntimeError("permanent")),
        dlq_sender=dlq.append,
        max_attempts=1,
    )
    assert failed[0].state == "DLQ"
    assert len(dlq) == 1


def test_failed_dlq_delivery_remains_retryable_and_retries_dlq_only():
    ledger = HistoricalLedger()
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id="outbox-dlq-retry",
    )
    ledger.commit(result)
    primary_attempts = []
    dlq_attempts = []

    def sender(payload):
        primary_attempts.append(payload["finding_id"])
        raise RuntimeError("permanent")

    def dlq_sender(payload):
        dlq_attempts.append(payload["finding_id"])
        if len(dlq_attempts) == 1:
            raise RuntimeError("dlq unavailable")

    first = ledger.send_pending(sender, dlq_sender=dlq_sender, max_attempts=1)
    second = ledger.send_pending(sender, dlq_sender=dlq_sender, max_attempts=1)

    assert first[0].state == "RETRY"
    assert second[0].state == "DLQ"
    assert primary_attempts == [result.findings[0].finding_id]
    assert dlq_attempts == [result.findings[0].finding_id, result.findings[0].finding_id]


def test_outbox_retry_budget_is_capped_at_three_attempts():
    ledger = HistoricalLedger()
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id="outbox-budget",
    )
    ledger.commit(result)

    def sender(payload):
        raise RuntimeError("permanent")

    assert ledger.send_pending(sender, max_attempts=4)[0].state == "RETRY"
    assert ledger.send_pending(sender, max_attempts=4)[0].state == "RETRY"
    assert ledger.send_pending(sender, max_attempts=4)[0].state == "RETRY"


def test_concurrent_replay_has_one_finding_and_one_outbox_event():
    ledger = HistoricalLedger()
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id="concurrent",
    )

    with ThreadPoolExecutor(max_workers=4) as executor:
        returned = list(executor.map(lambda _: ledger.commit(result), range(4)))

    assert all(item == returned[0] for item in returned)
    assert len(ledger.findings) == 1
    assert len(ledger.outbox) == 1


def test_rollback_disables_future_runs_without_deleting_evidence(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")
    ledger = HistoricalLedger()
    orchestrator = HistoricalOrchestrator(ledger=ledger, enabled=True)
    first = orchestrator.process(
        [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        prior_period_sequence=1,
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
        current_period_sequence=2,
        prior_source_manifest_complete=True,
        current_source_manifest_complete=True,
        prior_expected_source_count=1,
        current_expected_source_count=1,
        prior_observed_source_count=1,
        current_observed_source_count=1,
        prior_watermark_at="2026-02-03T00:00:00Z",
        current_watermark_at="2026-05-31T00:00:00Z",
        run_id="rollback-first",
    )
    ledger.rollback()
    second = orchestrator.process([], [], account_scope_key="account-a", vendor_scope_key="vendor-a")

    assert first.findings
    assert second.data_quality_state == "DISABLED"
    assert len(ledger.findings) == 1
    assert ledger.runs["rollback-first"]["state"] == "ROLLED_BACK"


def test_malformed_and_over_limit_inputs_fail_closed():
    with pytest.raises(ValueError):
        _compare(
            {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "not-number"},
            {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100"},
        )
    over_limit = compare_historical_lines(
        [{"line_ref": "prior-1", "service_id": "svc-1"}],
        [{"line_ref": "current-1", "service_id": "svc-1"}],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        prior_period_sequence=1,
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
        current_period_sequence=2,
        max_service_lines=1,
    )

    assert over_limit.data_quality_state == "QUARANTINED"
    assert not over_limit.findings


def test_missing_service_line_limit_uses_configured_maximum():
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        max_service_lines=None,
    )

    assert result.data_quality_state == "COMPLETE"
    assert result.findings[0].finding_type == "CHANGE_IN_SPEED_OR_COST"


def test_ids_and_order_are_reproducible():
    lines_prior = [
        {"line_ref": "prior-2", "service_id": "svc-2", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
    ]
    lines_current = [
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        {"line_ref": "current-2", "service_id": "svc-2", "speed_mbps": "107", "unit_cost": "10"},
    ]
    one = _compare(lines_prior[0], lines_current[1])
    two = compare_historical_lines(
        _period(
            list(reversed(lines_prior)),
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            list(reversed(lines_current)),
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
    )

    assert one.findings[0].finding_id == two.findings[1].finding_id
    assert all(finding.finding_id.startswith("hf_") for finding in two.findings)


def test_default_run_id_is_scoped_to_the_period_pair():
    first = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
    )
    second = compare_historical_lines(
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        _period(
            [{"line_ref": "next-1", "service_id": "svc-1", "speed_mbps": "112", "unit_cost": "10"}],
            "2026-03-01",
            "2026-03-31",
            "2026-06-29T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert first.run_id != second.run_id


class _FakeCursor:
    def __init__(self, fail_on=None):
        self.calls = []
        self.closed = False
        self.fail_on = fail_on

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("database failure")
        return self

    def close(self):
        self.closed = True


class _FakeConnection:
    def __init__(self, cursor):
        self.cursor_instance = cursor
        self.closed = False
        self.rolled_back = False

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True

    def rollback(self):
        self.rolled_back = True


class _FetchCursor(_FakeCursor):
    def __init__(self):
        super().__init__()
        self.rows = []

    def fetchall(self):
        return self.rows


class _BatchCursor(_FakeCursor):
    def __init__(self, fail_on=None):
        super().__init__(fail_on=fail_on)
        self.executemany_calls = []

    def executemany(self, sql, params):
        batch = list(params)
        self.executemany_calls.append((sql, batch))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("database failure")
        return self


def _source_line_rows(cursor):
    rows = []
    for sql, params in cursor.calls:
        if "MERGE INTO SA_HIST_SOURCE_LINE" not in sql.upper():
            continue
        values_clause = sql.split("FROM VALUES", 1)[1].split("AS source_values", 1)[0]
        row_count = values_clause.count("(%s")
        assert row_count > 0
        assert len(params) % row_count == 0
        parameter_count = len(params) // row_count
        rows.extend(
            tuple(params[index : index + parameter_count])
            for index in range(0, len(params), parameter_count)
        )
    return rows


def test_snowflake_ledger_batches_source_headers_and_set_based_source_lines():
    cursor = _BatchCursor()
    connection = _FakeConnection(cursor)
    prior_lines = [
        {
            "line_ref": f"prior-{index}",
            "service_id": f"prior-service-{index}",
            "source_ref": f"prior-source-{index}",
            "speed_mbps": "100",
            "unit_cost": "10",
        }
        for index in range(6)
    ]
    current_lines = [
        {
            "line_ref": f"current-{index}",
            "service_id": f"current-service-{index}",
            "source_ref": f"current-source-{index}",
            "speed_mbps": "100",
            "unit_cost": "10",
        }
        for index in range(6)
    ]

    result = compare_historical_lines(
        _period(prior_lines, "2026-01-01", "2026-01-31", "2026-02-03T00:00:00Z"),
        _period(current_lines, "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z"),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="batched-source-run",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    header_batches = [
        params for sql, params in cursor.executemany_calls if "SA_HIST_SOURCE_HEADER" in sql.upper()
    ]
    assert len(header_batches) == 1
    assert len(header_batches[0]) == 12
    assert len(_source_line_rows(cursor)) == 12


def test_snowflake_ledger_uses_one_set_based_source_line_merge_for_multiple_lines():
    cursor = _BatchCursor()
    connection = _FakeConnection(cursor)
    prior_lines = [
        {
            "line_ref": f"prior-{index}",
            "service_id": f"prior-service-{index}",
            "source_ref": f"prior-source-{index}",
            "speed_mbps": "100",
            "unit_cost": "10",
        }
        for index in range(6)
    ]
    current_lines = [
        {
            "line_ref": f"current-{index}",
            "service_id": f"current-service-{index}",
            "source_ref": f"current-source-{index}",
            "speed_mbps": "100",
            "unit_cost": "10",
        }
        for index in range(6)
    ]
    result = compare_historical_lines(
        _period(prior_lines, "2026-01-01", "2026-01-31", "2026-02-03T00:00:00Z"),
        _period(current_lines, "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z"),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="set-based-source-lines",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    source_line_calls = [
        (sql, params)
        for sql, params in cursor.calls
        if "MERGE INTO SA_HIST_SOURCE_LINE" in sql.upper()
    ]
    assert len(source_line_calls) == 1
    source_line_sql, source_line_params = source_line_calls[0]
    assert "VALUES" in source_line_sql.upper()
    assert len(_source_line_rows(cursor)) == 12


def test_snowflake_source_line_merge_persists_arrival_in_the_insert_contract():
    cursor = _BatchCursor()
    connection = _FakeConnection(cursor)
    result = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "arrived_at": "2026-02-01T00:00:00Z",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "arrived_at": "2026-05-01T00:00:00Z",
        },
        run_id="source-line-arrival-contract",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    line_sql, line_params = next(
        (sql, params)
        for sql, params in cursor.calls
        if "MERGE INTO SA_HIST_SOURCE_LINE" in sql.upper()
    )
    insert_contract = line_sql.split("WHEN NOT MATCHED THEN INSERT", 1)[1]
    assert "ARRIVED_AT" in insert_contract.split(") VALUES", 1)[0]
    assert "ARRIVED_AT" in insert_contract.split("VALUES", 1)[1]
    assert line_sql.count("%s") == len(line_params)
    assert _source_line_rows(cursor)[0][25] == datetime(2026, 2, 1, tzinfo=timezone.utc)


def test_snowflake_ledger_uses_parameterized_merges_and_closes_resources():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    result = _compare(
        {
            "line_ref": "prior-1",
            "source_ref": "restricted-prior-source",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
        },
        {
            "line_ref": "current-1",
            "source_ref": "restricted-current-source",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_cost": "10",
        },
        run_id="snowflake-run",
    )

    persisted = SnowflakeHistoricalLedger(lambda: connection).commit(result)
    sql_calls = [call[0].upper() for call in cursor.calls]
    assert persisted == result
    assert any(call.strip() == "BEGIN" for call in sql_calls)
    assert any("MERGE INTO SA_HIST_RUN" in call for call in sql_calls)
    assert any("MERGE INTO SA_HIST_FINDING" in call for call in sql_calls)
    assert any("MERGE INTO SA_HIST_OUTBOX" in call for call in sql_calls)
    assert any(call.strip() == "COMMIT" for call in sql_calls)
    finding_params = next(params for sql, params in cursor.calls if "MERGE INTO SA_HIST_FINDING" in sql.upper())
    assert "restricted-prior-source" not in str(finding_params)
    assert "restricted-current-source" not in str(finding_params)
    assert mask_scope_ref("restricted-prior-source") in finding_params
    assert mask_scope_ref("restricted-current-source") in finding_params
    assert all("%" not in str(params) for _, params in cursor.calls)
    assert cursor.closed is True
    assert connection.closed is True


def test_snowflake_ledger_does_not_allow_unclaimed_update_of_active_lease():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    pair_sql = next(sql for sql, _ in cursor.calls if "MERGE INTO SA_HIST_PERIOD_PAIR" in sql.upper())
    normalized_sql = " ".join(pair_sql.upper().split())
    assert (
        "SOURCE.CLAIM_TOKEN IS NULL AND "
        "(TARGET.STATE <> 'PROCESSING' OR TARGET.CLAIM_TOKEN IS NULL)"
    ) in normalized_sql


def test_snowflake_ledger_rejects_an_unclaimed_pair_write_when_claim_is_active():
    cursor = _FakeCursor()
    cursor.rowcount = 0
    connection = _FakeConnection(cursor)
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
    )

    with pytest.raises(AtomicCommitError, match="claim was lost"):
        SnowflakeHistoricalLedger(lambda: connection).commit(result)

    assert connection.rolled_back is True


def test_snowflake_ledger_allows_owned_processing_lease_finalization():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result, claim_token="claim-1")

    pair_sql, pair_params = next(
        (sql, params) for sql, params in cursor.calls if "MERGE INTO SA_HIST_PERIOD_PAIR" in sql.upper()
    )
    assert "TARGET.CLAIM_TOKEN = SOURCE.CLAIM_TOKEN" in pair_sql.upper()
    assert pair_params[-1] == "claim-1"


def test_snowflake_ledger_persists_and_preserves_inventory_requirement():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    result = replace(
        _compare(
            {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
            {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        ),
        inventory_required=True,
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    pair_sql, pair_params = next(
        (sql, params) for sql, params in cursor.calls if "MERGE INTO SA_HIST_PERIOD_PAIR" in sql.upper()
    )
    assert "INVENTORY_REQUIRED" in pair_sql.upper()
    assert "TARGET.INVENTORY_REQUIRED OR SOURCE.INVENTORY_REQUIRED" in pair_sql.upper()
    assert pair_params[-2] is True


def test_snowflake_period_pair_persists_header_totals_as_evidence():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    result = compare_historical_lines(
        _period(
            [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        )
        | {"total_amount": "100.00", "currency": "USD"},
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        )
        | {"total_amount": "106.00", "currency": "USD"},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)
    pair_params = next(params for sql, params in cursor.calls if "MERGE INTO SA_HIST_PERIOD_PAIR" in sql.upper())
    assert Decimal("100.00") in pair_params
    assert Decimal("106.00") in pair_params
    assert Decimal("6.00") in pair_params


def test_snowflake_ledger_reuses_one_header_for_all_lines_from_a_source_document():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    prior = {
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "period_sequence": 1,
        "source_manifest_complete": True,
        "expected_source_count": 1,
        "observed_source_count": 1,
        "source_manifest_id": "manifest-prior",
        "lines": [
            {
                "line_ref": "prior-1",
                "service_id": "svc-1",
                "source_ref": "source-prior",
                "source_fingerprint": "line-prior-1",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
            {
                "line_ref": "prior-2",
                "service_id": "svc-2",
                "source_ref": "source-prior",
                "source_fingerprint": "line-prior-2",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
        ],
    }
    current = {
        "period_start": "2026-02-01",
        "period_end": "2026-02-28",
        "period_sequence": 2,
        "source_manifest_complete": True,
        "expected_source_count": 1,
        "observed_source_count": 1,
        "source_manifest_id": "manifest-current",
        "lines": [
            {
                "line_ref": "current-1",
                "service_id": "svc-1",
                "source_ref": "source-current",
                "source_fingerprint": "line-current-1",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
            {
                "line_ref": "current-2",
                "service_id": "svc-2",
                "source_ref": "source-current",
                "source_fingerprint": "line-current-2",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
        ],
    }

    result = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="document-header-run",
    )
    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    header_calls = [
        params for sql, params in cursor.calls if "MERGE INTO SA_HIST_SOURCE_HEADER" in sql.upper()
    ]
    assert len(header_calls) == 2
    assert header_calls[0][7] == "source-prior"
    assert header_calls[1][7] == "source-current"
    assert header_calls[0][0] != header_calls[1][0]


def test_snowflake_ledger_preserves_distinct_supplied_headers_and_line_associations():
    cursor = _BatchCursor()
    connection = _FakeConnection(cursor)
    prior = {
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "period_sequence": 1,
        "source_manifest_complete": True,
        "expected_source_count": 2,
        "observed_source_count": 2,
        "watermark_at": "2026-02-03T00:00:00Z",
        "source_headers": [
            {
                "header_id": "header-a",
                "source_ref": "shared-source-ref",
                "source_fingerprint": "header-fingerprint-a",
                "manifest_id": "manifest-a",
            },
            {
                "header_id": "header-b",
                "source_ref": "shared-source-ref",
                "source_fingerprint": "header-fingerprint-b",
                "manifest_id": "manifest-b",
            },
        ],
        "lines": [
            {
                "line_ref": "line-a",
                "service_id": "svc-a",
                "source_header_id": "header-a",
                "source_ref": "shared-source-ref",
                "source_fingerprint": "line-fingerprint-a",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
            {
                "line_ref": "line-b",
                "service_id": "svc-b",
                "source_header_id": "header-b",
                "source_ref": "shared-source-ref",
                "source_fingerprint": "line-fingerprint-b",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
        ],
    }
    current = {
        "period_start": "2026-02-01",
        "period_end": "2026-02-28",
        "period_sequence": 2,
        "source_manifest_complete": True,
        "expected_source_count": 1,
        "observed_source_count": 1,
        "watermark_at": "2026-05-31T00:00:00Z",
        "source_headers": [
            {
                "header_id": "header-current",
                "source_ref": "current-source-ref",
                "source_fingerprint": "header-fingerprint-current",
                "manifest_id": "manifest-current",
            }
        ],
        "lines": [
            {
                "line_ref": "current-a",
                "service_id": "svc-a",
                "source_header_id": "header-current",
                "source_ref": "current-source-ref",
                "source_fingerprint": "line-fingerprint-current-a",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
            {
                "line_ref": "current-b",
                "service_id": "svc-b",
                "source_header_id": "header-current",
                "source_ref": "current-source-ref",
                "source_fingerprint": "line-fingerprint-current-b",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
        ],
    }
    result = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="supplied-header-lineage",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    header_rows = [
        params for sql, params in cursor.executemany_calls if "SA_HIST_SOURCE_HEADER" in sql.upper()
    ][0]
    headers = {row[8]: row for row in header_rows}
    assert {"header-fingerprint-a", "header-fingerprint-b", "header-fingerprint-current"} <= set(headers)
    assert headers["header-fingerprint-a"][7:10] == (
        "shared-source-ref",
        "header-fingerprint-a",
        "manifest-a",
    )
    assert headers["header-fingerprint-b"][7:10] == (
        "shared-source-ref",
        "header-fingerprint-b",
        "manifest-b",
    )

    line_rows = _source_line_rows(cursor)
    lines = {row[6]: row for row in line_rows}
    assert lines["line-a"][1] == headers["header-fingerprint-a"][0]
    assert lines["line-b"][1] == headers["header-fingerprint-b"][0]


def test_snowflake_ledger_scopes_reused_external_header_ids_by_lineage():
    cursor = _BatchCursor()
    connection = _FakeConnection(cursor)
    prior = {
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "period_sequence": 1,
        "source_manifest_complete": True,
        "expected_source_count": 2,
        "observed_source_count": 2,
        "watermark_at": "2026-02-03T00:00:00Z",
        "source_headers": [
            {
                "header_id": "reused-external-header",
                "source_ref": "shared-source-ref",
                "source_fingerprint": "header-fingerprint-a",
                "manifest_id": "manifest-a",
            },
            {
                "header_id": "reused-external-header",
                "source_ref": "shared-source-ref",
                "source_fingerprint": "header-fingerprint-b",
                "manifest_id": "manifest-b",
            },
        ],
        "lines": [
            {
                "line_ref": "line-a",
                "service_id": "svc-a",
                "source_header_id": "reused-external-header",
                "source_manifest_id": "manifest-a",
                "source_ref": "shared-source-ref",
                "source_fingerprint": "line-fingerprint-a",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
            {
                "line_ref": "line-b",
                "service_id": "svc-b",
                "source_header_id": "reused-external-header",
                "source_manifest_id": "manifest-b",
                "source_ref": "shared-source-ref",
                "source_fingerprint": "line-fingerprint-b",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
        ],
    }
    current = _period([], "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z") | {
        "source_headers": [
            {
                "header_id": "current-header",
                "source_ref": "current-source-ref",
                "source_fingerprint": "current-fingerprint",
                "manifest_id": "current-manifest",
            }
        ]
    }
    result = replace(
        compare_historical_lines(
            prior,
            current,
            account_scope_key="account-a",
            vendor_scope_key="vendor-a",
            run_id="reused-external-header-lineage",
        ),
        period_pair_id="reused-header-pair",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    header_rows = [
        params for sql, params in cursor.executemany_calls if "SA_HIST_SOURCE_HEADER" in sql.upper()
    ][0]
    reused_headers = {
        row[8]: row
        for row in header_rows
        if row[8] in {"header-fingerprint-a", "header-fingerprint-b"}
    }
    assert set(reused_headers) == {"header-fingerprint-a", "header-fingerprint-b"}
    assert len({row[0] for row in reused_headers.values()}) == 2
    line_rows = _source_line_rows(cursor)
    lines = {row[6]: row for row in line_rows}
    assert lines["line-a"][1] != lines["line-b"][1]
    assert {lines["line-a"][1], lines["line-b"][1]} == {
        row[0] for row in reused_headers.values()
    }


def test_snowflake_ledger_scopes_reused_external_header_ids_across_pairs_and_replays():
    def pair_result(pair_id, prior_start, prior_end, current_start, current_end, run_id):
        return replace(
            compare_historical_lines(
                {
                    "period_start": prior_start,
                    "period_end": prior_end,
                    "period_sequence": 1 if prior_start == "2026-01-01" else 2,
                    "source_manifest_complete": True,
                    "expected_source_count": 1,
                    "observed_source_count": 1,
                    "watermark_at": "2026-02-03T00:00:00Z",
                    "source_headers": [
                        {
                            "header_id": "reused-across-pairs",
                            "source_ref": "same-source-ref",
                            "source_fingerprint": "same-header-fingerprint",
                            "manifest_id": "same-manifest",
                        }
                    ],
                    "lines": [
                        {
                            "line_ref": "same-line",
                            "service_id": "same-service",
                            "source_header_id": "reused-across-pairs",
                            "source_manifest_id": "same-manifest",
                            "source_ref": "same-source-ref",
                            "source_fingerprint": "same-line-fingerprint",
                            "speed_mbps": "100",
                            "unit_cost": "10",
                        }
                    ],
                },
                {
                    "period_start": current_start,
                    "period_end": current_end,
                    "period_sequence": 2 if current_start == "2026-02-01" else 3,
                    "source_manifest_complete": True,
                    "expected_source_count": 1,
                    "observed_source_count": 1,
                    "watermark_at": "2026-05-31T00:00:00Z",
                    "source_headers": [
                        {
                            "header_id": f"{pair_id}-current",
                            "source_ref": f"{pair_id}-current-source",
                            "source_fingerprint": f"{pair_id}-current-fingerprint",
                            "manifest_id": f"{pair_id}-current-manifest",
                        }
                    ],
                    "lines": [],
                },
                account_scope_key="account-a",
                vendor_scope_key="vendor-a",
                run_id=run_id,
            ),
            period_pair_id=pair_id,
        )

    first_cursor = _BatchCursor()
    SnowflakeHistoricalLedger(lambda: _FakeConnection(first_cursor)).commit(
        pair_result("pair-a", "2026-01-01", "2026-01-31", "2026-02-01", "2026-02-28", "pair-a-run")
    )
    second_cursor = _BatchCursor()
    SnowflakeHistoricalLedger(lambda: _FakeConnection(second_cursor)).commit(
        pair_result("pair-b", "2026-02-01", "2026-02-28", "2026-03-01", "2026-03-31", "pair-b-run")
    )
    replay_cursor = _BatchCursor()
    SnowflakeHistoricalLedger(lambda: _FakeConnection(replay_cursor)).commit(
        pair_result("pair-a", "2026-01-01", "2026-01-31", "2026-02-01", "2026-02-28", "pair-a-replay")
    )

    def reused_header_id(cursor):
        return next(
            row[0]
            for sql, batch in cursor.executemany_calls
            for row in batch
            if "SA_HIST_SOURCE_HEADER" in sql.upper() and row[8] == "same-header-fingerprint"
        )

    assert reused_header_id(first_cursor) != reused_header_id(second_cursor)
    assert reused_header_id(first_cursor) == reused_header_id(replay_cursor)


def test_snowflake_ledger_preserves_supplied_header_lineage_for_complete_empty_periods():
    cursor = _BatchCursor()
    connection = _FakeConnection(cursor)
    prior = _period([], "2026-01-01", "2026-01-31", "2026-02-03T00:00:00Z") | {
        "source_headers": [
            {
                "header_id": "empty-header-prior",
                "source_ref": "empty-source-prior",
                "source_fingerprint": "empty-fingerprint-prior",
                "manifest_id": "empty-manifest-prior",
            }
        ]
    }
    current = _period([], "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z") | {
        "source_headers": [
            {
                "header_id": "empty-header-current",
                "source_ref": "empty-source-current",
                "source_fingerprint": "empty-fingerprint-current",
                "manifest_id": "empty-manifest-current",
            }
        ]
    }
    result = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="supplied-empty-header-lineage",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    header_rows = [
        params for sql, params in cursor.executemany_calls if "SA_HIST_SOURCE_HEADER" in sql.upper()
    ][0]
    assert {row[8] for row in header_rows} == {"empty-fingerprint-prior", "empty-fingerprint-current"}
    assert {row[9] for row in header_rows} == {"empty-manifest-prior", "empty-manifest-current"}
    assert len({row[0] for row in header_rows}) == 2
    assert not _source_line_rows(cursor)


def test_snowflake_ledger_persists_a_header_for_a_complete_empty_period():
    cursor = _BatchCursor()
    connection = _FakeConnection(cursor)
    result = compare_historical_lines(
        _period([], "2026-01-01", "2026-01-31", "2026-02-03T00:00:00Z")
        | {"source_manifest_id": "manifest-prior"},
        _period([], "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z")
        | {"source_manifest_id": "manifest-current"},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="empty-period-run",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    header_batches = [
        params for sql, params in cursor.executemany_calls if "SA_HIST_SOURCE_HEADER" in sql.upper()
    ]
    assert len(header_batches) == 1
    assert len(header_batches[0]) == 2
    assert {params[9] for params in header_batches[0]} == {"manifest-prior", "manifest-current"}
    assert not _source_line_rows(cursor)


def test_source_line_revisions_keep_the_same_authoritative_row_and_arrival():
    first_cursor = _BatchCursor()
    first_connection = _FakeConnection(first_cursor)
    first = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "line-1",
                    "service_id": "svc-1",
                    "source_ref": "source-1",
                    "source_fingerprint": "fingerprint-v1",
                    "line_class": "SERVICE",
                    "source_rank": 2,
                    "effective_at": "2026-01-01T00:00:00Z",
                    "arrived_at": "2026-02-01T00:00:00Z",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                }
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        )
        | {"source_manifest_id": "manifest-prior"},
        _period([], "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z")
        | {"source_manifest_id": "manifest-current"},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="source-revision-v1",
    )
    SnowflakeHistoricalLedger(lambda: first_connection).commit(first)

    second_cursor = _BatchCursor()
    second_connection = _FakeConnection(second_cursor)
    second = replace(
        compare_historical_lines(
            _period(
                [
                    {
                        "line_ref": "line-1",
                        "service_id": "svc-1",
                        "source_ref": "source-1",
                        "source_fingerprint": "fingerprint-v2",
                        "line_class": "SERVICE",
                        "source_rank": 1,
                        "effective_at": "2026-01-02T00:00:00Z",
                        "arrived_at": "2026-02-10T00:00:00Z",
                        "speed_mbps": "100",
                        "unit_cost": "10",
                    }
                ],
                "2026-01-01",
                "2026-01-31",
                "2026-02-03T00:00:00Z",
            )
            | {"source_manifest_id": "manifest-prior"},
            _period([], "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z")
            | {"source_manifest_id": "manifest-current"},
            account_scope_key="account-a",
            vendor_scope_key="vendor-a",
            run_id="source-revision-v2",
        ),
        run_id="source-revision-v2",
    )
    SnowflakeHistoricalLedger(lambda: second_connection).commit(second)

    first_row = _source_line_rows(first_cursor)[0]
    second_row = _source_line_rows(second_cursor)[0]
    assert first_row[0] == second_row[0]
    assert second_row[7] == "SERVICE"
    assert second_row[20] == 1
    assert second_row[25] == datetime(2026, 2, 10, tzinfo=timezone.utc)


def test_source_line_reconciliation_removes_duplicate_remainders_and_is_replay_safe():
    def result_for(lines, run_id):
        return compare_historical_lines(
            {
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
                "period_sequence": 1,
                "source_manifest_complete": True,
                "expected_source_count": 1,
                "observed_source_count": 1,
                "watermark_at": "2026-02-03T00:00:00Z",
                "source_headers": [
                    {
                        "header_id": "authoritative-header",
                        "source_ref": "authoritative-source",
                        "source_fingerprint": "authoritative-header-fingerprint",
                        "manifest_id": "authoritative-manifest",
                    }
                ],
                "lines": lines,
            },
            {
                "period_start": "2026-02-01",
                "period_end": "2026-02-28",
                "period_sequence": 2,
                "source_manifest_complete": True,
                "expected_source_count": 1,
                "observed_source_count": 1,
                "watermark_at": "2026-05-31T00:00:00Z",
                "source_headers": [
                    {
                        "header_id": "current-header",
                        "source_ref": "current-source",
                        "source_fingerprint": "current-header-fingerprint",
                        "manifest_id": "current-manifest",
                    }
                ],
                "lines": [],
            },
            account_scope_key="account-a",
            vendor_scope_key="vendor-a",
            run_id=run_id,
        )

    duplicate_lines = [
        {
            "line_ref": "duplicate-ref",
            "service_id": "svc-a",
            "source_header_id": "authoritative-header",
            "source_ref": "authoritative-source",
            "source_fingerprint": "line-a",
            "speed_mbps": "100",
            "unit_cost": "10",
        },
        {
            "line_ref": "duplicate-ref",
            "service_id": "svc-b",
            "source_header_id": "authoritative-header",
            "source_ref": "authoritative-source",
            "source_fingerprint": "line-b",
            "speed_mbps": "100",
            "unit_cost": "10",
        },
    ]
    first_cursor = _BatchCursor()
    SnowflakeHistoricalLedger(lambda: _FakeConnection(first_cursor)).commit(
        result_for(duplicate_lines, "duplicate-revision-v1")
    )
    first_rows = _source_line_rows(first_cursor)
    first_ids = {row[6] + "|" + str(row[8]): row[0] for row in first_rows}

    remaining = [duplicate_lines[1]]
    second_cursor = _BatchCursor()
    second_result = result_for(remaining, "duplicate-revision-v2")
    SnowflakeHistoricalLedger(lambda: _FakeConnection(second_cursor)).commit(second_result)
    second_rows = _source_line_rows(second_cursor)
    second_ids = {row[6] + "|" + str(row[8]): row[0] for row in second_rows}

    assert second_ids == {"duplicate-ref|svc-b": first_ids["duplicate-ref|svc-b"]}
    reconcile_sql = [
        sql for sql, _ in second_cursor.calls if "SA_HIST_SOURCE_LINE" in sql.upper() and "ACTIVE = FALSE" in sql
    ]
    assert reconcile_sql
    assert "NOT IN (%s)" in reconcile_sql[0]

    replay_cursor = _BatchCursor()
    SnowflakeHistoricalLedger(lambda: _FakeConnection(replay_cursor)).commit(
        result_for(remaining, "duplicate-revision-v3")
    )
    replay_rows = _source_line_rows(replay_cursor)
    assert replay_rows[0][0] == second_rows[0][0]


def test_source_line_revisions_keep_stable_identity_while_reconciling_changed_data():
    def result_for(speed, run_id):
        return compare_historical_lines(
            {
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
                "period_sequence": 1,
                "source_manifest_complete": True,
                "expected_source_count": 1,
                "observed_source_count": 1,
                "watermark_at": "2026-02-03T00:00:00Z",
                "source_headers": [
                    {
                        "header_id": "stable-header",
                        "source_ref": "stable-source",
                        "source_fingerprint": "stable-header-fingerprint",
                        "manifest_id": "stable-manifest",
                    }
                ],
                "lines": [
                    {
                        "line_ref": "stable-line",
                        "service_id": "svc-stable",
                        "source_header_id": "stable-header",
                        "source_ref": "stable-source",
                        "source_fingerprint": "line-source-fingerprint",
                        "speed_mbps": speed,
                        "unit_cost": "10",
                    }
                ],
            },
            {
                "period_start": "2026-02-01",
                "period_end": "2026-02-28",
                "period_sequence": 2,
                "source_manifest_complete": True,
                "expected_source_count": 1,
                "observed_source_count": 1,
                "watermark_at": "2026-05-31T00:00:00Z",
                "source_headers": [
                    {
                        "header_id": "stable-current-header",
                        "source_ref": "stable-current-source",
                        "source_fingerprint": "stable-current-fingerprint",
                        "manifest_id": "stable-current-manifest",
                    }
                ],
                "lines": [],
            },
            account_scope_key="account-a",
            vendor_scope_key="vendor-a",
            run_id=run_id,
        )

    first_cursor = _BatchCursor()
    SnowflakeHistoricalLedger(lambda: _FakeConnection(first_cursor)).commit(
        result_for("100", "changed-line-v1")
    )
    second_cursor = _BatchCursor()
    SnowflakeHistoricalLedger(lambda: _FakeConnection(second_cursor)).commit(
        result_for("106", "changed-line-v2")
    )

    first_row = _source_line_rows(first_cursor)[0]
    second_row = _source_line_rows(second_cursor)[0]
    assert first_row[0] == second_row[0]
    assert first_row[14] != second_row[14]


def test_pre_watermark_source_replay_does_not_reconcile_active_rows():
    cursor = _BatchCursor()
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "pre-watermark-line",
                    "service_id": "svc-pre-watermark",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                }
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-02T00:00:00Z",
        ),
        _period([], "2026-02-01", "2026-02-28", "2026-05-31T00:00:00Z"),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="pre-watermark-source-replay",
    )

    assert result.data_quality_state == "DATA_PENDING"
    SnowflakeHistoricalLedger(lambda: _FakeConnection(cursor)).commit(result)

    assert not any("ACTIVE = FALSE" in sql for sql, _ in cursor.calls)


def test_source_conflict_does_not_reconcile_active_source_rows():
    cursor = _BatchCursor()
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "conflict-a",
                    "service_id": "svc-conflict",
                    "source_fingerprint": "source-a",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                },
                {
                    "line_ref": "conflict-b",
                    "service_id": "svc-conflict",
                    "source_fingerprint": "source-b",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                },
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-conflict", "speed_mbps": "100", "unit_cost": "10"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        run_id="source-conflict-replay",
    )

    assert result.data_quality_state == "SOURCE_CONFLICT"
    SnowflakeHistoricalLedger(lambda: _FakeConnection(cursor)).commit(result)

    assert not any("ACTIVE = FALSE" in sql for sql, _ in cursor.calls)


def test_snowflake_zero_finding_pair_reconciles_existing_rows():
    cursor = _FetchCursor()
    connection = _FakeConnection(cursor)
    finding_result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id="snowflake-pair-with-finding",
    )
    SnowflakeHistoricalLedger(lambda: connection).commit(finding_result)
    cursor.rows = [(finding_result.findings[0].finding_id, "ACKNOWLEDGED", "reviewer", "checked")]
    clean_result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        run_id="snowflake-pair-clean",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(clean_result)

    assert any(
        "REVIEW_STATUS = 'SUPERSEDED'" in sql.upper()
        for sql, _ in cursor.calls
        if "UPDATE SA_HIST_FINDING" in sql.upper()
    )
    assert any(
        "STATE = 'SUPERSEDED'" in sql.upper()
        for sql, _ in cursor.calls
        if "UPDATE SA_HIST_OUTBOX" in sql.upper()
    )


def test_snowflake_ledger_persists_redacted_quarantine_candidate_evidence():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    result = compare_historical_lines(
        _period(
            [
                {
                    "line_ref": "prior-1",
                    "service_id": "svc-1",
                    "source_fingerprint": "fingerprint-a",
                    "speed_mbps": "100",
                },
                {
                    "line_ref": "prior-2",
                    "service_id": "svc-1",
                    "source_fingerprint": "fingerprint-b",
                    "speed_mbps": "100",
                },
            ],
            "2026-01-01",
            "2026-01-31",
            "2026-02-03T00:00:00Z",
        ),
        _period(
            [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106"}],
            "2026-02-01",
            "2026-02-28",
            "2026-05-31T00:00:00Z",
        ),
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    quarantine_sql, quarantine_params = next(
        (sql, params) for sql, params in cursor.calls if "MERGE INTO SA_HIST_QUARANTINE" in sql.upper()
    )
    assert "CANDIDATE_COUNT" in quarantine_sql.upper()
    assert "CANDIDATE_SUMMARIES" in quarantine_sql.upper()
    assert 2 in quarantine_params
    candidate_json = next(
        value
        for value in quarantine_params
        if isinstance(value, str) and "source_fingerprint" in value
    )
    assert "source_ref" not in candidate_json


def test_snowflake_ledger_uses_staged_period_pair_id():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    result = replace(
        _compare(
            {
                "line_ref": "prior-1",
                "service_id": "svc-1",
                "speed_mbps": "100",
                "unit_cost": "10",
            },
            {
                "line_ref": "current-1",
                "service_id": "svc-1",
                "speed_mbps": "106",
                "unit_cost": "10",
            },
        ),
        period_pair_id="staged-pair-1",
    )

    SnowflakeHistoricalLedger(lambda: connection).commit(result)

    pair_params = next(params for sql, params in cursor.calls if "MERGE INTO SA_HIST_PERIOD_PAIR" in sql.upper())
    assert pair_params[0] == "staged-pair-1"


def test_snowflake_period_pair_requires_explicit_sequence_for_adjacency():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    prior = _period(
        [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-01-01",
        "2026-01-31",
        "2026-02-03T00:00:00Z",
    ) | {"period_sequence": None}
    current = _period(
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"}],
        "2026-02-01",
        "2026-02-28",
        "2026-05-31T00:00:00Z",
    ) | {"period_sequence": None}
    result = compare_historical_lines(
        prior,
        current,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    assert result.data_quality_state == "INSUFFICIENT_HISTORY"
    SnowflakeHistoricalLedger(lambda: connection).commit(result)
    pair_params = next(params for sql, params in cursor.calls if "MERGE INTO SA_HIST_PERIOD_PAIR" in sql.upper())
    assert pair_params[14] is False


def test_input_fingerprint_includes_source_period_evidence():
    cursor = _FakeCursor()
    connection = _FakeConnection(cursor)
    prior = _period(
        [{"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-01-01",
        "2026-01-31",
        "2026-02-03T00:00:00Z",
    )
    current = _period(
        [{"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"}],
        "2026-02-01",
        "2026-02-28",
        "2026-05-31T00:00:00Z",
    )
    first = compare_historical_lines(
        prior | {"total_amount": "100.00"},
        current | {"total_amount": "100.00"},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )
    second = compare_historical_lines(
        prior | {"total_amount": "200.00"},
        current | {"total_amount": "200.00"},
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )

    ledger = SnowflakeHistoricalLedger(lambda: connection)
    ledger.commit(first)
    ledger.commit(second)
    run_calls = [params for sql, params in cursor.calls if "MERGE INTO SA_HIST_RUN" in sql.upper()]
    assert run_calls[0][15] != run_calls[1][15]


def test_snowflake_ledger_marks_late_source_finding_superseded():
    cursor = _FetchCursor()
    connection = _FakeConnection(cursor)
    first = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "source_fingerprint": "old",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_cost": "10",
            "source_fingerprint": "old-current",
        },
        run_id="snowflake-first",
    )
    SnowflakeHistoricalLedger(lambda: connection).commit(first)
    old_finding_id = first.findings[0].finding_id
    cursor.rows = [(old_finding_id, "ACKNOWLEDGED", "reviewer", "checked")]

    second = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "source_fingerprint": "new",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "107",
            "unit_cost": "10",
            "source_fingerprint": "new-current",
        },
        run_id="snowflake-second",
    )
    persisted = SnowflakeHistoricalLedger(lambda: connection).commit(second)

    assert persisted.findings[0].supersedes_finding_id == old_finding_id
    assert persisted.findings[0].review_status == "ACKNOWLEDGED"
    assert any("UPDATE SA_HIST_FINDING" in sql.upper() for sql, _ in cursor.calls)
    assert any("UPDATE SA_HIST_OUTBOX" in sql.upper() for sql, _ in cursor.calls)


def test_snowflake_ledger_supersedes_all_active_finding_types_in_scope():
    cursor = _FetchCursor()
    connection = _FakeConnection(cursor)
    first = _compare(
        {
            "line_ref": "prior-1",
            "service_id": "svc-1",
            "speed_mbps": "100",
            "unit_cost": "10",
            "source_fingerprint": "old",
        },
        {
            "line_ref": "current-1",
            "service_id": "svc-1",
            "speed_mbps": "106",
            "unit_cost": "10",
            "source_fingerprint": "old-current",
        },
        run_id="snowflake-cross-type",
    )
    cursor.rows = [
        ("old-change", "ACKNOWLEDGED", "reviewer", "checked"),
        ("old-missing", "OPEN", "reviewer", None),
    ]

    persisted = SnowflakeHistoricalLedger(lambda: connection).commit(first)

    select_sql, select_params = next(
        (sql, params) for sql, params in cursor.calls if "SELECT FINDING_ID, REVIEW_STATUS" in sql
    )
    update_calls = [
        params
        for sql, params in cursor.calls
        if "SUPERSEDED_BY_FINDING_ID = %s" in sql
    ]
    assert "AND FINDING_TYPE = %s" not in select_sql
    assert len(select_params) == 6
    assert {params[1] for params in update_calls} == {"old-change", "old-missing"}
    assert persisted.findings[0].supersedes_finding_id in {"old-change", "old-missing"}


def test_snowflake_ledger_rolls_back_on_failure_and_still_closes_resources():
    cursor = _FakeCursor(fail_on="MERGE INTO SA_HIST_FINDING")
    connection = _FakeConnection(cursor)
    result = _compare(
        {"line_ref": "prior-1", "service_id": "svc-1", "speed_mbps": "100", "unit_cost": "10"},
        {"line_ref": "current-1", "service_id": "svc-1", "speed_mbps": "106", "unit_cost": "10"},
        run_id="snowflake-failure",
    )

    with pytest.raises(RuntimeError):
        SnowflakeHistoricalLedger(lambda: connection).commit(result)
    assert connection.rolled_back is True
    assert cursor.closed is True
    assert connection.closed is True
