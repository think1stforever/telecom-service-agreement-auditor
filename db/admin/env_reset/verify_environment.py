"""Post-restore verification: compare live Snowflake row counts against
expectations derived from the golden manifest.

Standalone and manually run (no polling). Reports pass/fail per check and exits
non-zero if any check fails, so an operator can confirm the environment is fully
repopulated after a reset + restore + (operator-triggered) invoice ingestion.

A Cosmos document-count helper (``cosmos_count``) is provided for reuse, but the
CLI currently verifies Snowflake row counts only.
"""

import argparse
import sys
from dataclasses import dataclass

from admin.env_reset import allowlists, golden_manifest


@dataclass(frozen=True)
class Check:
    name: str
    actual: int
    expected: int
    op: str
    passed: bool


@dataclass(frozen=True)
class VerifyReport:
    passed: int
    failed: int
    ok: bool


_COMPARATORS = {
    ">=": lambda actual, expected: actual >= expected,
    "==": lambda actual, expected: actual == expected,
}


def expected_counts_from_manifest(manifest) -> dict:
    return golden_manifest.count_by_category(manifest)


def evaluate(name: str, actual: int, expected: int, op: str = ">=") -> Check:
    comparator = _COMPARATORS.get(op)
    if comparator is None:
        raise ValueError(f"Unsupported comparator '{op}'")
    return Check(
        name=name,
        actual=actual,
        expected=expected,
        op=op,
        passed=comparator(actual, expected),
    )


def summarize(checks) -> VerifyReport:
    passed = sum(1 for c in checks if c.passed)
    failed = sum(1 for c in checks if not c.passed)
    return VerifyReport(passed=passed, failed=failed, ok=failed == 0)


def snowflake_count(conn, database: str, schema: str, table: str) -> int:
    cursor = conn.cursor()
    try:
        cursor.execute(f'SELECT COUNT(1) FROM "{database}"."{schema}"."{table}"')
        row = cursor.fetchone()
        return int(row[0]) if row else 0
    finally:
        cursor.close()


def cosmos_count(container) -> int:
    items = list(
        container.query_items(
            query="SELECT VALUE COUNT(1) FROM c",
            enable_cross_partition_query=True,
        )
    )
    return int(items[0]) if items else 0


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Verify environment after restore")
    parser.add_argument("--env", required=True, choices=sorted(allowlists.ENVIRONMENTS))
    parser.add_argument(
        "--manifest",
        required=True,
        help="Path to the golden dataset filelist.json (expected counts)",
    )
    parser.add_argument(
        "--schema",
        default="SERVICE_AGREEMENTS",
        choices=sorted(allowlists.TARGET_SNOWFLAKE_SCHEMAS),
        help="Snowflake schema holding the restored tables (allowlisted only)",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    target = allowlists.resolve_env(args.env)
    manifest = golden_manifest.load_manifest(args.manifest)
    expected = expected_counts_from_manifest(manifest)

    from admin.env_reset import snowflake_connection

    conn = snowflake_connection.connect(database=target.snowflake_database, env=args.env)
    checks = []
    try:
        checks.append(
            evaluate(
                "SA_SERVICE_ORDER",
                snowflake_count(conn, target.snowflake_database, args.schema, "SA_SERVICE_ORDER"),
                expected.get("sof", 0),
                op=">=",
            )
        )
        checks.append(
            evaluate(
                "INVOICES_REF",
                snowflake_count(conn, target.snowflake_database, args.schema, "INVOICES_REF"),
                expected.get("invoice", 0),
                op=">=",
            )
        )
    finally:
        conn.close()

    report = summarize(checks)
    print(f"[VERIFY] env={target.name} passed={report.passed} failed={report.failed}")
    for check in checks:
        status = "PASS" if check.passed else "FAIL"
        print(f"  [{status}] {check.name}: actual={check.actual} {check.op} expected={check.expected}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
