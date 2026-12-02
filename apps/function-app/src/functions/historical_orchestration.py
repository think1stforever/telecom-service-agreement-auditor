"""Application boundary for the isolated historical comparison surface.

The comparator owns historical rules and ledger semantics.  This module keeps
the function app integration narrow: it gates orchestration through the
feature flag and converts restricted ledger rows into the public contract.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from src.functions.historical_line_items import (
    ComparisonResult,
    HistoricalLedger,
    historical_enabled,
    project_historical_finding_row,
    redact_output,
    run_historical_comparison,
    mask_scope_refs,
    validate_output,
)

HISTORICAL_CONTENT_TYPE = "application/vnd.telecom-audit.sa-historical-finding+json;version=1"
HISTORICAL_FINDINGS_QUERY = """
    SELECT FINDING_ID, NATURAL_KEY, RUN_ID, ACCOUNT_PUBLIC_REF, VENDOR_PUBLIC_REF,
           PRIOR_PERIOD_START, CURRENT_PERIOD_START, PRIOR_PERIOD_END,
           CURRENT_PERIOD_END, IDENTITY_PUBLIC_REF, IDENTITY_METHOD, LINE_PUBLIC_REF,
           FINDING_TYPE, RULE_CODE, PREVIOUS_SPEED_MBPS, CURRENT_SPEED_MBPS,
           SPEED_DELTA_MBPS, SPEED_TOLERANCE_MBPS, PREVIOUS_UNIT_COST,
           CURRENT_UNIT_COST, UNIT_COST_DELTA, UNIT_COST_TOLERANCE,
           PREVIOUS_CURRENCY, CURRENT_CURRENCY, PRIOR_SOURCE_PUBLIC_REF,
           CURRENT_SOURCE_PUBLIC_REF, SOURCE_PUBLIC_FINGERPRINT, MATCH_CONFIDENCE,
           DATA_QUALITY_STATE, SEVERITY, REVIEW_STATUS, REVIEW_OWNER_ROLE,
           SUPERSEDES_FINDING_ID, SUPERSEDED_BY_FINDING_ID, RULE_VERSION,
           NORMALIZER_VERSION, LEDGER_CONTRACT_VERSION, OUTPUT_CONTRACT_VERSION
    FROM SA_HIST_FINDING_PUBLIC
    WHERE ACCOUNT_PUBLIC_REF = %s
      AND VENDOR_PUBLIC_REF = %s
      AND DATA_QUALITY_STATE = 'COMPLETE'
      AND FINDING_TYPE IN ('MISSING', 'NEW_ITEM_ADDED', 'CHANGE_IN_SPEED_OR_COST')
      AND REVIEW_STATUS <> 'SUPERSEDED'
      AND SUPERSEDED_BY_FINDING_ID IS NULL
    ORDER BY CURRENT_PERIOD_START DESC, FINDING_ID
    LIMIT %s
"""

HISTORICAL_LEGACY_FINDINGS_QUERY = """
    SELECT FINDING_ID, NATURAL_KEY, RUN_ID, ACCOUNT_SCOPE_KEY, VENDOR_SCOPE_KEY,
           PRIOR_PERIOD_START, CURRENT_PERIOD_START, PRIOR_PERIOD_END,
           CURRENT_PERIOD_END, IDENTITY_KEY, IDENTITY_METHOD, LINE_REF,
           FINDING_TYPE, RULE_CODE, PREVIOUS_SPEED_MBPS, CURRENT_SPEED_MBPS,
           SPEED_DELTA_MBPS, SPEED_TOLERANCE_MBPS, PREVIOUS_UNIT_COST,
           CURRENT_UNIT_COST, UNIT_COST_DELTA, UNIT_COST_TOLERANCE,
           PREVIOUS_CURRENCY, CURRENT_CURRENCY, PRIOR_SOURCE_REF,
           CURRENT_SOURCE_REF, SOURCE_FINGERPRINT, MATCH_CONFIDENCE,
           DATA_QUALITY_STATE, SEVERITY, REVIEW_STATUS, REVIEW_OWNER_ROLE,
           SUPERSEDES_FINDING_ID, SUPERSEDED_BY_FINDING_ID, RULE_VERSION,
           NORMALIZER_VERSION, LEDGER_CONTRACT_VERSION, OUTPUT_CONTRACT_VERSION
    FROM SA_HIST_FINDING
    WHERE ACCOUNT_SCOPE_KEY = %s
      AND VENDOR_SCOPE_KEY = %s
      AND (ACCOUNT_PUBLIC_REF IS NULL OR VENDOR_PUBLIC_REF IS NULL)
      AND DATA_QUALITY_STATE = 'COMPLETE'
      AND AFFECTS_PAYMENT = FALSE
      AND FINDING_TYPE IN ('MISSING', 'NEW_ITEM_ADDED', 'CHANGE_IN_SPEED_OR_COST')
      AND REVIEW_STATUS <> 'SUPERSEDED'
      AND SUPERSEDED_BY_FINDING_ID IS NULL
    ORDER BY CURRENT_PERIOD_START DESC, FINDING_ID
    LIMIT %s
"""


def run_historical_orchestration(
    prior: Any,
    current: Any,
    *,
    enabled: bool | None = None,
    ledger: HistoricalLedger | None = None,
    **kwargs: Any,
) -> ComparisonResult:
    """Run only the isolated historical comparator when the flag is enabled."""

    return run_historical_comparison(
        prior,
        current,
        enabled=enabled,
        ledger=ledger,
        **kwargs,
    )


def map_historical_finding_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    account_scope_key: str,
    vendor_scope_key: str,
    source_refs_are_masked: bool = False,
) -> list[dict[str, Any]]:
    """Map restricted ledger rows to validated, redacted public DTOs."""

    output: list[dict[str, Any]] = []
    for row in rows:
        projected = project_historical_finding_row(
            row,
            account_scope_key=account_scope_key,
            vendor_scope_key=vendor_scope_key,
            source_refs_are_masked=source_refs_are_masked,
        )
        public_dto = redact_output(projected)
        validate_output(public_dto)
        output.append(public_dto)
    return output


def query_historical_findings(
    connection: Any,
    *,
    account_scope_key: str,
    vendor_scope_key: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Read current and pre-scope-ref findings and return only public DTOs."""

    effective_limit = int(limit)
    account_public_refs = mask_scope_refs(account_scope_key)
    vendor_public_refs = mask_scope_refs(vendor_scope_key)
    if len(account_public_refs) == 1:
        public_query = HISTORICAL_FINDINGS_QUERY
    else:
        placeholders = ", ".join("%s" for _ in account_public_refs)
        public_query = HISTORICAL_FINDINGS_QUERY.replace(
            "WHERE ACCOUNT_PUBLIC_REF = %s\n      AND VENDOR_PUBLIC_REF = %s",
            f"WHERE ACCOUNT_PUBLIC_REF IN ({placeholders})\n"
            f"      AND VENDOR_PUBLIC_REF IN ({placeholders})",
        )
    cursor = connection.cursor()
    try:
        cursor.execute(
            public_query,
            (*account_public_refs, *vendor_public_refs, effective_limit),
        )
        columns = [str(description[0]) for description in (cursor.description or ())]
        public_rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

        cursor.execute(
            HISTORICAL_LEGACY_FINDINGS_QUERY,
            (account_scope_key, vendor_scope_key, effective_limit),
        )
        columns = [str(description[0]) for description in (cursor.description or ())]
        legacy_rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

        projected = map_historical_finding_rows(
            public_rows,
            account_scope_key=account_scope_key,
            vendor_scope_key=vendor_scope_key,
            source_refs_are_masked=True,
        ) + map_historical_finding_rows(
            legacy_rows,
            account_scope_key=account_scope_key,
            vendor_scope_key=vendor_scope_key,
            source_refs_are_masked=True,
        )
        deduplicated = {row["finding_id"]: row for row in projected}
        ordered = sorted(deduplicated.values(), key=lambda row: str(row.get("finding_id", "")))
        ordered.sort(
            key=lambda row: str((row.get("invoice_period") or {}).get("current_start", "")),
            reverse=True,
        )
        return ordered[:effective_limit]
    finally:
        cursor.close()


__all__ = [
    "HISTORICAL_CONTENT_TYPE",
    "HISTORICAL_LEGACY_FINDINGS_QUERY",
    "HISTORICAL_FINDINGS_QUERY",
    "historical_enabled",
    "mask_scope_refs",
    "map_historical_finding_rows",
    "query_historical_findings",
    "run_historical_orchestration",
]
