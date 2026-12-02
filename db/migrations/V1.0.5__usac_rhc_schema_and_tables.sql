-- =============================================================================
-- V1.0.5 -- USAC Rural Health Care (RHC) schema and tables
--
-- Reason: db/schema/010_usac_rhc_schema.sql was hand-applied in DEV on
--   2026-06-11 under ADMIN_TELECOM_AUDIT_DB_DEV, but it was never migrated
--   into db/migrations/. That leaves stage (TELECOM_AUDIT_DB_STAGE) and
--   prod (TELECOM_AUDIT_DB_PROD) without any of the USAC_RHC_SCHEMA objects
--   and blocks any Snowflake deploy of those envs.
--
-- What this deploys:
--   - Schema: USAC_RHC_SCHEMA
--   - Tables: USAC_FRN, USAC_HCP, USAC_CREDIT
--   - Cluster key on USAC_CREDIT.circuit_account_number
--
-- What this deliberately does NOT deploy:
--   - Grants -- those live in V1.0.6__sibling_schema_grants.sql alongside
--     the INVOICE_EXTRACT_SCHEMA and VENDOR_INVENTORY grants (also missing
--     from migrations today).
--   - `ON FUTURE TABLES` grants -- require account-level MANAGE GRANTS which
--     the DDL admin role does not hold. Every new USAC_RHC_SCHEMA table must
--     have explicit grants added alongside its CREATE TABLE.
--
-- Idempotency: every statement is either `CREATE ... IF NOT EXISTS` or a
--   role/db/schema context switch. There is no `ALTER TABLE` -- the
--   clustering key on USAC_CREDIT is declared inline on the CREATE TABLE
--   so it is set on first creation in stage/prod without a separate ALTER
--   that would require OWNERSHIP on the pre-existing DEV table.
--   Re-runs in DEV (where these objects already exist from the manual
--   apply) are true no-ops.
--
-- Variables (injected by schemachange --vars):
--   {{ database }}   TELECOM_AUDIT_DB_DEV | TELECOM_AUDIT_DB_STAGE | TELECOM_AUDIT_DB_PROD
--   {{ ddl_role }}   TELECOM_AUDIT_DEV_ADMIN_ROLE | TELECOM_AUDIT_STAGE_ADMIN_ROLE | TELECOM_AUDIT_PROD_ADMIN_ROLE
--
-- USAC_RHC_SCHEMA is hardcoded (fixed name across envs). If future envs
-- ever need distinct names, add a `usac_rhc_schema` var to schemachange
-- (in .github/workflows/deploy_snowflake_schema.yml and db/schemachange.yml)
-- and swap the identifier here.
--
-- Roles:
--   {{ ddl_role }}   -- TELECOM_AUDIT_*_ADMIN_ROLE. Runs this migration. Owns the
--                     new schema and tables after CREATE.
--   {{ etl_role }}   -- TELECOM_AUDIT_*_ETL_ROLE. Function-app runtime role.
--                     Not used directly here; it inherits USAGE + read/write on
--                     these tables via the DBR grants applied in V1.0.6.
--
-- =============================================================================

USE ROLE {{ ddl_role }};
USE DATABASE {{ database }};

CREATE SCHEMA IF NOT EXISTS {{ database }}.USAC_RHC_SCHEMA;
USE SCHEMA {{ database }}.USAC_RHC_SCHEMA;

-- =============================================================================
-- USAC_FRN -- Funding Request (header)
-- One row per USAC FRN (Funding Request Number). Updates happen as USAC
-- adjusts committed_amount through their review cycle.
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
-- USAC_HCP -- Health Care Provider (site dim)
-- One row per HCP_NO (USAC's site identifier). De-duped on insert by hcp_no.
-- rural_status values mirror the source CSV: 'Active' | 'Active Urban' |
-- 'Disconnected' | 'Changed'.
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
-- USAC_CREDIT -- Credit event (fact; one row per CSV line)
-- The join target for anomaly enrichment. Cross-schema FKs are NOT enforced
-- (circuit_account_number etc. are used as explicit-equality join keys in
-- anomaly procedures). Idempotent re-load via source_row_hash.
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
    -- Bandwidth (sanity-check anomalies vs SA_ORDER_SERVICE)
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
)
-- Cluster on the most common anomaly-time join key. Declared inline on the
-- CREATE TABLE so it is set on first creation in stage/prod and needs no
-- follow-up ALTER (which would require OWNERSHIP on the DEV table that was
-- originally created under ADMIN_TELECOM_AUDIT_DB_DEV, not {{ ddl_role }}).
-- Snowflake auto-clusters after a populated table reaches threshold size;
-- the declaration lets the optimizer use the key from the first INSERT.
CLUSTER BY (circuit_account_number);

