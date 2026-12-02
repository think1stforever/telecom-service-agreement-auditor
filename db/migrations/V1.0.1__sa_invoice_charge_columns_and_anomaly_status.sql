-- =============================================================================
-- V1.0.1 -- SA_INVOICE_CHARGE column backfill + INVOICES_REF anomaly_status
--
-- SA_INVOICE_CHARGE in V1.0.0 only had the base columns from the initial
-- schema sketch. sp_compare_invoice_to_contract and sp_detect_anomalies
-- both expect the full charge record (match fields, delta, bandwidth,
-- period bounds). This migration adds those columns so both procedures can
-- run against the real table.
--
-- INVOICES_REF gains anomaly_status so sp_detect_anomalies can persist the
-- computed PASS / WARNING / FAIL classification back to the invoice row.
--
-- Idempotent: all statements use ALTER TABLE ... IF NOT EXISTS / ADD COLUMN
-- IF NOT EXISTS (Snowflake syntax).
--
-- =============================================================================

USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

-- ---------------------------------------------------------------------------
-- SA_INVOICE_CHARGE -- add columns expected by sp_compare_invoice_to_contract
-- and sp_detect_anomalies
-- ---------------------------------------------------------------------------
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS invoiced_amount         NUMBER(12,4);
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS so_id                   VARCHAR;
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS service_id              VARCHAR;
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS service_family          VARCHAR;
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS product_type            VARCHAR;
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS contracted_amount       NUMBER(12,4);
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS delta_pct               NUMBER(8,4);
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS match_status            VARCHAR;
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS invoiced_bandwidth_mbps NUMBER(12,2);
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS contracted_bandwidth_mbps NUMBER(12,2);
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS billing_period_start    DATE;
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS billing_period_end      DATE;
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS updated_at              TIMESTAMP_TZ;

-- The original charge_amount column is superseded by invoiced_amount (aligned
-- naming with the Snowpark procedures). Retain charge_amount for backward
-- compatibility; it is no longer written by new code.

-- ---------------------------------------------------------------------------
-- INVOICES_REF -- add anomaly_status to persist PASS / WARNING / FAIL
-- and updated_at for sp_detect_anomalies UPDATE statement
-- ---------------------------------------------------------------------------
ALTER TABLE INVOICES_REF ADD COLUMN IF NOT EXISTS anomaly_status VARCHAR;
ALTER TABLE INVOICES_REF ADD COLUMN IF NOT EXISTS updated_at     TIMESTAMP_TZ;


