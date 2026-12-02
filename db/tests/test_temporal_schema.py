"""Schema-level tests for temporal versioning columns and history tables.

These tests parse the SQL DDL files as text and assert that the temporal
columns and history shadow tables exist on every entity that the team
elected to track changes over time for: contracts, invoices, service
orders, ordered services, invoice charges, and service instances.

Pure-text assertions: no Snowflake connection needed. They guard against
accidental regressions where a developer drops a temporal column or a
history table without intending to.
"""

import re
from pathlib import Path

import pytest


SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schema"
TABLES_SQL = SCHEMA_DIR / "003_tables.sql"
HISTORY_SQL = SCHEMA_DIR / "006_history_tables.sql"
GRANTS_SQL = SCHEMA_DIR / "005_roles_and_grants.sql"


TRACKED_TABLES = (
    "CONTRACTS",
    "INVOICES_REF",
    "SA_SERVICE_ORDER",
    "SA_ORDER_SERVICE",
    "SA_INVOICE_CHARGE",
    "SA_SERVICE_INSTANCE",
)

TEMPORAL_COLUMNS = (
    "version_no",
    "valid_from",
    "valid_to",
    "is_current",
    "updated_by",
)


def _table_block(sql: str, table_name: str) -> str:
    pattern = re.compile(
        rf"CREATE TABLE IF NOT EXISTS\s+{table_name}\s*\((.*?)\);",
        re.DOTALL | re.IGNORECASE,
    )
    match = pattern.search(sql)
    assert match is not None, f"Table {table_name!r} not found in DDL"
    return match.group(1)


@pytest.fixture(scope="module")
def tables_sql() -> str:
    return TABLES_SQL.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def history_sql() -> str:
    return HISTORY_SQL.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def grants_sql() -> str:
    return GRANTS_SQL.read_text(encoding="utf-8")


@pytest.mark.parametrize("table", TRACKED_TABLES)
@pytest.mark.parametrize("column", TEMPORAL_COLUMNS)
def test_base_table_has_temporal_column(tables_sql, table, column):
    block = _table_block(tables_sql, table)
    assert re.search(rf"\b{column}\b", block, re.IGNORECASE), (
        f"Column {column!r} missing from {table}"
    )


@pytest.mark.parametrize("table", TRACKED_TABLES)
def test_base_table_version_no_defaults_to_one(tables_sql, table):
    block = _table_block(tables_sql, table)
    pattern = re.compile(
        r"\bversion_no\b\s+NUMBER\(\d+,\d+\)\s+NOT\s+NULL\s+DEFAULT\s+1\b",
        re.IGNORECASE,
    )
    assert pattern.search(block), (
        f"version_no must DEFAULT 1 on {table} so first INSERT records v1"
    )


@pytest.mark.parametrize("table", TRACKED_TABLES)
def test_base_table_is_current_defaults_to_true(tables_sql, table):
    block = _table_block(tables_sql, table)
    pattern = re.compile(
        r"\bis_current\b[^,]*\bDEFAULT\s+TRUE\b", re.IGNORECASE
    )
    assert pattern.search(block), (
        f"is_current must DEFAULT TRUE on {table} so new rows are queryable "
        "without an explicit WHERE filter"
    )


@pytest.mark.parametrize("table", TRACKED_TABLES)
def test_history_table_exists(history_sql, table):
    history_table = f"{table}_HISTORY"
    pattern = re.compile(
        rf"CREATE TABLE IF NOT EXISTS\s+{history_table}\b", re.IGNORECASE
    )
    assert pattern.search(history_sql), (
        f"Shadow table {history_table} not found in 006_history_tables.sql"
    )


@pytest.mark.parametrize("table", TRACKED_TABLES)
def test_history_table_has_archive_metadata(history_sql, table):
    history_table = f"{table}_HISTORY"
    block = _table_block(history_sql, history_table)
    for column in ("archived_at", "archived_by", "change_type"):
        assert re.search(rf"\b{column}\b", block, re.IGNORECASE), (
            f"Column {column!r} missing from {history_table}"
        )


@pytest.mark.parametrize("role", ["SA_INGEST_ROLE", "SA_PROC_ROLE"])
@pytest.mark.parametrize("table", TRACKED_TABLES)
def test_history_table_grants_for_writer_roles(grants_sql, table, role):
    history_table = f"{table}_HISTORY"
    pattern = re.compile(
        rf"GRANT\s+INSERT[^;]*\b{history_table}\b[^;]*{role}",
        re.IGNORECASE | re.DOTALL,
    )
    assert pattern.search(grants_sql), (
        f"{role} must have INSERT on {history_table}"
    )
