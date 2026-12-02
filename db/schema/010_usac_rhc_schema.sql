-- =============================================================================
-- USAC Rural Health Care (RHC) Reimbursements Schema
--
-- Holds USAC RHC funding-request and credit-event data so anomaly detection in
-- SERVICE_AGREEMENTS can join it as additional context. Source data: the
-- internal "FY<year> Credit Report" CSV (see
-- docs/plans/usac-rhc-data-ingestion.md for the column-by-column mapping).
--
-- Why a sibling schema (USAC_RHC_SCHEMA) and not new tables in SERVICE_AGREEMENTS:
--   1. Different ownership grain. USAC data is a federal-program reimbursement
--      record; the rest of SERVICE_AGREEMENTS tracks the contract/invoice
--      lifecycle. Keeping them separate matches the spec section 4 schema-split
--      principle (RAW/CORE/MART/AI/GOV) without prematurely committing to it.
--   2. Different access patterns. Finance/USAC ops should be able to read
--      reimbursements without being granted SELECT on the broader SA tables.
--      Keeping it in its own schema lets that role split happen later without
--      a re-org.
--   3. Different update cadence. Credit events arrive on USAC's release
--      schedule; SA tables update on every invoice. Schema isolation keeps
--      change-windows independent.
--
-- Anomaly use cases this enables (future work; see
-- docs/plans/usac-rhc-data-ingestion.md):
--   - REIMBURSEMENT_GAP: SA invoice charge exists for an FRN-eligible circuit
--     but no USAC credit posted for that period.
--   - DOUBLE_REIMBURSEMENT: same circuit + period appears in multiple credits.
--   - CREDIT_VS_INVOICE_MISMATCH: USAC credit_amount diverges from
--     (invoiced_amount * expected_discount_pct) beyond tolerance.
--   - DISCONNECTED_BILLED: HCP rural_status = 'Disconnected' but credit posted
--     for a date after the disconnect.
--   - ORPHAN_CREDIT: USAC credit posted but no matching SA_INVOICE_CHARGE.
--
-- Per stakeholder direction (2026-06-10): each table carries an
-- environment-appropriate create timestamp (first_seen_at / created_at /
-- ingested_at depending on table semantics) plus updated_at where mutable;
-- NO temporal versioning columns (version_no/valid_from/etc.)
-- and NO _HISTORY shadow tables on this schema for now.
--
-- Executor role: ADMIN_TELECOM_AUDIT_DB_DEV (the FR that owns the DEV database
-- and now inherits CREATE SCHEMA via TELECOM_AUDIT_DBR_SCHEMA_CREATE - see
-- snowflake/admin/role_management/dev_schema_create_role.sql).
--
-- Applied: 2026-06-11 via Python connector under ADMIN_TELECOM_AUDIT_DB_DEV.
--   17 of 20 statements OK; the
--   3 'ON FUTURE TABLES' grants failed for lack of account-level MANAGE
--   GRANTS and were moved out of this file into an administrator script:
--   the SECURITYADMIN setup script
--
-- =============================================================================

USE ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
USE DATABASE TELECOM_AUDIT_DB_DEV;

-- =============================================================================
-- Schema
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS TELECOM_AUDIT_DB_DEV.USAC_RHC_SCHEMA;

USE SCHEMA TELECOM_AUDIT_DB_DEV.USAC_RHC_SCHEMA;

-- =============================================================================
-- USAC_FRN  - Funding Request (header)
--
-- One row per USAC FRN (Funding Request Number). The FRN is the federal
-- identifier USAC issues for an approved RHC funding request. Updates happen
-- as USAC adjusts committed_amount through their review cycle.
-- =============================================================================

CREATE TABLE IF NOT EXISTS USAC_FRN (
    frn_number             VARCHAR        NOT NULL PRIMARY KEY,
    filing_year            INTEGER,
    -- USAC review lifecycle: 'submitted' | 'committed' | 'released' | 'denied'
    status                 VARCHAR,
    estimated_amount       NUMBER(14,4),
    committed_amount       NUMBER(14,4),
    released_amount        NUMBER(14,4),
    filing_co_inv_number   VARCHAR,
    sc_inv_number          VARCHAR,
    source_file            VARCHAR,
    first_seen_at          TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at             TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- =============================================================================
-- USAC_HCP  - Health Care Provider (site dim)
--
-- One row per HCP_NO (USAC's site identifier). De-duped on insert by hcp_no.
-- rural_status values mirror the source CSV: 'Active' | 'Active Urban' |
-- 'Disconnected' | 'Changed'. 'Active Urban' is a USAC-specific designation
-- (urban HCPs receive a smaller subsidy band than rural).
-- =============================================================================

CREATE TABLE IF NOT EXISTS USAC_HCP (
    hcp_no             VARCHAR        NOT NULL PRIMARY KEY,
    hcp_name           VARCHAR,
    hcp_address_raw    VARCHAR,
    rural_status       VARCHAR,
    created_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- =============================================================================
-- USAC_CREDIT  - Credit event (fact; one row per CSV line)
--
-- This is the join target for anomaly enrichment. Foreign keys back to
-- USAC_FRN and USAC_HCP. The circuit_account_number / circuit_number /
-- circuit_sub_account columns are NOT enforced FKs to SERVICE_AGREEMENTS
-- because cross-schema RI is messy; instead anomaly procedures join on these
-- VARCHAR keys with explicit equality.
--
-- Idempotent re-load: source_row_hash is a deterministic SHA-256 of the
-- CSV row (canonical column order). Re-running the loader for the same
-- source CSV won't duplicate rows.
-- =============================================================================

CREATE TABLE IF NOT EXISTS USAC_CREDIT (
    credit_id                  VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    -- FRN linkage (parent funding request)
    frn_number                 VARCHAR        REFERENCES USAC_FRN(frn_number),
    frn_seq                    INTEGER,
    -- Site linkage
    hcp_no                     VARCHAR        REFERENCES USAC_HCP(hcp_no),
    -- Credit event details
    release_invoice            VARCHAR,
    credit_type                VARCHAR,
    credit_amount              NUMBER(14,4)   NOT NULL,
    check_or_invoice_date      DATE,
    credit_comment             VARCHAR,
    estimate                   VARCHAR,
    -- Operational refs (not FK-enforced; cross-schema)
    related_circuit            VARCHAR,
    related_fa                 VARCHAR,
    fa_date                    DATE,
    -- Carrier (denormalized; future task: vendor normalization dim)
    carrier_name               VARCHAR,
    -- Circuit identifiers (anomaly join keys)
    circuit_account_number     VARCHAR,
    circuit_old_account_number VARCHAR,
    circuit_sub_account        VARCHAR,
    circuit_new_expense_type   VARCHAR,
    circuit_description        VARCHAR,
    circuit_number             VARCHAR,
    -- Bandwidth (sometimes used for sanity-check anomalies vs SA_ORDER_SERVICE)
    upload_speed               NUMBER(14,3),
    upload_unit                VARCHAR,
    download_speed             NUMBER(14,3),
    download_unit              VARCHAR,
    -- Filing tracking
    filing_co_inv_number       VARCHAR,
    sc_inv_number              VARCHAR,
    -- Status carry-forward from CSV
    new_circuit_status         VARCHAR,
    -- Lineage / idempotency
    source_row_hash            VARCHAR,
    source_file                VARCHAR,
    source_fy                  INTEGER,
    -- Timestamps
    ingested_at                TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at                 TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- Cluster on the most common anomaly-time join key. Snowflake auto-clusters
-- after a populated table reaches threshold size; declaring it here lets the
-- optimizer use it from the first INSERT.
ALTER TABLE USAC_CREDIT CLUSTER BY (circuit_account_number);

-- =============================================================================
-- Grants
--
-- Compliant with docs/standards/snowflake_role_management_standards.md:
-- Privileges go on Database Roles (DBRs), DBRs get rolled up to existing
-- Functional Roles. We re-use the existing TELECOM_AUDIT_DBR_RO / DBR_W /
-- DBR_ADMIN database roles rather than introducing new roles for one schema.
-- =============================================================================

-- USAGE on the schema for every role that already touches SERVICE_AGREEMENTS
GRANT USAGE ON SCHEMA USAC_RHC_SCHEMA TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;
GRANT USAGE ON SCHEMA USAC_RHC_SCHEMA TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
GRANT USAGE ON SCHEMA USAC_RHC_SCHEMA TO DATABASE ROLE TELECOM_AUDIT_DBR_ADMIN;

-- Read access (for analysts, Cortex Analyst, anomaly-detection procedures)
GRANT SELECT ON ALL TABLES IN SCHEMA USAC_RHC_SCHEMA
    TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;

-- Write access (for the CSV loader and any future UPDATE flows)
GRANT INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA USAC_RHC_SCHEMA
    TO DATABASE ROLE TELECOM_AUDIT_DBR_W;

-- Admin (DDL changes on the schema itself)
GRANT ALL ON SCHEMA USAC_RHC_SCHEMA TO DATABASE ROLE TELECOM_AUDIT_DBR_ADMIN;
GRANT ALL ON ALL TABLES IN SCHEMA USAC_RHC_SCHEMA
    TO DATABASE ROLE TELECOM_AUDIT_DBR_ADMIN;

-- NOTE: 'GRANT ... ON FUTURE TABLES' statements are intentionally NOT in this
-- file. ON FUTURE GRANTS require the executor to have account-level
-- MANAGE GRANTS, which only SECURITYADMIN holds. The app team's
-- ADMIN_TELECOM_AUDIT_DB_DEV does NOT have it, so future-grant DDL has to flow
-- through a separate administrator provisioning script. Until that lands, every new table created
-- in this schema must have RO/W/ADMIN grants applied explicitly (do this
-- alongside the CREATE TABLE statement). See:
--   the SECURITYADMIN setup script

-- =============================================================================
-- Verification (read-only)
-- =============================================================================

SHOW SCHEMAS IN DATABASE TELECOM_AUDIT_DB_DEV;
SHOW TABLES IN SCHEMA TELECOM_AUDIT_DB_DEV.USAC_RHC_SCHEMA;
SHOW GRANTS ON SCHEMA TELECOM_AUDIT_DB_DEV.USAC_RHC_SCHEMA;
SHOW GRANTS ON TABLE TELECOM_AUDIT_DB_DEV.USAC_RHC_SCHEMA.USAC_CREDIT;
