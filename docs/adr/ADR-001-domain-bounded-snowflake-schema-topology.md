# ADR-001: Domain-Bounded Snowflake Schema Topology & Governance Controls

- **Status:** Accepted
- **Date:** 2026-07-15
- **Supersedes:** Open architecture questions regarding horizontal 5-schema medallion partitioning vs. domain-bounded schemas in [SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md](../architecture/SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md)

---

## Context

The initial [Snowflake-Native Architecture Specification](../architecture/SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md) proposed a five-schema horizontal split (`RAW`, `CORE`, `MART`, `AI`, `GOV`) inside a standalone database. Meanwhile, the operational platform evolved inside `TELECOM_AUDIT_DB_{DEV,STAGE,PROD}` around domain-aligned schemas (`SERVICE_AGREEMENTS`, `VENDOR_INVENTORY`, `USAC_RHC_SCHEMA`, `INVOICE_EXTRACT_SCHEMA`) with direct Azure Function App ingestion, Snowpark procedures, and a Cortex Analyst semantic model.

Additionally, production governance audits identified missing additive schema controls:
- No persistent data-quality exception ledger beyond a single boolean `validation_passed` flag on `SA_SERVICE_ORDER`.
- No PDF deduplication hash (`document_hash`) or `extraction_confidence` score on `SA_DOCUMENT` and `SA_ORDER_SERVICE`.
- No normalized address key or geocoding coordinates (`normalized_address_key`, `latitude`, `longitude`) on `SA_LOCATION`.
- No persisted `match_confidence` or per-line `raw_record` lineage on `SA_INVOICE_CHARGE` and `SA_SERVICE_INSTANCE`.
- No LLM provenance columns (`prompt_version`, `prompt_hash`, `model_id`) or variance direction (`billing_direction`) on `ANOMALIES`.

---

## Decision

We standardize on **four domain-bounded schemas within a single database (`TELECOM_AUDIT_DB_{ENV}`)**, reinforced with a centralized governance exception log and additive lineage/confidence columns in `V1.0.61__adr_governance_confidence_and_four_way_rules.sql`:

1. **Four Domain-Bounded Schemas (Single Database):**
   - **`SERVICE_AGREEMENTS`** — Core commercial and reconciliation plane (`CONTRACTS`, `SA_DOCUMENT`, `SA_SERVICE_ORDER`, `SA_ORDER_SERVICE`, `SA_LOCATION`, `SA_SERVICE_INSTANCE`, `INVOICES_REF`, `SA_INVOICE_CHARGE`, `ANOMALIES`, `SA_RULE_CONFIG`, `DATA_QUALITY_EXCEPTION`, `SA_TELEMETRY_OBSERVATION`, `*_HISTORY`, `SA_HIST_*`, and canonical views `V_CIRCUIT_*` / `V_INVOICE_LINE`).
   - **`VENDOR_INVENTORY`** — Carrier-supplied circuit inventory snapshots and cross-references (`SERVICE_INVENTORY`, `SOF_CIRCUIT_INVENTORY_XREF`).
   - **`USAC_RHC_SCHEMA`** — Federal Rural Health Care reimbursement context (`USAC_FRN`, `USAC_HCP`, `USAC_CREDIT`).
   - **`INVOICE_EXTRACT_SCHEMA`** — Rich LLM-extracted invoice headers, line items, and extraction telemetry (`LLM_INVOICE_EXTRACT`, `LLM_INVOICE_LINE`).

2. **Governance Table (`DATA_QUALITY_EXCEPTION`):**
   - Added to `SERVICE_AGREEMENTS` via `V1.0.61__adr_governance_confidence_and_four_way_rules.sql` and `003_tables.sql` to capture structured exceptions (`exception_id`, `source_table`, `source_record_id`, `rule_code`, `severity`, `field_name`, `message`, `status`, `owner`, `created_at`, `resolved_at`, `updated_at`).

3. **Additive Governance, Lineage & Geocoding Columns (`V1.0.61` & `003_tables.sql`):**
   - `SA_DOCUMENT`: `document_hash`, `extraction_confidence`
   - `SA_ORDER_SERVICE`: `extraction_confidence`
   - `SA_LOCATION`: `normalized_address_key`, `latitude`, `longitude`
   - `SA_INVOICE_CHARGE`: `match_confidence`, `raw_record`
   - `SA_SERVICE_INSTANCE`: `match_confidence`
   - `ANOMALIES`: `prompt_version`, `prompt_hash`, `model_id`, `billing_direction`

4. **Canonical Reconciliation & Completeness Rules:**
   - Order-summary validation verifies both family rollups (`ethernet + internet`) and line-level sum (`sum(services.mrc) == total_mrc` within `$0.01`) across `service_order_writer.py` and `sp_extract_service_order.py`, logging discrepancies cleanly without silently discarding extracted orders.

---

## Alternatives Considered

### Alternative A: Five-Schema Horizontal Medallion Split (`RAW / CORE / MART / AI / GOV`)
- **Rejected.** Moving existing tables across five technical-layer schemas would break active Azure Function App queries, Terraform/schemachange grant topologies, Cosmos sync bridges, and `semantic_model.yaml` bindings, while multiplying `GRANT` surface area (`ON FUTURE TABLES` requires `MANAGE GRANTS` outside app-admin roles). Domain boundaries already isolate ownership cadences cleanly (`V1.0.6` least-privilege split on `USAC_RHC_SCHEMA`, independent extraction cadence on `INVOICE_EXTRACT_SCHEMA`) inside a single database that permits zero-copy cross-schema SQL joins.

---

## Consequences

- **Positive:** Single-database cross-schema joins remain zero-ETL; every governance control from the target specification (`DATA_QUALITY_EXCEPTION`, deduplication hashes, location keys, match/extraction confidence, prompt lineage) is live without breaking backwards compatibility.
- **Operational:** All new tables in `SERVICE_AGREEMENTS` and sibling schemas must declare explicit `TELECOM_AUDIT_DBR_RO` / `DBR_W` / `DBR_ADMIN` grants inline in their migration scripts (`V1.0.61`, `V1.0.6`).
- **Artifacts Updated:** `db/migrations/V1.0.61__adr_governance_confidence_and_four_way_rules.sql`, `db/schema/003_tables.sql`, `db/cortex/semantic_model.yaml`, `db/tests/test_adr_governance_schema.py`.
