"""Schema-level tests for the canonical circuit ID layer DDL.

Pure-text assertions on db/schema/030_canonical_circuit_views.sql and
db/migrations/R__canonical_circuit_views.sql.
No Snowflake connection required - runs in CI alongside the existing suite.
"""

import re
from pathlib import Path

import pytest

SCHEMA_FILE = (
    Path(__file__).resolve().parent.parent / "schema" / "030_canonical_circuit_views.sql"
)
MIGRATION_FILE = (
    Path(__file__).resolve().parent.parent / "migrations" / "R__canonical_circuit_views.sql"
)

REQUIRED_VIEWS = (
    "V_CIRCUIT_INVENTORY",
    "V_INVOICE_LINE",
    "V_CIRCUIT_ORDER_XREF",
    "V_CIRCUIT_MASTER",
    "V_CIRCUIT_UNMATCHED",
    "V_CIRCUIT_COVERAGE",
)

COVERAGE_COLUMNS = (
    "circuits_matched_all_three",
    "matched_inv_invoice_no_sof",
    "matched_inv_sof_no_invoice",
    "matched_invoice_sof_no_inv",
    "orphan_inventory_only",
    "orphan_invoice_only",
    "orphan_sof_only",
    "pct_fully_matched",
    "pct_in_inventory",
    "pct_in_invoice",
    "pct_in_sof",
)


@pytest.fixture(scope="module")
def schema_sql() -> str:
    return SCHEMA_FILE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def migration_sql() -> str:
    return MIGRATION_FILE.read_text(encoding="utf-8")


@pytest.mark.parametrize("view", REQUIRED_VIEWS)
def test_schema_creates_view(schema_sql, view):
    assert re.search(
        rf"CREATE OR REPLACE VIEW\s+{view}\b", schema_sql, re.IGNORECASE
    ), f"Schema file must define {view}"


@pytest.mark.parametrize("view", REQUIRED_VIEWS)
def test_migration_creates_view(migration_sql, view):
    assert re.search(
        rf"CREATE OR REPLACE VIEW\s+{view}\b", migration_sql, re.IGNORECASE
    ), f"Migration must define {view}"


def test_normalize_circuit_id_udf_in_schema(schema_sql):
    assert re.search(
        r"CREATE OR REPLACE FUNCTION\s+NORMALIZE_CIRCUIT_ID", schema_sql, re.IGNORECASE
    )


def test_normalize_street_addr_udf_in_schema(schema_sql):
    assert re.search(
        r"CREATE OR REPLACE FUNCTION\s+NORMALIZE_STREET_ADDR", schema_sql, re.IGNORECASE
    ), "NORMALIZE_STREET_ADDR UDF must be defined in schema file"


def test_normalize_street_addr_udf_in_migration(migration_sql):
    assert re.search(
        r"CREATE OR REPLACE FUNCTION\s+NORMALIZE_STREET_ADDR", migration_sql, re.IGNORECASE
    ), "NORMALIZE_STREET_ADDR UDF must be defined in migration file"


def test_inventory_view_normalizes_at_query_time(schema_sql):
    assert re.search(
        r"NORMALIZE_CIRCUIT_ID\s*\(\s*CIRCUIT_ID\s*\)\s+AS\s+CIRCUIT_ID", schema_sql, re.IGNORECASE
    ), "V_CIRCUIT_INVENTORY must apply NORMALIZE_CIRCUIT_ID at query time"


def test_inventory_view_row_number_uses_normalized_key(schema_sql):
    assert re.search(
        r"PARTITION BY\s+NORMALIZE_CIRCUIT_ID\s*\(\s*CIRCUIT_ID\s*\)", schema_sql, re.IGNORECASE
    ), "ROW_NUMBER() PARTITION must use the normalized key to collapse formatting variants"


def test_inventory_view_row_number_has_deterministic_tiebreaker(schema_sql):
    assert re.search(
        r"ORDER BY\s+SNAPSHOT_DATE\s+DESC.*LOAD_TIMESTAMP", schema_sql, re.IGNORECASE | re.DOTALL
    ), (
        "ROW_NUMBER() ORDER BY must include LOAD_TIMESTAMP as a tie-breaker "
        "to prevent non-determinism on same-date snapshots"
    )


def test_migration_inventory_view_row_number_has_deterministic_tiebreaker(migration_sql):
    assert re.search(
        r"ORDER BY\s+SNAPSHOT_DATE\s+DESC.*LOAD_TIMESTAMP", migration_sql, re.IGNORECASE | re.DOTALL
    ), "Migration ROW_NUMBER() ORDER BY must include LOAD_TIMESTAMP tie-breaker"


def test_master_view_coalesces_vendor_service_id(schema_sql):
    assert re.search(
        r"COALESCE\s*\(\s*MAX\s*\(\s*i\.VENDOR_SERVICE_ID\s*\)", schema_sql, re.IGNORECASE
    ), "V_CIRCUIT_MASTER.VENDOR_SERVICE_ID must COALESCE across all sources (not NULL for non-inventory rows)"


def test_master_view_joins_invoice_line(schema_sql):
    assert re.search(
        r"LEFT JOIN\s+V_INVOICE_LINE\b", schema_sql, re.IGNORECASE
    ), "V_CIRCUIT_MASTER must LEFT JOIN V_INVOICE_LINE to populate VENDOR_SERVICE_ID for invoice-only circuits"


def test_all_ids_cte_uses_distinct(schema_sql):
    assert re.search(
        r"SELECT\s+DISTINCT\s+CIRCUIT_ID.*INVOICE", schema_sql, re.IGNORECASE | re.DOTALL
    ), "all_ids CTE must use SELECT DISTINCT to prevent join explosion from multiple invoice lines per circuit"


def test_migration_all_ids_cte_uses_distinct(migration_sql):
    assert re.search(
        r"SELECT\s+DISTINCT\s+CIRCUIT_ID.*INVOICE", migration_sql, re.IGNORECASE | re.DOTALL
    ), "Migration all_ids CTE must use SELECT DISTINCT to prevent join explosion"


@pytest.mark.parametrize("col", COVERAGE_COLUMNS)
def test_coverage_view_selects_column_schema(schema_sql, col):
    assert re.search(rf"\b{col}\b", schema_sql, re.IGNORECASE), (
        f"V_CIRCUIT_COVERAGE must select {col}"
    )


@pytest.mark.parametrize("col", COVERAGE_COLUMNS)
def test_coverage_view_selects_column_migration(migration_sql, col):
    assert re.search(rf"\b{col}\b", migration_sql, re.IGNORECASE), (
        f"V_CIRCUIT_COVERAGE migration must select {col}"
    )


def test_unmatched_view_has_unmatched_reason(schema_sql):
    assert re.search(r"\bUNMATCHED_REASON\b", schema_sql, re.IGNORECASE), (
        "V_CIRCUIT_UNMATCHED must include UNMATCHED_REASON classification column"
    )


def test_unmatched_view_has_missing_from(schema_sql):
    assert re.search(r"\bMISSING_FROM\b", schema_sql, re.IGNORECASE), (
        "V_CIRCUIT_UNMATCHED must include MISSING_FROM pipe-separated column"
    )


def test_schema_migration_coverage_columns_in_sync(schema_sql, migration_sql):
    for col in COVERAGE_COLUMNS:
        in_schema = bool(re.search(rf"\b{col}\b", schema_sql, re.IGNORECASE))
        in_migration = bool(re.search(rf"\b{col}\b", migration_sql, re.IGNORECASE))
        assert in_schema == in_migration, (
            f"Column {col!r} present in schema={in_schema} but migration={in_migration}; "
            "schema and migration must stay in sync"
        )
