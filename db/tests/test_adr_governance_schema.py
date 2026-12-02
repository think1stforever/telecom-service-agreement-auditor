"""Schema, migration, retirement, and Cortex semantic-model tests for ADRs."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

DB_ROOT = Path(__file__).resolve().parent.parent
MIGRATION_V61 = (
    DB_ROOT / "migrations" / "V1.0.61__adr_governance_confidence_and_four_way_rules.sql"
)
TABLES_SQL = DB_ROOT / "schema" / "003_tables.sql"
GRANTS_SQL = DB_ROOT / "schema" / "005_roles_and_grants.sql"
SEMANTIC_MODEL = DB_ROOT / "cortex" / "semantic_model.yaml"
RETIRED_INTERIM_SQL = DB_ROOT / "schema" / "031_interim_anomaly_detector.sql"
RETIRED_AGENT_DOC = DB_ROOT / "snowflake-data.agent.md"
ENV_RESET_README = DB_ROOT / "admin" / "env_reset" / "README.md"
SP_DETECT_TESTS = DB_ROOT / "snowpark" / "tests" / "test_sp_detect_anomalies.py"

EXPECTED_RULE_CONFIG_KEYS = (
    "price_variance_low_pct",
    "price_variance_medium_pct",
    "price_variance_high_pct",
    "price_variance_critical_pct",
    "underbilling_severity",
    "extraction_review_threshold",
    "match_auto_approve_threshold",
    "idle_circuit_days",
    "idle_circuit_max_utilization_pct",
    "sla_min_qoe_score",
    "invoice_approval_threshold_usd",
)


def _table_block(sql: str, table_name: str) -> str:
    match = re.search(
        rf"CREATE TABLE IF NOT EXISTS\s+{table_name}\s*\((.*?)\);",
        sql,
        re.DOTALL | re.IGNORECASE,
    )
    assert match is not None, f"Table {table_name!r} not found in DDL"
    return match.group(1)


@pytest.fixture(scope="module")
def migration_sql() -> str:
    assert MIGRATION_V61.exists()
    return MIGRATION_V61.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def tables_sql() -> str:
    return TABLES_SQL.read_text(encoding="utf-8")


def test_retired_files_are_removed_and_legacy_portal_name_replaced() -> None:
    assert not RETIRED_INTERIM_SQL.exists()
    assert not RETIRED_AGENT_DOC.exists()
    for path in (ENV_RESET_README, GRANTS_SQL, SP_DETECT_TESTS):
        content = path.read_text(encoding="utf-8")
        assert "Telecom Audit Portal" not in content, f"Legacy branding remains in {path}"


def test_v61_migration_scopes_jinja_vars_and_is_forward_only(migration_sql: str) -> None:
    assert "USE ROLE {{ ddl_role }};" in migration_sql
    assert "USE DATABASE {{ database }};" in migration_sql
    assert "USE SCHEMA {{ schema }};" in migration_sql
    sql_upper = migration_sql.upper()
    assert "DROP TABLE" not in sql_upper
    assert "DROP COLUMN" not in sql_upper
    assert "CREATE OR REPLACE TABLE" not in sql_upper
    assert "CREATE OR REPLACE PROCEDURE sp_detect_anomalies(invoice_id VARCHAR)" in migration_sql
    assert (
        "GRANT USAGE ON PROCEDURE sp_detect_anomalies(VARCHAR) TO ROLE {{ etl_role }};"
        in migration_sql
    )


def test_v61_defines_new_tables_and_seed_config(migration_sql: str, tables_sql: str) -> None:
    for sql in (migration_sql, tables_sql):
        rule_block = _table_block(sql, "SA_RULE_CONFIG")
        for col in ("config_key", "config_value", "value_type", "description", "updated_at", "updated_by"):
            assert re.search(rf"\b{col}\b", rule_block, re.IGNORECASE)

        dq_block = _table_block(sql, "DATA_QUALITY_EXCEPTION")
        for col in (
            "exception_id",
            "source_table",
            "source_record_id",
            "rule_code",
            "severity",
            "field_name",
            "message",
            "status",
            "owner",
            "created_at",
            "resolved_at",
            "updated_at",
        ):
            assert re.search(rf"\b{col}\b", dq_block, re.IGNORECASE)

        tel_block = _table_block(sql, "SA_TELEMETRY_OBSERVATION")
        for col in (
            "observation_id",
            "circuit_id",
            "normalized_circuit_id",
            "site_code",
            "window_start",
            "window_end",
            "avg_utilization_pct",
            "active_days_30d",
            "mean_qoe_score",
            "availability_pct",
            "last_seen_at",
            "source_system",
            "ingested_at",
            "updated_at",
        ):
            assert re.search(rf"\b{col}\b", tel_block, re.IGNORECASE)

    assert "MERGE INTO SA_RULE_CONFIG" in migration_sql.upper()
    for key in EXPECTED_RULE_CONFIG_KEYS:
        assert f"'{key}'" in migration_sql


@pytest.mark.parametrize(
    "table,column,col_type",
    [
        ("SA_DOCUMENT", "document_hash", "VARCHAR(64)"),
        ("SA_DOCUMENT", "extraction_confidence", "FLOAT"),
        ("SA_ORDER_SERVICE", "extraction_confidence", "FLOAT"),
        ("SA_LOCATION", "normalized_address_key", "VARCHAR(512)"),
        ("SA_LOCATION", "latitude", "FLOAT"),
        ("SA_LOCATION", "longitude", "FLOAT"),
        ("SA_INVOICE_CHARGE", "match_confidence", "FLOAT"),
        ("SA_INVOICE_CHARGE", "raw_record", "VARIANT"),
        ("SA_SERVICE_INSTANCE", "match_confidence", "FLOAT"),
        ("ANOMALIES", "prompt_version", "VARCHAR(32)"),
        ("ANOMALIES", "prompt_hash", "VARCHAR(64)"),
        ("ANOMALIES", "model_id", "VARCHAR(64)"),
        ("ANOMALIES", "billing_direction", "VARCHAR(16)"),
    ],
)
def test_v61_and_schema_add_governance_columns(
    migration_sql: str, tables_sql: str, table: str, column: str, col_type: str
) -> None:
    expected_alter = f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {col_type};"
    assert expected_alter.upper() in migration_sql.upper()

    block = _table_block(tables_sql, table)
    assert re.search(rf"\b{column}\b\s+{re.escape(col_type)}", block, re.IGNORECASE)


def test_v61_grants_runtime_etl_role_privileges(migration_sql: str) -> None:
    for table in ("SA_RULE_CONFIG", "DATA_QUALITY_EXCEPTION", "SA_TELEMETRY_OBSERVATION"):
        assert (
            f"GRANT SELECT, INSERT, UPDATE ON TABLE {table} TO ROLE {{{{ etl_role }}}};"
            in migration_sql
        )


def test_cortex_semantic_model_includes_new_tables_and_columns() -> None:
    data = yaml.safe_load(SEMANTIC_MODEL.read_text(encoding="utf-8"))
    tables = {entry["name"]: entry for entry in data["tables"]}

    for name in ("SA_RULE_CONFIG", "DATA_QUALITY_EXCEPTION", "SA_TELEMETRY_OBSERVATION"):
        assert name in tables
        base = tables[name]["base_table"]
        assert base == {
            "database": "TELECOM_AUDIT_DB_DEV",
            "schema": "SERVICE_AGREEMENTS",
            "table": name,
        }

    assert "billing_direction" in tables["ANOMALIES"]["dimensions"]
    charge_measures = {m["name"] for m in tables["SA_INVOICE_CHARGE"]["measures"]}
    assert "match_confidence" in charge_measures
    inst_measures = {m["name"] for m in tables["SA_SERVICE_INSTANCE"]["measures"]}
    assert "match_confidence" in inst_measures
