import json
from unittest.mock import MagicMock

from src.functions.historical_orchestration import (
    HISTORICAL_LEGACY_FINDINGS_QUERY,
    HISTORICAL_FINDINGS_QUERY,
    map_historical_finding_rows,
    query_historical_findings,
    run_historical_orchestration,
)
from src.functions.historical_line_items import mask_scope_ref


def _public_row():
    return {
        "FINDING_ID": "finding-1",
        "NATURAL_KEY": "natural-1",
        "RUN_ID": "run-1",
        "PRIOR_PERIOD_START": "2026-01-01",
        "CURRENT_PERIOD_START": "2026-02-01",
        "PRIOR_PERIOD_END": "2026-01-31",
        "CURRENT_PERIOD_END": "2026-02-28",
        "IDENTITY_KEY": "restricted-identity",
        "IDENTITY_METHOD": "SERVICE_ID",
        "LINE_REF": "restricted-line",
        "FINDING_TYPE": "CHANGE_IN_SPEED_OR_COST",
        "RULE_CODE": "SA-HIST-CHANGE-1",
        "PREVIOUS_SPEED_MBPS": "100.00",
        "CURRENT_SPEED_MBPS": "106.00",
        "SPEED_DELTA_MBPS": "6.00",
        "SPEED_TOLERANCE_MBPS": "5.00",
        "PREVIOUS_UNIT_COST": "10.0000",
        "CURRENT_UNIT_COST": "10.0000",
        "UNIT_COST_DELTA": "0.0000",
        "UNIT_COST_TOLERANCE": "0.1000",
        "PREVIOUS_CURRENCY": "USD",
        "CURRENT_CURRENCY": "USD",
        "PRIOR_SOURCE_REF": "0123456789abcdef",
        "CURRENT_SOURCE_REF": "fedcba9876543210",
        "SOURCE_FINGERPRINT": "restricted-fingerprint",
        "MATCH_CONFIDENCE": "1.0",
        "DATA_QUALITY_STATE": "COMPLETE",
        "SEVERITY": "HIGH",
        "REVIEW_STATUS": "OPEN",
        "REVIEW_OWNER_ROLE": "service-agreements-finance-review-owner",
        "SUPERSEDES_FINDING_ID": None,
        "SUPERSEDED_BY_FINDING_ID": None,
        "RULE_VERSION": "SA-HIST-00-CAND-1.0.0",
        "NORMALIZER_VERSION": "SA-HIST-NORM-1.0.0",
        "LEDGER_CONTRACT_VERSION": "SA-HIST-01-CAND-1.0.0",
        "raw_invoice": "must-not-escape",
        "model_reasoning": "must-not-escape",
    }


def test_mapping_returns_only_redacted_public_dto_fields():
    output = map_historical_finding_rows(
        [_public_row()],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )[0]

    assert output["finding_id"] == "finding-1"
    assert output["account_ref"] != "account-a"
    assert output["vendor_ref"] != "vendor-a"
    assert output["affects_payment"] is False
    assert "raw_invoice" not in json.dumps(output)
    assert "model_reasoning" not in json.dumps(output)
    assert output["prior_source_ref"] != "0123456789abcdef"


def test_mapping_falls_back_to_public_aliases_when_restricted_columns_are_null():
    row = _public_row()
    row.update(
        {
            "IDENTITY_KEY": None,
            "IDENTITY_PUBLIC_REF": "1111111111111111",
            "LINE_REF": None,
            "LINE_PUBLIC_REF": "2222222222222222",
            "PRIOR_SOURCE_REF": None,
            "PRIOR_SOURCE_PUBLIC_REF": "3333333333333333",
            "CURRENT_SOURCE_REF": None,
            "CURRENT_SOURCE_PUBLIC_REF": "4444444444444444",
            "SOURCE_FINGERPRINT": None,
            "SOURCE_PUBLIC_FINGERPRINT": "5555555555555555",
        }
    )

    output = map_historical_finding_rows(
        [row],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        source_refs_are_masked=True,
    )[0]

    assert output["prior_source_ref"] == "3333333333333333"
    assert output["current_source_ref"] == "4444444444444444"


def test_secure_view_public_aliases_are_not_masked_again(monkeypatch):
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "current-key-with-at-least-32-bytes-value")
    row = _public_row()
    row.update(
        {
            "ACCOUNT_PUBLIC_REF": "aaaaaaaaaaaaaaaa",
            "VENDOR_PUBLIC_REF": "bbbbbbbbbbbbbbbb",
            "IDENTITY_KEY": None,
            "IDENTITY_PUBLIC_REF": "cccccccccccccccc",
            "LINE_REF": None,
            "LINE_PUBLIC_REF": "dddddddddddddddd",
            "PRIOR_SOURCE_REF": None,
            "PRIOR_SOURCE_PUBLIC_REF": "eeeeeeeeeeeeeeee",
            "CURRENT_SOURCE_REF": None,
            "CURRENT_SOURCE_PUBLIC_REF": "ffffffffffffffff",
        }
    )

    output = map_historical_finding_rows(
        [row],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )[0]

    assert output["account_ref"] == "aaaaaaaaaaaaaaaa"
    assert output["vendor_ref"] == "bbbbbbbbbbbbbbbb"
    assert output["identity"]["key"] == "cccccccccccccccc"
    assert output["line_ref"] == "dddddddddddddddd"
    assert output["prior_source_ref"] == "eeeeeeeeeeeeeeee"
    assert output["current_source_ref"] == "ffffffffffffffff"


def test_legacy_stored_source_pseudonyms_are_not_remasked(monkeypatch):
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "current-key-with-at-least-32-bytes-value")
    row = _public_row()
    row.update(
        {
            "ACCOUNT_SCOPE_KEY": "account-a",
            "VENDOR_SCOPE_KEY": "vendor-a",
            "ACCOUNT_PUBLIC_REF": None,
            "VENDOR_PUBLIC_REF": None,
            "IDENTITY_PUBLIC_REF": None,
            "LINE_PUBLIC_REF": None,
            "PRIOR_SOURCE_PUBLIC_REF": None,
            "CURRENT_SOURCE_PUBLIC_REF": None,
            "PRIOR_SOURCE_REF": "1111111111111111",
            "CURRENT_SOURCE_REF": "2222222222222222",
        }
    )

    output = map_historical_finding_rows(
        [row],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        source_refs_are_masked=True,
    )[0]

    assert output["prior_source_ref"] == "1111111111111111"
    assert output["current_source_ref"] == "2222222222222222"


def test_query_historical_findings_accepts_previous_pseudonym_key(monkeypatch):
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "new-key-with-at-least-32-bytes-value")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY_PREVIOUS", "old-key-with-at-least-32-bytes-value")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "old-key-with-at-least-32-bytes-value")
    old_account = mask_scope_ref("account-a")
    old_vendor = mask_scope_ref("vendor-a")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "new-key-with-at-least-32-bytes-value")

    row = _public_row()
    row.update(
        {
            "ACCOUNT_PUBLIC_REF": old_account,
            "VENDOR_PUBLIC_REF": old_vendor,
            "IDENTITY_KEY": None,
            "IDENTITY_PUBLIC_REF": "1234567890abcdef",
            "LINE_REF": None,
            "LINE_PUBLIC_REF": "fedcba9876543210",
            "PRIOR_SOURCE_REF": None,
            "PRIOR_SOURCE_PUBLIC_REF": "1111111111111111",
            "CURRENT_SOURCE_REF": None,
            "CURRENT_SOURCE_PUBLIC_REF": "2222222222222222",
        }
    )
    columns = list(row)
    cursor = MagicMock()
    cursor.description = [(column,) for column in columns]
    cursor.fetchall.side_effect = [[tuple(row.values())], []]
    connection = MagicMock()
    connection.cursor.return_value = cursor

    output = query_historical_findings(
        connection,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        limit=100,
    )

    assert len(output) == 1
    assert output[0]["account_ref"] == old_account
    assert output[0]["identity"]["key"] == "1234567890abcdef"
    public_query, public_params = cursor.execute.call_args_list[0].args
    assert "ACCOUNT_PUBLIC_REF IN" in public_query
    assert old_account in public_params
    assert old_vendor in public_params


def test_direct_event_and_secure_view_api_projection_share_public_aliases(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "true")
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "current-key-with-at-least-32-bytes-value")
    result = run_historical_orchestration(
        {
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "period_sequence": 1,
            "source_manifest_complete": True,
            "expected_source_count": 1,
            "observed_source_count": 1,
            "watermark_at": "2026-02-03T00:00:00Z",
            "lines": [
                {
                    "line_ref": "prior-1",
                    "service_id": "svc-1",
                    "speed_mbps": "100",
                    "unit_cost": "10",
                    "source_ref": "prior-source",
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
            "lines": [
                {
                    "line_ref": "current-1",
                    "service_id": "svc-1",
                    "speed_mbps": "106",
                    "unit_cost": "10",
                    "source_ref": "current-source",
                }
            ],
        },
        enabled=True,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
    )
    direct = result.findings[0].output_dict()
    assert result.events[0].payload == direct
    row = _public_row()
    row.update(
        {
            "ACCOUNT_PUBLIC_REF": direct["account_ref"],
            "VENDOR_PUBLIC_REF": direct["vendor_ref"],
            "IDENTITY_KEY": None,
            "IDENTITY_PUBLIC_REF": direct["identity"]["key"],
            "LINE_REF": None,
            "LINE_PUBLIC_REF": direct["line_ref"],
            "PRIOR_SOURCE_REF": None,
            "PRIOR_SOURCE_PUBLIC_REF": direct["prior_source_ref"],
            "CURRENT_SOURCE_REF": None,
            "CURRENT_SOURCE_PUBLIC_REF": direct["current_source_ref"],
        }
    )

    api = map_historical_finding_rows([row], account_scope_key="account-a", vendor_scope_key="vendor-a")[0]

    for key in ("account_ref", "vendor_ref", "line_ref", "prior_source_ref", "current_source_ref"):
        assert api[key] == direct[key]
    assert api["identity"]["key"] == direct["identity"]["key"]


def test_orchestration_fails_closed_when_feature_flag_is_not_true(monkeypatch):
    monkeypatch.setenv("SA_HIST_ENABLED", "not-a-boolean")

    result = run_historical_orchestration(
        [{"line_ref": "prior", "service_id": "service", "speed_mbps": "100", "unit_cost": "10"}],
        [{"line_ref": "current", "service_id": "service", "speed_mbps": "106", "unit_cost": "10"}],
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        prior_period_start="2026-01-01",
        prior_period_end="2026-01-31",
        current_period_start="2026-02-01",
        current_period_end="2026-02-28",
        prior_source_manifest_complete=True,
        current_source_manifest_complete=True,
        prior_expected_source_count=1,
        current_expected_source_count=1,
        prior_observed_source_count=1,
        current_observed_source_count=1,
        prior_watermark_at="2026-02-03T00:00:00Z",
        current_watermark_at="2026-05-31T00:00:00Z",
    )

    assert result.data_quality_state == "DISABLED"
    assert result.findings == ()
    assert result.events == ()


def test_historical_query_uses_the_scoped_public_projection():
    assert "FROM SA_HIST_FINDING_PUBLIC" in HISTORICAL_FINDINGS_QUERY
    assert "FROM SA_HIST_FINDING\n" not in HISTORICAL_FINDINGS_QUERY
    assert "WHERE ACCOUNT_PUBLIC_REF = %s" in HISTORICAL_FINDINGS_QUERY
    assert "AND VENDOR_PUBLIC_REF = %s" in HISTORICAL_FINDINGS_QUERY
    assert "ACCOUNT_SCOPE_KEY" not in HISTORICAL_FINDINGS_QUERY
    assert "VENDOR_SCOPE_KEY" not in HISTORICAL_FINDINGS_QUERY


def test_historical_query_falls_back_to_legacy_rows_and_masks_restricted_values(monkeypatch):
    monkeypatch.setenv("SA_HIST_PSEUDONYM_KEY", "test-key-with-at-least-32-bytes-value")
    legacy_row = _public_row()
    legacy_row.update(
        {
            "ACCOUNT_SCOPE_KEY": "account-a",
            "VENDOR_SCOPE_KEY": "vendor-a",
            "ACCOUNT_PUBLIC_REF": None,
            "VENDOR_PUBLIC_REF": None,
            "IDENTITY_PUBLIC_REF": None,
            "LINE_PUBLIC_REF": None,
            "PRIOR_SOURCE_PUBLIC_REF": None,
            "CURRENT_SOURCE_PUBLIC_REF": None,
            "SOURCE_PUBLIC_FINGERPRINT": None,
        }
    )
    columns = list(legacy_row)
    cursor = MagicMock()
    cursor.description = [(column,) for column in columns]
    cursor.fetchall.side_effect = [[], [tuple(legacy_row.values())]]
    connection = MagicMock()
    connection.cursor.return_value = cursor

    output = query_historical_findings(
        connection,
        account_scope_key="account-a",
        vendor_scope_key="vendor-a",
        limit=100,
    )

    assert len(output) == 1
    assert output[0]["account_ref"] == mask_scope_ref("account-a")
    assert output[0]["vendor_ref"] == mask_scope_ref("vendor-a")
    assert output[0]["prior_source_ref"] == "0123456789abcdef"
    assert "restricted-identity" not in json.dumps(output)
    assert cursor.execute.call_count == 2
    legacy_query, legacy_params = cursor.execute.call_args_list[1].args
    assert legacy_query == HISTORICAL_LEGACY_FINDINGS_QUERY
    assert legacy_params == ("account-a", "vendor-a", 100)
