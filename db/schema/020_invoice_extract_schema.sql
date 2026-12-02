-- =============================================================================
-- INVOICE_EXTRACT_SCHEMA - LLM-extracted invoice landing schema
--
-- Holds invoice data extracted from PDFs by an LLM pipeline (an upstream
-- invoice-extraction Function App; additional pipelines can land here too). This is a parallel ingestion path to the existing
-- SERVICE_AGREEMENTS.INVOICES_REF + SA_INVOICE_CHARGE tables, which were
-- shaped for the lean Event Hub event payload and intentionally drop the
-- LLM-only fields (extraction telemetry, ship_to_location, vendor
-- identification, payment info, warnings, confidence scores).
--
-- Why a sibling schema (INVOICE_EXTRACT_SCHEMA) and not new tables in
-- SERVICE_AGREEMENTS:
--   1. Different pipeline. SERVICE_AGREEMENTS.INVOICES_REF expects the SA
--      invoice MS Event Hub shape; this schema accepts the rich LLM PDF
--      extract shape. Separate schemas keep the two pipelines from
--      colliding on column names or update cadences.
--   2. Different audit grain. LLM extracts carry per-row source-table /
--      source-row indices, model deployment, prompt version, latency,
--      tokens. The SA pipeline doesn't need any of that and shouldn't
--      pay for the storage.
--   3. Different access boundaries. The Telecom Ops PoC team that owns the
--      extraction pipeline is not necessarily the same as the SA team.
--   4. Same sibling-schema pattern as USAC_RHC_SCHEMA. Aligns with spec
--      section 4 schema-split principle without prematurely committing
--      to the full RAW/CORE/MART/AI/GOV split.
--
-- Anomaly use cases this enables (downstream PRs):
--   - DUPLICATE_LLM_EXTRACT: same vendor + invoice_id extracted multiple
--     times with different total_amount (extraction drift).
--   - INVOICE_VS_USAC_REIMBURSEMENT_GAP: LLM_INVOICE_LINE.service_id
--     joins to USAC_CREDIT.related_circuit (Apex Fiber's IDs follow
--     the same '<num>-INET-AFN' / '<num>-ENET-AFN' pattern in both
--     systems - this is the missing link).
--   - SHIPTO_NOT_IN_HCP: LLM_INVOICE_LINE.ship_to_location for a vendor
--     we're filing USAC reimbursement for, but no matching HCP exists in
--     USAC_HCP. Indicates either a coverage gap or a dead site still
--     billing.
--   - LOW_CONFIDENCE_EXTRACT: LLM_INVOICE_EXTRACT.confidence_scores
--     contains any field below threshold; route to review queue
--     (spec section 14 control 4).
--
-- Per stakeholder direction (2026-06-10): the mutable header table
-- (LLM_INVOICE_EXTRACT) gets ingested_at + updated_at; the append-only
-- line table (LLM_INVOICE_LINE) gets ingested_at only. NO temporal
-- versioning columns and NO _HISTORY shadow tables on this schema.
--
-- Executor role: ADMIN_TELECOM_AUDIT_DB_DEV (the FR that owns the DEV
-- database; CREATE SCHEMA via TELECOM_AUDIT_DBR_SCHEMA_CREATE).
--
-- =============================================================================

USE ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
USE DATABASE TELECOM_AUDIT_DB_DEV;

CREATE SCHEMA IF NOT EXISTS TELECOM_AUDIT_DB_DEV.INVOICE_EXTRACT_SCHEMA;

USE SCHEMA TELECOM_AUDIT_DB_DEV.INVOICE_EXTRACT_SCHEMA;

-- =============================================================================
-- LLM_INVOICE_EXTRACT - header + extraction telemetry + amounts
--
-- One row per (vendor_name, invoice_id, pdf_file_url) tuple. Re-extracting
-- the same PDF with a newer prompt version produces a NEW row (not an
-- UPDATE) because we want the audit trail of how extractions changed.
-- Snowflake doesn't enforce UNIQUE; the loader checks (vendor_name,
-- invoice_id, pdf_file_url, model_deployment, prompt_version) before
-- INSERT.
-- =============================================================================

CREATE TABLE IF NOT EXISTS LLM_INVOICE_EXTRACT (
    invoice_extract_id      VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    -- Identity
    vendor_name             VARCHAR        NOT NULL,
    invoice_id              VARCHAR        NOT NULL,
    pdf_file_url            VARCHAR,
    -- Extraction telemetry
    extracted_at            TIMESTAMP_TZ,
    extraction_method       VARCHAR,
    model_deployment        VARCHAR,
    prompt_version          VARCHAR,
    service_category        VARCHAR,
    -- Invoice header
    invoice_number          VARCHAR,
    invoice_date            DATE,
    due_date                DATE,
    po_number               VARCHAR,
    account_number          VARCHAR,
    billing_period_start    DATE,
    billing_period_end      DATE,
    -- Amounts
    subtotal                NUMBER(14,4),
    tax_amount              NUMBER(14,4),
    total_amount            NUMBER(14,4),
    amount_due              NUMBER(14,4),
    currency                VARCHAR,
    payment_currency        VARCHAR,
    previous_balance        NUMBER(14,4),
    payments_received       NUMBER(14,4),
    adjustments             NUMBER(14,4),
    -- Audit / rare-query (kept as VARIANT)
    vendor_identification   VARIANT,
    payment_info            VARIANT,
    warnings                VARIANT,
    confidence_scores       VARIANT,
    notes                   VARCHAR,
    -- Quality / cost tracking
    page_count              INTEGER,
    tokens_in               INTEGER,
    tokens_out              INTEGER,
    latency_ms              INTEGER,
    -- Lineage (full payload for replay / future shredding)
    raw_json                VARIANT,
    -- Timestamps
    ingested_at             TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at              TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- =============================================================================
-- LLM_INVOICE_LINE - per-line items
--
-- One row per element in the source JSON line_items array. line_seq
-- preserves source order; (source_table_index, source_row_index) carry
-- the LLM's table+row position within the PDF for back-tracing. service_id
-- is the carrier-internal service identifier (e.g. Apex Fiber's
-- "900030-INET-AFN") and is the join key to USAC_CREDIT.related_circuit
-- and to SERVICE_AGREEMENTS.SA_ORDER_SERVICE for anomaly enrichment.
-- =============================================================================

CREATE TABLE IF NOT EXISTS LLM_INVOICE_LINE (
    line_id                 VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    invoice_extract_id      VARCHAR        NOT NULL REFERENCES LLM_INVOICE_EXTRACT(invoice_extract_id),
    line_seq                INTEGER        NOT NULL,
    description             VARCHAR,
    quantity                NUMBER(12,3),
    unit_price              NUMBER(12,4),
    amount                  NUMBER(12,4),
    service_category        VARCHAR,
    service_id              VARCHAR,
    tax_amount              NUMBER(12,4),
    ship_to_location        VARCHAR,
    billing_period_start    DATE,
    billing_period_end      DATE,
    source_table_index      INTEGER,
    source_row_index        INTEGER,
    raw_record              VARIANT,
    ingested_at             TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- service_id is the most common anomaly-time join key (links Apex Fiber
-- billing to USAC reimbursement and to SA contract data).
ALTER TABLE LLM_INVOICE_LINE CLUSTER BY (service_id);

-- =============================================================================
-- Grants - re-use existing DBRs per the role-management standard.
-- ON FUTURE TABLES intentionally omitted (requires account-level
-- MANAGE GRANTS; tracked under the existing
-- the SECURITYADMIN setup script sysadmin
-- ask, which should be extended to cover this schema too).
-- =============================================================================

GRANT USAGE ON SCHEMA INVOICE_EXTRACT_SCHEMA TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;
GRANT USAGE ON SCHEMA INVOICE_EXTRACT_SCHEMA TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
GRANT USAGE ON SCHEMA INVOICE_EXTRACT_SCHEMA TO DATABASE ROLE TELECOM_AUDIT_DBR_ADMIN;

GRANT SELECT ON ALL TABLES IN SCHEMA INVOICE_EXTRACT_SCHEMA
    TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA INVOICE_EXTRACT_SCHEMA
    TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
GRANT ALL ON SCHEMA INVOICE_EXTRACT_SCHEMA TO DATABASE ROLE TELECOM_AUDIT_DBR_ADMIN;
GRANT ALL ON ALL TABLES IN SCHEMA INVOICE_EXTRACT_SCHEMA
    TO DATABASE ROLE TELECOM_AUDIT_DBR_ADMIN;

-- =============================================================================
-- Verification (read-only)
-- =============================================================================

SHOW SCHEMAS LIKE 'INVOICE_EXTRACT_SCHEMA' IN DATABASE TELECOM_AUDIT_DB_DEV;
SHOW TABLES IN SCHEMA TELECOM_AUDIT_DB_DEV.INVOICE_EXTRACT_SCHEMA;
SHOW GRANTS ON SCHEMA TELECOM_AUDIT_DB_DEV.INVOICE_EXTRACT_SCHEMA;
