import json

import pytest

from admin.env_reset import allowlists, golden_manifest, verify_environment


class FakeCursor:
    def __init__(self, value):
        self._value = value

    def execute(self, sql, params=None):
        return self

    def fetchone(self):
        return (self._value,)

    def close(self):
        pass


class FakeConnection:
    def __init__(self, value):
        self._value = value

    def cursor(self):
        return FakeCursor(self._value)


class FakeContainer:
    def __init__(self, count):
        self._count = count

    def query_items(self, query, enable_cross_partition_query=True):
        return [self._count]


def _write_manifest(tmp_path):
    files = (
        [{"name": f"SOF/x{i}.pdf", "size": 1, "contentType": "application/pdf"} for i in range(3)]
        + [{"name": f"Inventory/y{i}.csv", "size": 1, "contentType": "text/csv"} for i in range(2)]
        + [{"name": f"Invoices/z{i}.pdf", "size": 1, "contentType": "application/pdf"} for i in range(4)]
    )
    path = tmp_path / "filelist.json"
    path.write_text(json.dumps({"files": files}), encoding="utf-8")
    return path


def test_expected_counts_from_manifest(tmp_path):
    manifest = golden_manifest.load_manifest(_write_manifest(tmp_path))
    counts = verify_environment.expected_counts_from_manifest(manifest)
    assert counts == {"sof": 3, "inventory": 2, "invoice": 4}


def test_evaluate_ge_passes_when_actual_meets_threshold():
    check = verify_environment.evaluate("sof", actual=5, expected=3, op=">=")
    assert check.passed is True


def test_evaluate_ge_fails_when_actual_below_threshold():
    check = verify_environment.evaluate("sof", actual=1, expected=3, op=">=")
    assert check.passed is False


def test_evaluate_eq_requires_exact_match():
    assert verify_environment.evaluate("x", actual=3, expected=3, op="==").passed
    assert not verify_environment.evaluate("x", actual=4, expected=3, op="==").passed


def test_summarize_reports_all_passed():
    checks = [
        verify_environment.evaluate("a", 3, 3, "=="),
        verify_environment.evaluate("b", 5, 3, ">="),
    ]
    report = verify_environment.summarize(checks)
    assert report.passed == 2
    assert report.failed == 0
    assert report.ok is True


def test_summarize_reports_failures():
    checks = [
        verify_environment.evaluate("a", 1, 3, ">="),
        verify_environment.evaluate("b", 3, 3, "=="),
    ]
    report = verify_environment.summarize(checks)
    assert report.failed == 1
    assert report.ok is False


def test_snowflake_count_reads_scalar():
    conn = FakeConnection(42)
    count = verify_environment.snowflake_count(
        conn, "TELECOM_AUDIT_DB_DEV", "SERVICE_AGREEMENTS", "INVOICES_REF"
    )
    assert count == 42


def test_cosmos_count_reads_scalar():
    count = verify_environment.cosmos_count(FakeContainer(7))
    assert count == 7


def test_parse_args_accepts_allowlisted_schema():
    for schema in allowlists.TARGET_SNOWFLAKE_SCHEMAS:
        args = verify_environment._parse_args(
            ["--env", "dev", "--manifest", "m.json", "--schema", schema]
        )
        assert args.schema == schema


def test_parse_args_rejects_non_allowlisted_schema():
    with pytest.raises(SystemExit):
        verify_environment._parse_args(
            ["--env", "dev", "--manifest", "m.json", "--schema", "PUBLIC\"; DROP"]
        )
