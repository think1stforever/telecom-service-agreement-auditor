import re
from pathlib import Path


SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schema"
MIGRATION_DIR = Path(__file__).resolve().parent.parent / "migrations"
HISTORICAL_SCHEMA = SCHEMA_DIR / "041_historical_line_items.sql"
HISTORICAL_MIGRATION = MIGRATION_DIR / "V1.0.23__historical_line_items.sql"
CORRECTION_MIGRATION = MIGRATION_DIR / "V1.0.24__historical_line_item_constraints_and_grants.sql"
RUNTIME_GRANTS_MIGRATION = MIGRATION_DIR / "V1.0.25__historical_runtime_etl_grants.sql"
STAGING_MIGRATION = MIGRATION_DIR / "V1.0.26__historical_invoice_staging.sql"
PUBLIC_PROJECTION_MIGRATION = MIGRATION_DIR / "V1.0.27__historical_public_projection.sql"
LEASE_MIGRATION = MIGRATION_DIR / "V1.0.28__historical_period_pair_claim_lease.sql"
QUARANTINE_KEY_MIGRATION = MIGRATION_DIR / "V1.0.34__historical_quarantine_key_alignment.sql"
INVENTORY_SCOPE_SCHEMA = SCHEMA_DIR / "040_service_inventory.sql"
INVENTORY_SCOPE_MIGRATION = MIGRATION_DIR / "V1.0.36__inventory_account_scope.sql"
INVENTORY_EVIDENCE_SCHEMA = SCHEMA_DIR / "041_historical_line_items.sql"
INVENTORY_EVIDENCE_MIGRATION = MIGRATION_DIR / "V1.0.37__historical_inventory_evidence.sql"
STAGE_REQUEST_MIGRATION = MIGRATION_DIR / "V1.0.38__historical_stage_requests.sql"
STAGE_CURSOR_MIGRATION = MIGRATION_DIR / "V1.0.39__historical_stage_request_cursor.sql"
IDENTITY_METHOD_MIGRATION = MIGRATION_DIR / "V1.0.45__historical_identity_method_width.sql"
STAGES_SCHEMA = SCHEMA_DIR / "002_stages.sql"
GRANTS = SCHEMA_DIR / "005_roles_and_grants.sql"

TABLES = (
    "SA_HIST_RUN",
    "SA_HIST_PERIOD_PAIR",
    "SA_HIST_SOURCE_HEADER",
    "SA_HIST_SOURCE_LINE",
    "SA_HIST_FINDING",
    "SA_HIST_QUARANTINE",
    "SA_HIST_OUTBOX",
)


def _table_block(sql: str, table_name: str) -> str:
    match = re.search(
        rf"CREATE TABLE IF NOT EXISTS\s+{table_name}\s*\((.*?)\);",
        sql,
        re.IGNORECASE | re.DOTALL,
    )
    assert match is not None, f"{table_name} is missing"
    return match.group(1).upper()


def test_historical_schema_is_ordered_and_contains_all_contract_tables():
    assert HISTORICAL_SCHEMA.exists()
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8")
    assert "USE DATABASE TELECOM_AUDIT_DB_DEV;" in sql
    assert "USE SCHEMA SERVICE_AGREEMENTS;" in sql
    for table in TABLES:
        _table_block(sql, table)


def test_finding_and_outbox_tables_have_contract_and_idempotency_columns():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8")
    run = _table_block(sql, "SA_HIST_RUN")
    finding = _table_block(sql, "SA_HIST_FINDING")
    outbox = _table_block(sql, "SA_HIST_OUTBOX")
    for column in (
        "RULE_VERSION",
        "NORMALIZER_VERSION",
        "LEDGER_CONTRACT_VERSION",
        "OUTPUT_CONTRACT_VERSION",
        "SCHEMA_VERSION",
        "INPUT_FINGERPRINT",
        "SOURCE_MANIFEST_HASH",
    ):
        assert re.search(rf"\b{column}\b", run)
    for column in (
        "FINDING_ID",
        "NATURAL_KEY",
        "RULE_VERSION",
        "NORMALIZER_VERSION",
        "LEDGER_CONTRACT_VERSION",
        "OUTPUT_CONTRACT_VERSION",
        "SOURCE_FINGERPRINT",
        "REVIEW_STATUS",
        "SUPERSEDES_FINDING_ID",
        "AFFECTS_PAYMENT",
    ):
        assert re.search(rf"\b{column}\b", finding)
    for column in ("SUPERSEDES_FINDING_ID", "SUPERSEDED_BY_FINDING_ID"):
        assert re.search(
            rf"{column}\s+VARCHAR\(128\)\s+REFERENCES\s+SA_HIST_FINDING\(FINDING_ID\)",
            finding,
        )
    for column in ("EVENT_ID", "IDEMPOTENCY_KEY", "PAYLOAD", "ATTEMPT_COUNT", "STATE"):
        assert re.search(rf"\b{column}\b", outbox)
    assert re.search(r"AFFECTS_PAYMENT\s+BOOLEAN\s+NOT\s+NULL\s+DEFAULT\s+FALSE", finding)


def test_run_table_does_not_claim_redundant_period_pair_uniqueness():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    run = _table_block(sql, "SA_HIST_RUN")

    assert "UQ_SA_HIST_RUN_SCOPE" not in run


def test_period_pair_preserves_header_total_evidence():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8")
    pair = _table_block(sql, "SA_HIST_PERIOD_PAIR")
    for column in ("PRIOR_TOTAL_AMOUNT", "CURRENT_TOTAL_AMOUNT", "TOTAL_DELTA", "PRIOR_CURRENCY", "CURRENT_CURRENCY"):
        assert re.search(rf"\b{column}\b", pair)


def test_invoice_staging_persists_account_scope_and_allows_shared_period_sources():
    tables_sql = (SCHEMA_DIR / "003_tables.sql").read_text(encoding="utf-8").upper()
    assert re.search(r"ACCOUNT_SCOPE_KEY\s+VARCHAR", _table_block(tables_sql, "INVOICES_REF"))
    assert re.search(r"SOURCE_WATERMARK_AT\s+TIMESTAMP_TZ", _table_block(tables_sql, "INVOICES_REF"))

    assert STAGING_MIGRATION.exists()
    migration_sql = STAGING_MIGRATION.read_text(encoding="utf-8").upper()
    assert "ADD COLUMN IF NOT EXISTS ACCOUNT_SCOPE_KEY VARCHAR" in migration_sql
    assert "ADD COLUMN IF NOT EXISTS SOURCE_WATERMARK_AT TIMESTAMP_TZ" in (
        MIGRATION_DIR / "V1.0.29__historical_source_manifest_metadata.sql"
    ).read_text(encoding="utf-8").upper()
    assert "DROP CONSTRAINT UQ_SA_HIST_SOURCE_HEADER" in migration_sql
    assert "ADD CONSTRAINT UQ_SA_HIST_SOURCE_HEADER UNIQUE" in migration_sql
    assert "PERIOD_PAIR_ID, PERIOD_START, SOURCE_REF, SOURCE_FINGERPRINT" in migration_sql


def test_inventory_persists_normalized_account_scope_for_historical_matching():
    schema_sql = INVENTORY_SCOPE_SCHEMA.read_text(encoding="utf-8").upper()
    assert re.search(r"ACCOUNT_SCOPE_KEY\s+VARCHAR\(256\)", schema_sql)

    assert INVENTORY_SCOPE_MIGRATION.exists()
    migration_sql = INVENTORY_SCOPE_MIGRATION.read_text(encoding="utf-8").upper()
    assert "ALTER TABLE VENDOR_INVENTORY.SERVICE_INVENTORY" in migration_sql
    assert "ADD COLUMN IF NOT EXISTS ACCOUNT_SCOPE_KEY VARCHAR(256)" in migration_sql


def test_historical_pairs_persist_whether_inventory_evidence_is_required():
    pair_sql = _table_block(
        INVENTORY_EVIDENCE_SCHEMA.read_text(encoding="utf-8"),
        "SA_HIST_PERIOD_PAIR",
    )
    assert re.search(r"INVENTORY_REQUIRED\s+BOOLEAN\s+NOT\s+NULL\s+DEFAULT\s+FALSE", pair_sql)

    assert INVENTORY_EVIDENCE_MIGRATION.exists()
    migration_sql = INVENTORY_EVIDENCE_MIGRATION.read_text(encoding="utf-8").upper()
    assert "ALTER TABLE SA_HIST_PERIOD_PAIR" in migration_sql
    assert "ADD COLUMN IF NOT EXISTS INVENTORY_REQUIRED BOOLEAN NOT NULL DEFAULT FALSE" in migration_sql


def test_historical_stage_requests_are_versioned_and_runtime_writable():
    schema_sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8")
    request = _table_block(schema_sql, "SA_HIST_STAGE_REQUEST")
    for column in (
        "ACCOUNT_SCOPE_KEY",
        "VENDOR_SCOPE_KEY",
        "STATE",
        "REQUEST_VERSION",
        "ATTEMPT_COUNT",
        "NEXT_ATTEMPT_AT",
        "LEASE_OWNER",
        "LEASE_EXPIRES_AT",
        "LAST_COMPLETED_VERSION",
        "NEXT_PERIOD_PAIR_ID",
        "LAST_ERROR_CODE",
        "LAST_ERROR_MESSAGE",
    ):
        assert re.search(rf"\b{column}\b", request)
    assert "UNIQUE (ACCOUNT_SCOPE_KEY, VENDOR_SCOPE_KEY)" in request

    assert STAGE_REQUEST_MIGRATION.exists()
    migration_sql = STAGE_REQUEST_MIGRATION.read_text(encoding="utf-8").upper()
    assert "CREATE TABLE IF NOT EXISTS SA_HIST_STAGE_REQUEST" in migration_sql
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE SA_HIST_STAGE_REQUEST TO ROLE {{ ETL_ROLE }}" in migration_sql
    assert STAGE_CURSOR_MIGRATION.exists()
    cursor_migration_sql = STAGE_CURSOR_MIGRATION.read_text(encoding="utf-8").upper()
    assert "ALTER TABLE SA_HIST_STAGE_REQUEST" in cursor_migration_sql
    assert "ADD COLUMN IF NOT EXISTS NEXT_PERIOD_PAIR_ID VARCHAR(128)" in cursor_migration_sql


def test_internal_stages_use_snowflake_server_side_encryption():
    stages_sql = STAGES_SCHEMA.read_text(encoding="utf-8").upper()
    stage_statements = re.findall(r"CREATE STAGE.*?;", stages_sql, re.DOTALL)

    assert len(stage_statements) == 3
    for statement in stage_statements:
        assert "ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')" in statement
    for stage_name in ("SA_CONTRACT_STAGE", "SA_SERVICE_ORDER_STAGE", "SA_DOCUMENT_STAGE"):
        assert re.search(
            rf"ALTER\s+STAGE\s+IF\s+EXISTS\s+TELECOM_AUDIT_DB_DEV\.SERVICE_AGREEMENTS\.{stage_name}"
            r"\s+SET\s+ENCRYPTION\s*=\s*\(TYPE\s*=\s*'SNOWFLAKE_SSE'\)",
            stages_sql,
        )


def test_historical_lineage_tables_reference_their_run_and_period_pair():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8")
    period_pair = _table_block(sql, "SA_HIST_PERIOD_PAIR")
    source_header = _table_block(sql, "SA_HIST_SOURCE_HEADER")
    source_line = _table_block(sql, "SA_HIST_SOURCE_LINE")
    finding = _table_block(sql, "SA_HIST_FINDING")
    quarantine = _table_block(sql, "SA_HIST_QUARANTINE")
    outbox = _table_block(sql, "SA_HIST_OUTBOX")

    assert re.search(
        r"RUN_ID\s+VARCHAR\(128\)\s+NOT NULL\s+REFERENCES\s+SA_HIST_RUN\(RUN_ID\)",
        period_pair,
    )
    for block in (source_header, source_line, finding, outbox):
        assert re.search(
            r"PERIOD_PAIR_ID\s+VARCHAR\(128\)\s+NOT NULL\s+REFERENCES\s+SA_HIST_PERIOD_PAIR\(PERIOD_PAIR_ID\)",
            block,
        )
        assert re.search(
            r"RUN_ID\s+VARCHAR\(128\)\s+NOT NULL\s+REFERENCES\s+SA_HIST_RUN\(RUN_ID\)",
            block,
        )
    assert re.search(
        r"RUN_ID\s+VARCHAR\(128\)\s+NOT NULL\s+REFERENCES\s+SA_HIST_RUN\(RUN_ID\)",
        quarantine,
    )
    assert re.search(
        r"PERIOD_PAIR_ID\s+VARCHAR\(128\)\s+REFERENCES\s+SA_HIST_PERIOD_PAIR\(PERIOD_PAIR_ID\)",
        quarantine,
    )


def test_source_precedence_uses_approved_rank_default():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    for table in ("SA_HIST_SOURCE_HEADER", "SA_HIST_SOURCE_LINE"):
        block = _table_block(sql, table)
        assert re.search(r"SOURCE_RANK\s+NUMBER\(18,0\)\s+NOT NULL\s+DEFAULT\s+3", block)


def test_source_line_retains_lineage_and_identity_candidate_evidence():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    header = _table_block(sql, "SA_HIST_SOURCE_HEADER")
    line = _table_block(sql, "SA_HIST_SOURCE_LINE")
    for column in (
        "SOURCE_SYSTEM",
        "SOURCE_REF",
        "SOURCE_FINGERPRINT",
        "SOURCE_MANIFEST_ID",
        "SOURCE_RANK",
        "EFFECTIVE_AT",
        "WATERMARK_AT",
    ):
        assert re.search(rf"\b{column}\b", header)
    for column in (
        "LINE_REF",
        "LINE_FINGERPRINT",
        "CHARGE_TYPE",
        "NORMALIZED_IDENTITY_KEY",
        "NORMALIZED_IDENTITY_METHOD",
        "SOURCE_SYSTEM",
        "SOURCE_REF",
        "SOURCE_FINGERPRINT",
        "ARRIVED_AT",
        "ACTIVE",
        "OCCURRENCE_NO",
    ):
        assert re.search(rf"\b{column}\b", line)


def test_source_line_identity_method_column_accepts_candidate_method_lists():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    line = _table_block(sql, "SA_HIST_SOURCE_LINE")
    assert re.search(r"NORMALIZED_IDENTITY_METHOD\s+VARCHAR\(512\)", line)

    assert IDENTITY_METHOD_MIGRATION.exists()
    migration_sql = IDENTITY_METHOD_MIGRATION.read_text(encoding="utf-8").upper()
    assert "ALTER TABLE SA_HIST_SOURCE_LINE" in migration_sql
    assert "ALTER COLUMN NORMALIZED_IDENTITY_METHOD SET DATA TYPE VARCHAR(512)" in migration_sql
    assert "DROP TABLE" not in migration_sql
    assert "DROP COLUMN" not in migration_sql


def test_migration_is_additive_repeatable_and_has_no_model_or_destructive_calls():
    assert HISTORICAL_MIGRATION.exists()
    sql = HISTORICAL_MIGRATION.read_text(encoding="utf-8").upper()
    for table in TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "DROP TABLE" not in sql
    assert "CREATE OR REPLACE" not in sql
    assert "CORTEX" not in sql
    assert "CALL SP_DETECT_ANOMALIES" not in sql


def test_historical_roles_are_least_privilege_and_do_not_grant_payment_access():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    grant_statements = "\n".join(line for line in sql.splitlines() if line.startswith("GRANT "))
    assert "CREATE ROLE IF NOT EXISTS SA_HIST_PROC_ROLE" in sql
    assert "CREATE ROLE IF NOT EXISTS SA_HIST_READ_ROLE" in sql
    assert "GRANT INSERT, UPDATE ON TABLE TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_HIST_FINDING" in sql
    assert "GRANT INSERT, UPDATE ON TABLE TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_HIST_OUTBOX" in sql
    assert "SA_HIST_PROC_ROLE" in sql
    assert "AFFECTS_PAYMENT" not in grant_statements


def test_review_read_role_uses_a_secure_allowlisted_finding_view():
    schema_sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    grants_sql = GRANTS.read_text(encoding="utf-8").upper()
    assert "CREATE SECURE VIEW IF NOT EXISTS SA_HIST_FINDING_PUBLIC" in schema_sql
    view_sql = schema_sql.split("CREATE SECURE VIEW IF NOT EXISTS SA_HIST_FINDING_PUBLIC", 1)[1].split(
        ";", 1
    )[0]
    assert "ACCOUNT_SCOPE_KEY" not in view_sql
    assert "VENDOR_SCOPE_KEY" not in view_sql
    assert "PRIOR_SOURCE_REF" not in view_sql
    assert "CURRENT_SOURCE_REF" not in view_sql
    assert "LINE_REF" not in view_sql
    assert re.search(r"AFFECTS_PAYMENT\s*,\s*RULE_VERSION", view_sql)
    schema_prefix = "TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS"
    view_grant = f"GRANT SELECT ON VIEW {schema_prefix}.SA_HIST_FINDING_PUBLIC TO ROLE SA_HIST_READ_ROLE"
    assert view_grant in schema_sql
    assert schema_sql.index(view_grant) > schema_sql.index("CREATE SECURE VIEW IF NOT EXISTS SA_HIST_FINDING_PUBLIC")
    assert "SA_HIST_" not in grants_sql
    for restricted_table in ("SA_HIST_SOURCE_HEADER", "SA_HIST_SOURCE_LINE", "SA_HIST_OUTBOX"):
        assert f"GRANT SELECT ON TABLE {schema_prefix}.{restricted_table} TO ROLE SA_HIST_READ_ROLE" not in schema_sql
    assert re.search(r"LEDGER_CONTRACT_VERSION\s*,\s*OUTPUT_CONTRACT_VERSION", schema_sql)


def test_follow_up_migration_corrects_deployed_constraint_and_runtime_grant():
    assert CORRECTION_MIGRATION.exists()
    sql = CORRECTION_MIGRATION.read_text(encoding="utf-8").upper()
    assert "ALTER TABLE SA_HIST_RUN DROP CONSTRAINT UQ_SA_HIST_RUN_SCOPE" in sql
    assert "GRANT SELECT ON VIEW SA_HIST_FINDING_PUBLIC TO ROLE {{ ETL_ROLE }}" in sql


def test_runtime_grants_migration_covers_processor_tables_and_preserves_secure_view_grant():
    assert RUNTIME_GRANTS_MIGRATION.exists()
    sql = RUNTIME_GRANTS_MIGRATION.read_text(encoding="utf-8").upper()

    assert "DROP TABLE" not in sql
    assert "DROP VIEW" not in sql
    assert "GRANT USAGE ON DATABASE {{ DATABASE }} TO ROLE {{ ETL_ROLE }}" in sql
    assert "GRANT USAGE ON SCHEMA {{ SCHEMA }} TO ROLE {{ ETL_ROLE }}" in sql
    role_placeholder = "TO ROLE {{ ETL_ROLE }}"
    for table in TABLES:
        assert f"GRANT SELECT, INSERT, UPDATE ON TABLE {table} {role_placeholder}" in sql
    assert "GRANT SELECT ON VIEW SA_HIST_FINDING_PUBLIC TO ROLE {{ ETL_ROLE }}" in sql
    assert "GRANT DELETE ON TABLE SA_HIST_FINDING" not in sql


def test_schema_has_compile_readback_and_grant_canaries():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    assert "SHOW TABLES IN SCHEMA TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS" in sql
    assert "DESC TABLE TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_HIST_RUN" in sql
    assert "SELECT * FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_HIST_FINDING_PUBLIC LIMIT 0" in sql
    assert "SHOW GRANTS ON TABLE TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_HIST_FINDING" in sql
    assert "SHOW GRANTS ON VIEW TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_HIST_FINDING_PUBLIC" in sql


def test_public_projection_migration_replaces_raw_reference_view_without_dropping_grants():
    assert PUBLIC_PROJECTION_MIGRATION.exists()
    sql = PUBLIC_PROJECTION_MIGRATION.read_text(encoding="utf-8").upper()
    assert "CREATE OR REPLACE SECURE VIEW SA_HIST_FINDING_PUBLIC COPY GRANTS AS" in sql
    view_sql = sql.split("CREATE OR REPLACE SECURE VIEW SA_HIST_FINDING_PUBLIC COPY GRANTS AS", 1)[1].split(
        ";", 1
    )[0]
    for restricted_column in (
        "ACCOUNT_SCOPE_KEY",
        "VENDOR_SCOPE_KEY",
        "PRIOR_SOURCE_REF",
        "CURRENT_SOURCE_REF",
        "LINE_REF",
        "IDENTITY_KEY",
    ):
        assert restricted_column not in view_sql
    assert "FROM SA_HIST_FINDING" in view_sql
    assert "AFFECTS_PAYMENT = FALSE" in view_sql
    assert "GRANT SELECT ON VIEW SA_HIST_FINDING_PUBLIC TO ROLE {{ ETL_ROLE }}" in sql


def test_review_outbox_and_quarantine_states_are_constrained():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    finding = _table_block(sql, "SA_HIST_FINDING")
    quarantine = _table_block(sql, "SA_HIST_QUARANTINE")
    outbox = _table_block(sql, "SA_HIST_OUTBOX")
    assert re.search(
        r"CHECK\s*\(\s*REVIEW_STATUS\s+IN\s*\('OPEN',\s*'ACKNOWLEDGED',\s*'IN_REVIEW',\s*"
        r"'RESOLVED',\s*'SUPERSEDED',\s*'QUARANTINED'\)\s*\)",
        finding,
    )
    assert re.search(
        r"CHECK\s*\(\s*RESOLUTION_STATE\s+IN\s*\('OPEN',\s*'RESOLVED'\)\s*\)",
        quarantine,
    )
    assert re.search(
        r"CHECK\s*\(\s*STATE\s+IN\s*\('PENDING',\s*'RETRY',\s*'SENDING',\s*"
        r"'PUBLISHED',\s*'DLQ',\s*'SUPERSEDED',\s*'ROLLED_BACK'\)\s*\)",
        outbox,
    )


def test_period_pair_claim_lease_is_additive_and_supports_processing_recovery():
    sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    pair = _table_block(sql, "SA_HIST_PERIOD_PAIR")
    for column in ("CLAIM_TOKEN", "CLAIMED_AT", "CLAIM_LEASE_UNTIL"):
        assert re.search(rf"\b{column}\b", pair)

    assert LEASE_MIGRATION.exists()
    migration_sql = LEASE_MIGRATION.read_text(encoding="utf-8").upper()
    assert "ADD COLUMN IF NOT EXISTS CLAIM_TOKEN VARCHAR(128)" in migration_sql
    assert "ADD COLUMN IF NOT EXISTS CLAIMED_AT TIMESTAMP_TZ" in migration_sql
    assert "ADD COLUMN IF NOT EXISTS CLAIM_LEASE_UNTIL TIMESTAMP_TZ" in migration_sql
    assert "DROP TABLE" not in migration_sql


def test_quarantine_key_alignment_includes_period_identity():
    assert QUARANTINE_KEY_MIGRATION.exists()
    migration_sql = QUARANTINE_KEY_MIGRATION.read_text(encoding="utf-8").upper()
    assert "DROP CONSTRAINT IF EXISTS" not in migration_sql
    assert migration_sql.count("DROP CONSTRAINT UQ_SA_HIST_") == 3
    assert "ADD CONSTRAINT IF NOT EXISTS" not in migration_sql
    assert migration_sql.count("ADD CONSTRAINT UQ_SA_HIST_") == 3
    assert "PERIOD_PAIR_ID, CODE, IDENTITY_KEY, PERIOD_START, PERIOD_END" in migration_sql
    assert "DROP TABLE" not in migration_sql

    schema_sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    quarantine = _table_block(schema_sql, "SA_HIST_QUARANTINE")
    assert "RUN_ID, PERIOD_PAIR_ID, CODE, IDENTITY_KEY, PERIOD_START, PERIOD_END" in quarantine


def test_source_reconciliation_columns_and_constraints_are_forward_compatible():
    schema_sql = HISTORICAL_SCHEMA.read_text(encoding="utf-8").upper()
    header = _table_block(schema_sql, "SA_HIST_SOURCE_HEADER")
    line = _table_block(schema_sql, "SA_HIST_SOURCE_LINE")
    assert re.search(r"ACTIVE\s+BOOLEAN\s+NOT NULL\s+DEFAULT TRUE", header)
    assert re.search(r"ACTIVE\s+BOOLEAN\s+NOT NULL\s+DEFAULT TRUE", line)
    assert re.search(r"OCCURRENCE_NO\s+NUMBER\(18,0\)\s+NOT NULL\s+DEFAULT 0", line)
    assert re.search(
        r"PERIOD_PAIR_ID,\s*PERIOD_START,\s*SOURCE_REF,\s*SOURCE_FINGERPRINT,\s*SOURCE_MANIFEST_ID",
        header,
    )
    assert "SOURCE_HEADER_ID, LINE_REF, LINE_FINGERPRINT, OCCURRENCE_NO" in line

    migration_sql = QUARANTINE_KEY_MIGRATION.read_text(encoding="utf-8").upper()
    assert migration_sql.count("ADD COLUMN ACTIVE BOOLEAN NOT NULL DEFAULT TRUE") == 2
    assert "ADD COLUMN OCCURRENCE_NO NUMBER(18,0) NOT NULL DEFAULT 0" in migration_sql
    assert "DROP CONSTRAINT UQ_SA_HIST_QUARANTINE" in migration_sql
    assert "DROP CONSTRAINT UQ_SA_HIST_SOURCE_LINE" in migration_sql
    assert "DROP CONSTRAINT UQ_SA_HIST_SOURCE_HEADER" in migration_sql


def test_quarantine_key_migration_guards_all_replayed_column_additions():
    migration_sql = QUARANTINE_KEY_MIGRATION.read_text(encoding="utf-8").upper()

    for column_name in ("ARRIVED_AT", "OCCURRENCE_NO", "ACTIVE"):
        assert f"ADD COLUMN IF NOT EXISTS {column_name}" not in migration_sql
        assert f"COLUMN_NAME = '{column_name}'" in migration_sql

    assert "TABLE_NAME = 'SA_HIST_SOURCE_HEADER'" in migration_sql
    assert migration_sql.count("TABLE_NAME = 'SA_HIST_SOURCE_LINE'") == 3
    assert migration_sql.count("INFORMATION_SCHEMA.COLUMNS") == 4
