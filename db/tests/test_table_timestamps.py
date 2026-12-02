"""Schema-level tests for basic create + update timestamp coverage.

Every table must have a create-time timestamp column. Every table that
gets updated in-place after insert must also have updated_at. _HISTORY
tables are append-only so they only need archived_at.

These rules are independent of the temporal-versioning columns
(version_no / valid_from / valid_to / is_current / updated_by) tested
in test_temporal_schema.py - those apply only to the six tracked
entities; basic timestamps apply to every table in the schema.

Pure-text assertions: no Snowflake connection needed. Run alongside the
existing Python suite.
"""

import re
from pathlib import Path

import pytest


SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schema"
TABLES_SQL_PATH = SCHEMA_DIR / "003_tables.sql"
HISTORY_SQL_PATH = SCHEMA_DIR / "006_history_tables.sql"


# Acceptable column names for "when was this row created?". Domain-specific
# names like ingested_at (upstream-event arrival), detected_at (anomaly
# discovery), archived_at (history-row capture) are equally valid as the
# generic created_at - the contract is "a create timestamp exists", not
# "a column literally named created_at".
CREATE_TIMESTAMP_COLUMNS = (
    "created_at",
    "ingested_at",
    "detected_at",
    "archived_at",
)

# Tables that get modified in-place after insert. These MUST have updated_at.
MUTABLE_BASE_TABLES = (
    "CONTRACTS",
    "INVOICES_REF",
    "SA_DOCUMENT",
    "SA_SERVICE_ORDER",
    "SA_INVOICE_CHARGE",
    "SA_SERVICE_INSTANCE",
    "ANOMALIES",
)

# Append-only base tables (deduped on insert, never updated). Don't need
# updated_at, but still need a create timestamp.
APPEND_ONLY_BASE_TABLES = (
    "SA_LOCATION",
    "SA_ORDER_SERVICE",
)

ALL_BASE_TABLES = MUTABLE_BASE_TABLES + APPEND_ONLY_BASE_TABLES

# All shadow / archive tables. Append-only by design.
HISTORY_TABLES = (
    "CONTRACTS_HISTORY",
    "INVOICES_REF_HISTORY",
    "SA_SERVICE_ORDER_HISTORY",
    "SA_ORDER_SERVICE_HISTORY",
    "SA_INVOICE_CHARGE_HISTORY",
    "SA_SERVICE_INSTANCE_HISTORY",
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
    return TABLES_SQL_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def history_sql() -> str:
    return HISTORY_SQL_PATH.read_text(encoding="utf-8")


@pytest.mark.parametrize("table", ALL_BASE_TABLES)
def test_base_table_has_create_timestamp(tables_sql, table):
    block = _table_block(tables_sql, table)
    found = any(
        re.search(rf"\b{col}\b", block, re.IGNORECASE)
        for col in CREATE_TIMESTAMP_COLUMNS
    )
    assert found, (
        f"{table} must declare one of {CREATE_TIMESTAMP_COLUMNS} as a "
        "create-time timestamp"
    )


@pytest.mark.parametrize("table", MUTABLE_BASE_TABLES)
def test_mutable_base_table_has_updated_at(tables_sql, table):
    block = _table_block(tables_sql, table)
    assert re.search(r"\bupdated_at\b", block, re.IGNORECASE), (
        f"{table} can be modified in-place after insert; "
        "must declare updated_at"
    )


@pytest.mark.parametrize("table", APPEND_ONLY_BASE_TABLES)
def test_append_only_base_table_has_no_updated_at(tables_sql, table):
    block = _table_block(tables_sql, table)
    assert not re.search(r"\bupdated_at\b", block, re.IGNORECASE), (
        f"{table} is documented as append-only; remove updated_at "
        "or move the table to MUTABLE_BASE_TABLES with a comment "
        "explaining what mutates it"
    )


@pytest.mark.parametrize("table", HISTORY_TABLES)
def test_history_table_has_archived_at(history_sql, table):
    block = _table_block(history_sql, table)
    assert re.search(r"\barchived_at\b", block, re.IGNORECASE), (
        f"{table} must declare archived_at (the create timestamp for archive rows)"
    )
