"""Schema-level tests for INVOICE_EXTRACT_SCHEMA DDL.

Pure-text assertions on db/schema/020_invoice_extract_schema.sql.
Same pure-text pattern as the other schema DDL tests - no Snowflake
connection required, runs in CI alongside the existing Python suite.
"""

import re
from pathlib import Path

import pytest


SCHEMA_FILE = (
    Path(__file__).resolve().parent.parent
    / "schema"
    / "020_invoice_extract_schema.sql"
)


REQUIRED_TABLES = (
    "LLM_INVOICE_EXTRACT",
    "LLM_INVOICE_LINE",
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
        r"CREATE SCHEMA IF NOT EXISTS\s+TELECOM_AUDIT_DB_DEV\.INVOICE_EXTRACT_SCHEMA",
        sql_text,
        re.IGNORECASE,
    ), "Must create INVOICE_EXTRACT_SCHEMA in TELECOM_AUDIT_DB_DEV with IF NOT EXISTS"


def test_uses_admin_role_not_sysadmin(sql_text):
    assert re.search(
        r"USE ROLE\s+ADMIN_TELECOM_AUDIT_DB_DEV", sql_text, re.IGNORECASE
    ), "Must run as ADMIN_TELECOM_AUDIT_DB_DEV"
    assert not re.search(r"USE ROLE\s+SYSADMIN", sql_text, re.IGNORECASE)


@pytest.mark.parametrize("table", REQUIRED_TABLES)
def test_table_exists(sql_text, table):
    assert re.search(
        rf"CREATE TABLE IF NOT EXISTS\s+{table}\b", sql_text, re.IGNORECASE
    ), f"Required table {table} missing"


@pytest.mark.parametrize(
    "table,col",
    [
        ("LLM_INVOICE_EXTRACT", "ingested_at"),
        ("LLM_INVOICE_EXTRACT", "updated_at"),
        ("LLM_INVOICE_LINE", "ingested_at"),
    ],
)
def test_timestamp_coverage(sql_text, table, col):
    block = _table_block(sql_text, table)
    assert re.search(rf"\b{col}\b", block, re.IGNORECASE), (
        f"{table} must have {col}"
    )


@pytest.mark.parametrize("table", REQUIRED_TABLES)
def test_no_temporal_versioning_columns(sql_text, table):
    block = _table_block(sql_text, table)
    for col in ("version_no", "valid_from", "valid_to", "is_current"):
        assert not re.search(rf"\b{col}\b", block, re.IGNORECASE), (
            f"{table} has temporal column {col!r}; per stakeholder direction "
            "(2026-06-10) sibling schemas should NOT have temporal versioning"
        )


def test_extract_has_extraction_telemetry(sql_text):
    block = _table_block(sql_text, "LLM_INVOICE_EXTRACT")
    for col in (
        "extraction_method",
        "model_deployment",
        "prompt_version",
        "page_count",
        "tokens_in",
        "tokens_out",
        "latency_ms",
    ):
        assert re.search(rf"\b{col}\b", block, re.IGNORECASE), (
            f"LLM_INVOICE_EXTRACT must carry {col} (extraction telemetry)"
        )


def test_extract_has_audit_variants(sql_text):
    block = _table_block(sql_text, "LLM_INVOICE_EXTRACT")
    for col in (
        "vendor_identification",
        "payment_info",
        "warnings",
        "confidence_scores",
        "raw_json",
    ):
        # match: <col_name> ... VARIANT (whitespace-tolerant)
        assert re.search(
            rf"\b{col}\s+VARIANT", block, re.IGNORECASE
        ), f"LLM_INVOICE_EXTRACT.{col} must be VARIANT"


def test_extract_has_invoice_header_fields(sql_text):
    block = _table_block(sql_text, "LLM_INVOICE_EXTRACT")
    for col in (
        "vendor_name",
        "invoice_id",
        "pdf_file_url",
        "invoice_number",
        "invoice_date",
        "billing_period_start",
        "billing_period_end",
        "total_amount",
        "amount_due",
        "currency",
    ):
        assert re.search(rf"\b{col}\b", block, re.IGNORECASE), (
            f"LLM_INVOICE_EXTRACT must carry {col}"
        )


def test_line_has_required_fields(sql_text):
    block = _table_block(sql_text, "LLM_INVOICE_LINE")
    for col in (
        "invoice_extract_id",
        "line_seq",
        "description",
        "amount",
        "service_id",
        "ship_to_location",
        "source_table_index",
        "source_row_index",
        "raw_record",
    ):
        assert re.search(rf"\b{col}\b", block, re.IGNORECASE), (
            f"LLM_INVOICE_LINE must carry {col}"
        )


def test_line_references_extract(sql_text):
    block = _table_block(sql_text, "LLM_INVOICE_LINE")
    assert re.search(
        r"invoice_extract_id\s+VARCHAR\s+NOT\s+NULL\s+REFERENCES\s+LLM_INVOICE_EXTRACT\(invoice_extract_id\)",
        block,
        re.IGNORECASE,
    ), "LLM_INVOICE_LINE.invoice_extract_id must FK-reference LLM_INVOICE_EXTRACT"


def test_line_clusters_on_service_id(sql_text):
    assert re.search(
        r"ALTER\s+TABLE\s+LLM_INVOICE_LINE\s+CLUSTER\s+BY\s*\(\s*service_id",
        sql_text,
        re.IGNORECASE,
    ), "LLM_INVOICE_LINE should cluster on service_id (anomaly join key to USAC)"


@pytest.mark.parametrize(
    "dbr,grant_kind",
    [
        ("TELECOM_AUDIT_DBR_RO", "USAGE"),
        ("TELECOM_AUDIT_DBR_W", "USAGE"),
        ("TELECOM_AUDIT_DBR_ADMIN", "USAGE"),
    ],
)
def test_schema_usage_granted(sql_text, dbr, grant_kind):
    pattern = re.compile(
        rf"GRANT\s+{grant_kind}\s+ON\s+SCHEMA\s+INVOICE_EXTRACT_SCHEMA\s+TO\s+DATABASE\s+ROLE\s+{dbr}\b",
        re.IGNORECASE,
    )
    assert pattern.search(sql_text), (
        f"Missing: GRANT {grant_kind} ON SCHEMA INVOICE_EXTRACT_SCHEMA TO DATABASE ROLE {dbr}"
    )


def test_writer_role_has_select_for_merge(sql_text):
    pattern = re.compile(
        r"GRANT\s+[^;]*\bSELECT\b[^;]*ON\s+ALL\s+TABLES\s+IN\s+SCHEMA\s+"
        r"INVOICE_EXTRACT_SCHEMA[^;]*TO\s+DATABASE\s+ROLE\s+TELECOM_AUDIT_DBR_W\b",
        re.IGNORECASE | re.DOTALL,
    )
    assert pattern.search(sql_text), (
        "TELECOM_AUDIT_DBR_W needs SELECT to support natural-key checks / MERGE reads"
    )
    # Strip SQL line comments so the explanatory note doesn't trip the check.
    code_only = "\n".join(
        line for line in sql_text.splitlines() if not line.lstrip().startswith("--")
    )
    assert not re.search(
        r"GRANT[^;]*ON\s+FUTURE\s+TABLES", code_only, re.IGNORECASE | re.DOTALL
    ), (
        "ON FUTURE GRANTS need account-level MANAGE GRANTS (SECURITYADMIN). "
        "Run future-grant statements separately under SECURITYADMIN "
        "or extend that ask to cover INVOICE_EXTRACT_SCHEMA."
    )
