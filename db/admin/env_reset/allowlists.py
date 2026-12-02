"""Guardrail allowlists for the environment reset/restore tooling.

Central source of truth for which Snowflake databases and Cosmos accounts the
reset/restore commands are permitted to touch, plus the protected objects that
must never be truncated or deleted. Every destructive command resolves its
target through this module and fails closed on anything that is not explicitly
allowlisted.
"""

from dataclasses import dataclass


class GuardrailError(Exception):
    pass


@dataclass(frozen=True)
class EnvironmentTarget:
    name: str
    snowflake_database: str
    cosmos_account: str
    golden_account: str
    ingest_account: str


ENVIRONMENTS = {
    "dev": EnvironmentTarget(
        name="dev",
        snowflake_database="TELECOM_AUDIT_DB_DEV",
        cosmos_account="cosmos-telecom-audit-dev",
        golden_account="sttelecomauditdev01",
        ingest_account="sttelecomauditdev01",
    ),
    "stage": EnvironmentTarget(
        name="stage",
        snowflake_database="TELECOM_AUDIT_DB_STAGE",
        cosmos_account="cosmos-telecom-audit-stage",
        golden_account="sttelecomauditdev01",
        ingest_account="sttelecomauditstage01",
    ),
}

COSMOS_DATABASE = "telecom_audit"

TARGET_SNOWFLAKE_SCHEMAS = frozenset(
    {"SERVICE_AGREEMENTS", "INVOICE_EXTRACT_SCHEMA", "USAC_RHC_SCHEMA"}
)

PROTECTED_SNOWFLAKE_TABLES = frozenset(
    {
        "SCHEMACHANGE_HISTORY",
        "TRUNCATION_AUDIT_LOG",
        "BACKUP_INVENTORY",
        "SA_DEMO_RULE1_BACKUP_INVENTORY",
    }
)

PROTECTED_COSMOS_CONTAINERS = frozenset({"change_records"})

EXCLUDED_SNOWFLAKE_TABLES = frozenset(
    {
        ("SERVICE_AGREEMENTS", "LLM_INVOICE_EXTRACT"),
        ("SERVICE_AGREEMENTS", "LLM_INVOICE_LINE"),
        ("SERVICE_AGREEMENTS", "SERVICE_INVENTORY"),
    }
)


def resolve_env(env: str) -> EnvironmentTarget:
    key = (env or "").strip().casefold()
    target = ENVIRONMENTS.get(key)
    if target is None:
        allowed = ", ".join(sorted(ENVIRONMENTS))
        raise GuardrailError(
            f"Unknown environment '{env}'. Allowed environments: {allowed}"
        )
    return target


def assert_allowed_snowflake_database(env: str, database: str) -> EnvironmentTarget:
    target = resolve_env(env)
    if (database or "").strip().casefold() != target.snowflake_database.casefold():
        raise GuardrailError(
            f"Snowflake database '{database}' is not the allowlisted target for "
            f"environment '{target.name}' (expected '{target.snowflake_database}')"
        )
    return target


def assert_allowed_cosmos_account(env: str, account: str) -> EnvironmentTarget:
    target = resolve_env(env)
    if (account or "").strip().casefold() != target.cosmos_account.casefold():
        raise GuardrailError(
            f"Cosmos account '{account}' is not the allowlisted target for "
            f"environment '{target.name}' (expected '{target.cosmos_account}')"
        )
    return target


def assert_allowed_ingest_account(env: str, account: str) -> EnvironmentTarget:
    target = resolve_env(env)
    if (account or "").strip().casefold() != target.ingest_account.casefold():
        raise GuardrailError(
            f"Ingestion storage account '{account}' is not the allowlisted target "
            f"for environment '{target.name}' (expected '{target.ingest_account}')"
        )
    return target


def is_protected_snowflake_table(name: str) -> bool:
    normalized = (name or "").strip().casefold()
    return normalized in {t.casefold() for t in PROTECTED_SNOWFLAKE_TABLES}


def is_excluded_snowflake_table(schema: str, name: str) -> bool:
    schema_key = (schema or "").strip().casefold()
    name_key = (name or "").strip().casefold()
    return (schema_key, name_key) in {
        (s.casefold(), t.casefold()) for s, t in EXCLUDED_SNOWFLAKE_TABLES
    }


def is_protected_cosmos_container(name: str) -> bool:
    normalized = (name or "").strip().casefold()
    return normalized in {c.casefold() for c in PROTECTED_COSMOS_CONTAINERS}
