"""Schema-level tests for the USAC RHC reimbursements DDL.

Pure-text assertions on db/schema/010_usac_rhc_schema.sql so
accidentally dropping a table or grant in a future commit gets caught
in CI without a Snowflake connection.
"""

import re
from pathlib import Path

import pytest


SCHEMA_FILE = (
    Path(__file__).resolve().parent.parent
    / "schema"
    / "010_usac_rhc_schema.sql"
)


REQUIRED_TABLES = (
    "USAC_FRN",
    "USAC_HCP",
    "USAC_CREDIT",
)


@pytest.fixture(scope="module")
def sql_text() -> str:
    return SCHEMA_FILE.read_text(encoding="utf-8")


def _table_block(sql: str, table_name: str) -> str:
    pattern = re.compile(
        rf"CREATE TABLE IF NOT EXISTS\s+{table_name}\s*\((.*?)\);",
        re.DOTALL | re.IGNORECASE,
    )
    match = pattern.search(sql)
    assert match is not None, f"Table {table_name!r} not found in DDL"
    return match.group(1)


def test_creates_schema_with_if_not_exists(sql_text):
    assert re.search(
        r"CREATE SCHEMA IF NOT EXISTS\s+TELECOM_AUDIT_DB_DEV\.USAC_RHC_SCHEMA",
        sql_text,
        re.IGNORECASE,
    ), "Must create the USAC_RHC_SCHEMA in TELECOM_AUDIT_DB_DEV with IF NOT EXISTS"


def test_uses_admin_role_not_sysadmin(sql_text):
    assert re.search(
        r"USE ROLE\s+ADMIN_TELECOM_AUDIT_DB_DEV", sql_text, re.IGNORECASE
    ), "Must run as ADMIN_TELECOM_AUDIT_DB_DEV (we don't have SYSADMIN)"
    assert not re.search(r"USE ROLE\s+SYSADMIN", sql_text, re.IGNORECASE), (
        "Should not USE ROLE SYSADMIN (executor doesn't have it)"
    )


@pytest.mark.parametrize("table", REQUIRED_TABLES)
def test_table_exists(sql_text, table):
    pattern = re.compile(
        rf"CREATE TABLE IF NOT EXISTS\s+{table}\b", re.IGNORECASE
    )
    assert pattern.search(sql_text), f"Required table {table} missing"


@pytest.mark.parametrize("table", REQUIRED_TABLES)
def test_table_has_create_timestamp(sql_text, table):
    block = _table_block(sql_text, table)
    found = any(
        re.search(rf"\b{col}\b", block, re.IGNORECASE)
        for col in ("created_at", "ingested_at", "first_seen_at")
    )
    assert found, (
        f"{table} must have a create timestamp "
        "(created_at | ingested_at | first_seen_at)"
    )


@pytest.mark.parametrize("table", REQUIRED_TABLES)
def test_mutable_table_has_updated_at(sql_text, table):
    block = _table_block(sql_text, table)
    assert re.search(r"\bupdated_at\b", block, re.IGNORECASE), (
        f"{table} can be modified after insert; must have updated_at"
    )


@pytest.mark.parametrize("table", REQUIRED_TABLES)
def test_table_has_no_temporal_versioning_columns(sql_text, table):
    block = _table_block(sql_text, table)
    forbidden = ("version_no", "valid_from", "valid_to", "is_current")
    for col in forbidden:
        assert not re.search(rf"\b{col}\b", block, re.IGNORECASE), (
            f"{table} has temporal column {col!r}; per stakeholder direction "
            "(2026-06-10) USAC tables should NOT have temporal versioning"
        )


def test_credit_has_idempotent_load_columns(sql_text):
    block = _table_block(sql_text, "USAC_CREDIT")
    for col in ("source_row_hash", "source_file", "source_fy"):
        assert re.search(rf"\b{col}\b", block, re.IGNORECASE), (
            f"USAC_CREDIT must have {col} for idempotent CSV re-ingest"
        )


def test_credit_has_required_anomaly_join_keys(sql_text):
    block = _table_block(sql_text, "USAC_CREDIT")
    for col in (
        "circuit_account_number",
        "circuit_number",
        "circuit_sub_account",
        "frn_number",
        "hcp_no",
    ):
        assert re.search(rf"\b{col}\b", block, re.IGNORECASE), (
            f"USAC_CREDIT must carry {col} for anomaly-time joins"
        )


def test_credit_amount_is_required(sql_text):
    block = _table_block(sql_text, "USAC_CREDIT")
    assert re.search(
        r"\bcredit_amount\b\s+NUMBER\(\d+,\d+\)\s+NOT\s+NULL", block, re.IGNORECASE
    ), "USAC_CREDIT.credit_amount must be NUMBER NOT NULL"


def test_credit_clusters_for_circuit_join(sql_text):
    assert re.search(
        r"ALTER\s+TABLE\s+USAC_CREDIT\s+CLUSTER\s+BY\s*\(\s*circuit_account_number",
        sql_text,
        re.IGNORECASE,
    ), "USAC_CREDIT should cluster on circuit_account_number for anomaly joins"


@pytest.mark.parametrize(
    "dbr,table,grant_kind",
    [
        ("TELECOM_AUDIT_DBR_RO", "USAC_RHC_SCHEMA", "USAGE"),
        ("TELECOM_AUDIT_DBR_W", "USAC_RHC_SCHEMA", "USAGE"),
        ("TELECOM_AUDIT_DBR_ADMIN", "USAC_RHC_SCHEMA", "USAGE"),
    ],
)
def test_schema_usage_granted(sql_text, dbr, table, grant_kind):
    pattern = re.compile(
        rf"GRANT\s+{grant_kind}\s+ON\s+SCHEMA\s+{table}\s+TO\s+DATABASE\s+ROLE\s+{dbr}\b",
        re.IGNORECASE,
    )
    assert pattern.search(sql_text), (
        f"Missing: GRANT {grant_kind} ON SCHEMA {table} TO DATABASE ROLE {dbr}"
    )


def test_does_not_grant_on_future_tables(sql_text):
    # ON FUTURE GRANTS require account-level MANAGE GRANTS (SECURITYADMIN only).
    # The app-team's ADMIN_TELECOM_AUDIT_DB_DEV doesn't have it, so future-grant
    # statements must NOT live in this file -- they belong in a SECURITYADMIN script.
    # Strip SQL line comments before scanning so the explanatory note inside
    # the file (which mentions the forbidden phrase) doesn't trip the check.
    code_only = "\n".join(
        line for line in sql_text.splitlines() if not line.lstrip().startswith("--")
    )
    assert not re.search(
        r"GRANT[^;]*ON\s+FUTURE\s+TABLES", code_only, re.IGNORECASE | re.DOTALL
    ), (
        "Do not include 'GRANT ... ON FUTURE TABLES' as an executable statement. "
        "Run future-grant statements separately under SECURITYADMIN"
    )
