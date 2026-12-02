"""Snowflake data reset: truncate base tables in the allowlisted target schemas
of the environment database while preserving schema (DDL) and protected tables.

The truncate list is discovered at runtime from ``INFORMATION_SCHEMA.TABLES`` so
it never drifts from the deployed schema. Guardrails:

* the target database must match the allowlist for the requested environment;
* only the allowlisted target schemas are in scope;
* system schemas (INFORMATION_SCHEMA) and protected tables are never truncated;
* dry-run is the default -- truncations run only with the ``--execute`` flag.
"""

import argparse
import sys
from dataclasses import dataclass, field

from admin.env_reset import allowlists

SYSTEM_SCHEMAS = frozenset({"INFORMATION_SCHEMA"})

DISCOVER_TABLES_SQL = (
    "SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE "
    "FROM INFORMATION_SCHEMA.TABLES "
    "WHERE TABLE_TYPE = 'BASE TABLE'"
)


@dataclass
class ResetResult:
    database: str
    dry_run: bool
    planned: list = field(default_factory=list)
    executed: list = field(default_factory=list)
    failed: list = field(default_factory=list)


def plan_truncations(rows, *, protected_tables, target_schemas=None, excluded_tables=None) -> list:
    protected = {t.casefold() for t in protected_tables}
    system = {s.casefold() for s in SYSTEM_SCHEMAS}
    targets = None if target_schemas is None else {s.casefold() for s in target_schemas}
    excluded = set() if excluded_tables is None else {
        (s.casefold(), t.casefold()) for s, t in excluded_tables
    }
    keep = []
    for schema, name, table_type in rows:
        if (table_type or "").strip().upper() != "BASE TABLE":
            continue
        schema_key = (schema or "").casefold()
        if schema_key in system:
            continue
        if targets is not None and schema_key not in targets:
            continue
        if (name or "").casefold() in protected:
            continue
        if (schema_key, (name or "").casefold()) in excluded:
            continue
        keep.append((schema, name))
    return sorted(keep)


def build_truncate_statement(database: str, schema: str, table: str) -> str:
    return f'TRUNCATE TABLE "{database}"."{schema}"."{table}"'


def discover_tables(conn, database: str) -> list:
    cursor = conn.cursor()
    try:
        cursor.execute(f'USE DATABASE "{database}"')
        cursor.execute(DISCOVER_TABLES_SQL)
        return list(cursor.fetchall())
    finally:
        cursor.close()


def execute_reset(
    conn,
    *,
    database,
    dry_run,
    protected_tables,
    target_schemas=None,
    excluded_tables=None,
    progress=None,
) -> ResetResult:
    rows = discover_tables(conn, database)
    planned = plan_truncations(
        rows,
        protected_tables=protected_tables,
        target_schemas=target_schemas,
        excluded_tables=excluded_tables,
    )
    result = ResetResult(database=database, dry_run=dry_run, planned=planned)

    if dry_run:
        return result

    total = len(planned)
    cursor = conn.cursor()
    try:
        for index, (schema, name) in enumerate(planned, start=1):
            try:
                cursor.execute(build_truncate_statement(database, schema, name))
                result.executed.append((schema, name))
                if progress is not None:
                    progress("ok", index, total, schema, name, None)
            except Exception as exc:  # noqa: BLE001 - report and continue
                result.failed.append((schema, name, str(exc)))
                if progress is not None:
                    progress("fail", index, total, schema, name, exc)
    finally:
        cursor.close()
    return result


def _connect(database: str, *, env: str = "dev"):
    from admin.env_reset import snowflake_connection

    return snowflake_connection.connect(database=database, env=env)


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Reset Snowflake data for an environment")
    parser.add_argument("--env", required=True, choices=sorted(allowlists.ENVIRONMENTS))
    parser.add_argument("--execute", action="store_true", help="Truncate tables (default dry-run)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    target = allowlists.resolve_env(args.env)
    allowlists.assert_allowed_snowflake_database(args.env, target.snowflake_database)

    dry_run = not args.execute

    def _progress(status, index, total, schema, name, exc):
        if status == "ok":
            print(f"  [{index}/{total}] OK    {schema}.{name}", flush=True)
        else:
            print(f"  [{index}/{total}] FAIL  {schema}.{name}: {exc}", flush=True)

    conn = _connect(target.snowflake_database, env=args.env)
    try:
        result = execute_reset(
            conn,
            database=target.snowflake_database,
            dry_run=dry_run,
            protected_tables=allowlists.PROTECTED_SNOWFLAKE_TABLES,
            target_schemas=allowlists.TARGET_SNOWFLAKE_SCHEMAS,
            excluded_tables=allowlists.EXCLUDED_SNOWFLAKE_TABLES,
            progress=None if dry_run else _progress,
        )
    finally:
        conn.close()

    mode = "DRY-RUN" if result.dry_run else "EXECUTE"
    print(f"[{mode}] database={result.database} tables_planned={len(result.planned)}")
    if result.dry_run:
        for schema, name in result.planned:
            print(f"  {schema}.{name}")
        print("[DRY-RUN] no tables truncated. Pass --execute to truncate.")
        return 0

    print(
        f"[EXECUTE] truncated={len(result.executed)} "
        f"failed={len(result.failed)} of {len(result.planned)}"
    )
    if result.failed:
        print("[EXECUTE] FAILURES:")
        for schema, name, error in result.failed:
            print(f"  {schema}.{name}: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
