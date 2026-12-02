from admin.env_reset import reset_snowflake


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return self

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class FakeConnection:
    def __init__(self, rows):
        self.cursor_obj = FakeCursor(rows)

    def cursor(self):
        return self.cursor_obj

    def close(self):
        pass


def test_plan_truncations_keeps_base_tables_only():
    rows = [
        ("SERVICE_AGREEMENTS", "INVOICES_REF", "BASE TABLE"),
        ("SERVICE_AGREEMENTS", "SOME_VIEW", "VIEW"),
    ]
    plan = reset_snowflake.plan_truncations(rows, protected_tables=frozenset())
    assert plan == [("SERVICE_AGREEMENTS", "INVOICES_REF")]


def test_plan_truncations_excludes_information_schema():
    rows = [
        ("INFORMATION_SCHEMA", "TABLES", "BASE TABLE"),
        ("SERVICE_AGREEMENTS", "ANOMALIES", "BASE TABLE"),
    ]
    plan = reset_snowflake.plan_truncations(rows, protected_tables=frozenset())
    assert plan == [("SERVICE_AGREEMENTS", "ANOMALIES")]


def test_plan_truncations_excludes_protected_tables():
    rows = [
        ("SERVICE_AGREEMENTS", "SCHEMACHANGE_HISTORY", "BASE TABLE"),
        ("SERVICE_AGREEMENTS", "ANOMALIES", "BASE TABLE"),
    ]
    plan = reset_snowflake.plan_truncations(
        rows, protected_tables=frozenset({"SCHEMACHANGE_HISTORY"})
    )
    assert plan == [("SERVICE_AGREEMENTS", "ANOMALIES")]


def test_plan_truncations_protected_match_is_case_insensitive():
    rows = [("SERVICE_AGREEMENTS", "schemachange_history", "BASE TABLE")]
    plan = reset_snowflake.plan_truncations(
        rows, protected_tables=frozenset({"SCHEMACHANGE_HISTORY"})
    )
    assert plan == []


def test_plan_truncations_is_sorted():
    rows = [
        ("ZZZ", "B", "BASE TABLE"),
        ("AAA", "B", "BASE TABLE"),
        ("AAA", "A", "BASE TABLE"),
    ]
    plan = reset_snowflake.plan_truncations(rows, protected_tables=frozenset())
    assert plan == [("AAA", "A"), ("AAA", "B"), ("ZZZ", "B")]


def test_plan_truncations_restricts_to_target_schemas():
    rows = [
        ("SERVICE_AGREEMENTS", "ANOMALIES", "BASE TABLE"),
        ("VENDOR_INVENTORY", "SERVICE_INVENTORY", "BASE TABLE"),
        ("SERVICE_ORDER_FORMS", "SOF_ORDER", "BASE TABLE"),
        ("USAC_RHC_SCHEMA", "USAC_FRN", "BASE TABLE"),
    ]
    plan = reset_snowflake.plan_truncations(
        rows,
        protected_tables=frozenset(),
        target_schemas=frozenset({"SERVICE_AGREEMENTS", "USAC_RHC_SCHEMA"}),
    )
    assert plan == [
        ("SERVICE_AGREEMENTS", "ANOMALIES"),
        ("USAC_RHC_SCHEMA", "USAC_FRN"),
    ]


def test_plan_truncations_target_schema_match_is_case_insensitive():
    rows = [("service_agreements", "ANOMALIES", "BASE TABLE")]
    plan = reset_snowflake.plan_truncations(
        rows,
        protected_tables=frozenset(),
        target_schemas=frozenset({"SERVICE_AGREEMENTS"}),
    )
    assert plan == [("service_agreements", "ANOMALIES")]


def test_plan_truncations_excludes_schema_qualified_tables():
    rows = [
        ("SERVICE_AGREEMENTS", "LLM_INVOICE_EXTRACT", "BASE TABLE"),
        ("SERVICE_AGREEMENTS", "ANOMALIES", "BASE TABLE"),
        ("INVOICE_EXTRACT_SCHEMA", "LLM_INVOICE_EXTRACT", "BASE TABLE"),
    ]
    plan = reset_snowflake.plan_truncations(
        rows,
        protected_tables=frozenset(),
        excluded_tables=frozenset(
            {("SERVICE_AGREEMENTS", "LLM_INVOICE_EXTRACT")}
        ),
    )
    assert plan == [
        ("INVOICE_EXTRACT_SCHEMA", "LLM_INVOICE_EXTRACT"),
        ("SERVICE_AGREEMENTS", "ANOMALIES"),
    ]


def test_plan_truncations_exclusion_match_is_case_insensitive():
    rows = [("service_agreements", "service_inventory", "BASE TABLE")]
    plan = reset_snowflake.plan_truncations(
        rows,
        protected_tables=frozenset(),
        excluded_tables=frozenset({("SERVICE_AGREEMENTS", "SERVICE_INVENTORY")}),
    )
    assert plan == []


def test_build_truncate_statement_quotes_identifiers():
    stmt = reset_snowflake.build_truncate_statement(
        "TELECOM_AUDIT_DB_DEV", "SERVICE_AGREEMENTS", "INVOICES_REF"
    )
    assert (
        stmt
        == 'TRUNCATE TABLE "TELECOM_AUDIT_DB_DEV"."SERVICE_AGREEMENTS"."INVOICES_REF"'
    )


def test_execute_reset_dry_run_does_not_truncate():
    rows = [("SERVICE_AGREEMENTS", "ANOMALIES", "BASE TABLE")]
    conn = FakeConnection(rows)

    result = reset_snowflake.execute_reset(
        conn,
        database="TELECOM_AUDIT_DB_DEV",
        dry_run=True,
        protected_tables=frozenset({"SCHEMACHANGE_HISTORY"}),
    )

    truncates = [s for s, _ in conn.cursor_obj.executed if s.startswith("TRUNCATE")]
    assert truncates == []
    assert result.planned == [("SERVICE_AGREEMENTS", "ANOMALIES")]
    assert result.executed == []


def test_execute_reset_executes_truncations_when_not_dry_run():
    rows = [
        ("SERVICE_AGREEMENTS", "ANOMALIES", "BASE TABLE"),
        ("SERVICE_AGREEMENTS", "SCHEMACHANGE_HISTORY", "BASE TABLE"),
    ]
    conn = FakeConnection(rows)

    result = reset_snowflake.execute_reset(
        conn,
        database="TELECOM_AUDIT_DB_DEV",
        dry_run=False,
        protected_tables=frozenset({"SCHEMACHANGE_HISTORY"}),
    )

    truncates = [s for s, _ in conn.cursor_obj.executed if s.startswith("TRUNCATE")]
    assert truncates == [
        'TRUNCATE TABLE "TELECOM_AUDIT_DB_DEV"."SERVICE_AGREEMENTS"."ANOMALIES"'
    ]
    assert result.executed == [("SERVICE_AGREEMENTS", "ANOMALIES")]


class RaisingCursor(FakeCursor):
    def __init__(self, rows, fail_on):
        super().__init__(rows)
        self._fail_on = fail_on

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if any(f'."{target}"' in sql for target in self._fail_on):
            raise RuntimeError(f"insufficient privileges on {sql}")
        return self


class RaisingConnection(FakeConnection):
    def __init__(self, rows, fail_on):
        self.cursor_obj = RaisingCursor(rows, fail_on)


def test_execute_reset_continues_after_failure_and_records_it():
    rows = [
        ("SERVICE_AGREEMENTS", "ANOMALIES", "BASE TABLE"),
        ("SERVICE_AGREEMENTS", "BACKUP_INVENTORY", "BASE TABLE"),
        ("SERVICE_AGREEMENTS", "CONTRACTS", "BASE TABLE"),
    ]
    conn = RaisingConnection(rows, fail_on={"BACKUP_INVENTORY"})

    result = reset_snowflake.execute_reset(
        conn,
        database="TELECOM_AUDIT_DB_DEV",
        dry_run=False,
        protected_tables=frozenset(),
    )

    assert result.executed == [
        ("SERVICE_AGREEMENTS", "ANOMALIES"),
        ("SERVICE_AGREEMENTS", "CONTRACTS"),
    ]
    assert len(result.failed) == 1
    failed_schema, failed_name, failed_error = result.failed[0]
    assert (failed_schema, failed_name) == ("SERVICE_AGREEMENTS", "BACKUP_INVENTORY")
    assert "insufficient privileges" in failed_error


def test_execute_reset_reports_progress_per_table():
    rows = [("SERVICE_AGREEMENTS", "ANOMALIES", "BASE TABLE")]
    conn = FakeConnection(rows)
    events = []

    reset_snowflake.execute_reset(
        conn,
        database="TELECOM_AUDIT_DB_DEV",
        dry_run=False,
        protected_tables=frozenset(),
        progress=lambda status, index, total, schema, name, exc: events.append(
            (status, index, total, schema, name)
        ),
    )

    assert events == [("ok", 1, 1, "SERVICE_AGREEMENTS", "ANOMALIES")]


def test_parse_args_defaults_to_dry_run():
    args = reset_snowflake._parse_args(["--env", "dev"])
    assert args.execute is False


def test_parse_args_execute_flag_enables_execution():
    args = reset_snowflake._parse_args(["--env", "dev", "--execute"])
    assert args.execute is True
