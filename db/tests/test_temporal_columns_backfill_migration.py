from pathlib import Path


MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
BACKFILL_MIGRATION = MIGRATIONS_DIR / "V1.0.35__backfill_temporal_columns.sql"


TRACKED_TABLES = (
    "CONTRACTS",
    "INVOICES_REF",
    "SA_SERVICE_ORDER",
    "SA_ORDER_SERVICE",
    "SA_INVOICE_CHARGE",
    "SA_SERVICE_INSTANCE",
)


def test_backfill_migration_exists() -> None:
    assert BACKFILL_MIGRATION.exists()


def test_backfill_migration_scopes_database_and_schema() -> None:
    sql = BACKFILL_MIGRATION.read_text(encoding="utf-8")

    assert "USE DATABASE {{ database }};" in sql
    assert "USE SCHEMA {{ schema }};" in sql


def test_backfill_migration_adds_is_current_to_every_tracked_table() -> None:
    sql = BACKFILL_MIGRATION.read_text(encoding="utf-8").upper()

    for table in TRACKED_TABLES:
        assert (
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS "
            "IS_CURRENT BOOLEAN NOT NULL DEFAULT TRUE;"
        ) in sql, f"is_current backfill missing for {table}"


def test_backfill_migration_adds_version_no_to_every_tracked_table() -> None:
    sql = BACKFILL_MIGRATION.read_text(encoding="utf-8").upper()

    for table in TRACKED_TABLES:
        assert (
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS "
            "VERSION_NO NUMBER(10,0) NOT NULL DEFAULT 1;"
        ) in sql, f"version_no backfill missing for {table}"


def test_backfill_migration_is_forward_only_and_idempotent() -> None:
    sql = BACKFILL_MIGRATION.read_text(encoding="utf-8").upper()

    assert "DROP TABLE" not in sql
    assert "DROP COLUMN" not in sql
    assert "CREATE OR REPLACE" not in sql
