from pathlib import Path


MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
REPAIR_MIGRATION = MIGRATIONS_DIR / "V1.0.17__repair_legacy_line_index_charge_rows.sql"
ANOMALY_TIMESTAMP_MIGRATION = (
    MIGRATIONS_DIR / "V1.0.21__repair_anomalies_updated_at.sql"
)
BILLING_PERIOD_EVIDENCE_MIGRATION = (
    MIGRATIONS_DIR / "V1.0.22__duplicate_circuit_billing_period_evidence.sql"
)
CIRCUIT_ID_PERSISTENCE_MIGRATION = (
    MIGRATIONS_DIR / "V1.0.56__anomalies_persist_circuit_id.sql"
)


def test_legacy_line_index_repair_migration_exists() -> None:
    assert REPAIR_MIGRATION.exists()


def test_legacy_line_index_repair_targets_only_invoices_with_current_rows() -> None:
    sql = REPAIR_MIGRATION.read_text(encoding="utf-8").upper()

    assert "STALE_LINE_INDEX_CHARGE_REPAIR" in sql
    assert "LEGACY.LINE_INDEX IS NULL" in sql
    assert "INDEXED.LINE_INDEX IS NOT NULL" in sql
    assert "INDEXED.INVOICE_ID = LEGACY.INVOICE_ID" in sql


def test_legacy_line_index_repair_clears_stale_charges_and_anomalies() -> None:
    sql = REPAIR_MIGRATION.read_text(encoding="utf-8").upper()

    assert "DELETE FROM ANOMALIES" in sql
    assert "DETECTION_METHOD IN ('RULE', 'LLM')" in sql
    assert "DELETE FROM SA_INVOICE_CHARGE" in sql
    assert "LINE_INDEX IS NULL" in sql


def test_legacy_line_index_repair_resets_invoice_status_without_rerunning_detection() -> None:
    sql = REPAIR_MIGRATION.read_text(encoding="utf-8").upper()

    assert "UPDATE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT" in sql
    assert "ANOMALY_STATUS = NULL" in sql
    assert "DROP TABLE IF EXISTS STALE_LINE_INDEX_CHARGE_REPAIR" in sql
    assert "CALL SP_DETECT_ANOMALIES" not in sql
    assert "CALL SP_COMPARE_INVOICE_TO_CONTRACT" not in sql


def test_anomalies_updated_at_repair_is_a_forward_only_idempotent_migration() -> None:
    assert ANOMALY_TIMESTAMP_MIGRATION.exists()

    sql = ANOMALY_TIMESTAMP_MIGRATION.read_text(encoding="utf-8").upper()

    assert "USE DATABASE {{ DATABASE }};" in sql
    assert "USE SCHEMA {{ SCHEMA }};" in sql
    assert (
        "ALTER TABLE ANOMALIES ADD COLUMN IF NOT EXISTS "
        "UPDATED_AT TIMESTAMP_TZ;"
    ) in sql
    assert "CREATE OR REPLACE" not in sql
    assert "DROP TABLE" not in sql


def test_billing_period_evidence_migration_exists() -> None:
    assert BILLING_PERIOD_EVIDENCE_MIGRATION.exists()


def test_billing_period_evidence_migration_redeploys_sp_detect_anomalies() -> None:
    sql = BILLING_PERIOD_EVIDENCE_MIGRATION.read_text(encoding="utf-8")

    assert "USE DATABASE {{ database }};" in sql
    assert "USE SCHEMA {{ schema }};" in sql
    assert "CREATE OR REPLACE PROCEDURE sp_detect_anomalies(invoice_id VARCHAR)" in sql
    assert "GRANT USAGE ON PROCEDURE sp_detect_anomalies(VARCHAR) TO ROLE {{ etl_role }};" in sql
    assert "billing_period_start={_format_billing_period_date(charge.billing_period_start)}" in sql
    assert "billing_period_end={_format_billing_period_date(charge.billing_period_end)}" in sql
    assert 'return "unknown"' in sql
    # Detection grouping/threshold logic is untouched: still every additional
    # occurrence of a circuit_id is flagged regardless of billing period.
    assert "if total_occurrences <= 1:" in sql
    assert "def _format_billing_period_date(" in sql


def test_circuit_id_persistence_migration_exists() -> None:
    assert CIRCUIT_ID_PERSISTENCE_MIGRATION.exists()


def test_circuit_id_persistence_migration_is_forward_only_and_scoped() -> None:
    sql = CIRCUIT_ID_PERSISTENCE_MIGRATION.read_text(encoding="utf-8")
    sql_upper = sql.upper()

    # Scoped to a specific database/schema via the standard templated preamble.
    assert "USE DATABASE {{ database }};" in sql
    assert "USE SCHEMA {{ schema }};" in sql

    # Additive schema change: the ALTER TABLE must be present, idempotent, and
    # target the intended column. This guard exists because an earlier draft of
    # this migration was silently missing the ALTER TABLE line; catching a
    # missing/renamed column here is cheaper than catching it at deploy.
    assert (
        "ALTER TABLE ANOMALIES ADD COLUMN IF NOT EXISTS CIRCUIT_ID VARCHAR"
        in sql_upper
    )

    # Non-destructive: no drops or column redefinitions.
    assert "DROP TABLE" not in sql_upper
    assert "DROP COLUMN" not in sql_upper
    assert "ALTER COLUMN" not in sql_upper

    # Forward-only proc redeploy for the persistence change.
    assert "CREATE OR REPLACE PROCEDURE sp_detect_anomalies(invoice_id VARCHAR)" in sql


def test_circuit_id_persistence_migration_binds_new_column_in_merge() -> None:
    sql = CIRCUIT_ID_PERSISTENCE_MIGRATION.read_text(encoding="utf-8")

    # The MERGE must actually project and bind the new column, otherwise the
    # ALTER TABLE would ship a permanently-NULL column.
    assert "? AS circuit_id" in sql
    assert "target.circuit_id = source.circuit_id" in sql
    assert "source.circuit_id" in sql
    assert "anomaly.circuit_id," in sql


def test_circuit_id_persistence_migration_regrants_usage_on_procedure() -> None:
    """`CREATE OR REPLACE PROCEDURE` drops existing grants in Snowflake.

    Without an explicit re-grant, the deployed ETL role loses USAGE on
    sp_detect_anomalies and anomaly detection stops running silently after
    this migration ships. Guard the re-grant here so a future edit cannot
    reintroduce the regression flagged during code review.
    """
    sql = CIRCUIT_ID_PERSISTENCE_MIGRATION.read_text(encoding="utf-8")

    assert (
        "GRANT USAGE ON PROCEDURE sp_detect_anomalies(VARCHAR) TO ROLE {{ etl_role }};"
        in sql
    )
