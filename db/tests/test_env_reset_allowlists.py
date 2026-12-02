import pytest

from admin.env_reset import allowlists


def test_resolve_env_dev_returns_expected_targets():
    target = allowlists.resolve_env("dev")
    assert target.snowflake_database == "TELECOM_AUDIT_DB_DEV"
    assert target.cosmos_account == "cosmos-telecom-audit-dev"


def test_resolve_env_stage_returns_expected_targets():
    target = allowlists.resolve_env("stage")
    assert target.snowflake_database == "TELECOM_AUDIT_DB_STAGE"
    assert target.cosmos_account == "cosmos-telecom-audit-stage"


def test_resolve_env_is_case_insensitive():
    assert allowlists.resolve_env("DEV").snowflake_database == "TELECOM_AUDIT_DB_DEV"


def test_resolve_env_rejects_unknown_environment():
    with pytest.raises(allowlists.GuardrailError):
        allowlists.resolve_env("prod")


def test_assert_allowed_snowflake_database_accepts_matching_target():
    allowlists.assert_allowed_snowflake_database("dev", "TELECOM_AUDIT_DB_DEV")


def test_assert_allowed_snowflake_database_rejects_mismatch():
    with pytest.raises(allowlists.GuardrailError):
        allowlists.assert_allowed_snowflake_database("dev", "TELECOM_AUDIT_DB_STAGE")


def test_assert_allowed_snowflake_database_rejects_prod_name():
    with pytest.raises(allowlists.GuardrailError):
        allowlists.assert_allowed_snowflake_database("dev", "TELECOM_AUDIT_DB_PROD")


def test_assert_allowed_cosmos_account_accepts_matching_target():
    allowlists.assert_allowed_cosmos_account("stage", "cosmos-telecom-audit-stage")


def test_assert_allowed_cosmos_account_rejects_mismatch():
    with pytest.raises(allowlists.GuardrailError):
        allowlists.assert_allowed_cosmos_account("stage", "cosmos-telecom-audit-dev")


def test_assert_allowed_cosmos_account_rejects_prod_account():
    with pytest.raises(allowlists.GuardrailError):
        allowlists.assert_allowed_cosmos_account("dev", "cosmos-telecom-audit-prod")


def test_assert_allowed_ingest_account_accepts_matching_target():
    allowlists.assert_allowed_ingest_account("dev", "sttelecomauditdev01")
    allowlists.assert_allowed_ingest_account("stage", "sttelecomauditstage01")


def test_assert_allowed_ingest_account_rejects_mismatch():
    with pytest.raises(allowlists.GuardrailError):
        allowlists.assert_allowed_ingest_account("dev", "sttelecomauditstage01")


def test_assert_allowed_ingest_account_rejects_prod_account():
    with pytest.raises(allowlists.GuardrailError):
        allowlists.assert_allowed_ingest_account("stage", "sttelecomauditprod01")


def test_protected_snowflake_table_is_case_insensitive():
    assert allowlists.is_protected_snowflake_table("SCHEMACHANGE_HISTORY")
    assert allowlists.is_protected_snowflake_table("schemachange_history")
    assert not allowlists.is_protected_snowflake_table("INVOICES_REF")


def test_protected_snowflake_tables_include_audit_and_backups():
    assert allowlists.is_protected_snowflake_table("TRUNCATION_AUDIT_LOG")
    assert allowlists.is_protected_snowflake_table("BACKUP_INVENTORY")
    assert allowlists.is_protected_snowflake_table("SA_DEMO_RULE1_BACKUP_INVENTORY")


def test_excluded_snowflake_table_is_schema_qualified_and_case_insensitive():
    assert allowlists.is_excluded_snowflake_table(
        "SERVICE_AGREEMENTS", "SERVICE_INVENTORY"
    )
    assert allowlists.is_excluded_snowflake_table(
        "service_agreements", "llm_invoice_extract"
    )
    assert allowlists.is_excluded_snowflake_table(
        "SERVICE_AGREEMENTS", "LLM_INVOICE_LINE"
    )
    assert not allowlists.is_excluded_snowflake_table(
        "INVOICE_EXTRACT_SCHEMA", "LLM_INVOICE_EXTRACT"
    )


def test_protected_cosmos_container_is_case_insensitive():
    assert allowlists.is_protected_cosmos_container("change_records")
    assert allowlists.is_protected_cosmos_container("CHANGE_RECORDS")
    assert not allowlists.is_protected_cosmos_container("invoices")
