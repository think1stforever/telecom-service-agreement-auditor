-- =============================================================================
-- V1.0.35 -- Backfill is_current + version_no onto tracked base tables
--
-- The canonical schema (db/schema/003_tables.sql) defines temporal versioning
-- columns (version_no, valid_from, valid_to, is_current, updated_by) on every
-- tracked entity. Those base tables were created by V1.0.0 before the temporal
-- columns existed, and 003_tables.sql uses CREATE TABLE IF NOT EXISTS, so the
-- live tables never received them. Read paths that filter is_current -- e.g.
-- sa_func_main GET /invoice-charges, which joins SA_INVOICE_CHARGE to
-- SA_SERVICE_ORDER on is_current -- fail with "invalid identifier IS_CURRENT".
--
-- This migration adds is_current and version_no (the two columns those read
-- paths depend on) to the six tracked tables using constant defaults, so
-- existing rows are immediately current at version 1. valid_from / valid_to /
-- updated_by are deferred to a later story.
--
-- Forward-only and idempotent: ALTER TABLE ... ADD COLUMN IF NOT EXISTS.
--
-- =============================================================================

USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

ALTER TABLE CONTRACTS ADD COLUMN IF NOT EXISTS is_current BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE CONTRACTS ADD COLUMN IF NOT EXISTS version_no NUMBER(10,0) NOT NULL DEFAULT 1;

ALTER TABLE INVOICES_REF ADD COLUMN IF NOT EXISTS is_current BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE INVOICES_REF ADD COLUMN IF NOT EXISTS version_no NUMBER(10,0) NOT NULL DEFAULT 1;

ALTER TABLE SA_SERVICE_ORDER ADD COLUMN IF NOT EXISTS is_current BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE SA_SERVICE_ORDER ADD COLUMN IF NOT EXISTS version_no NUMBER(10,0) NOT NULL DEFAULT 1;

ALTER TABLE SA_ORDER_SERVICE ADD COLUMN IF NOT EXISTS is_current BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE SA_ORDER_SERVICE ADD COLUMN IF NOT EXISTS version_no NUMBER(10,0) NOT NULL DEFAULT 1;

ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS is_current BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE SA_INVOICE_CHARGE ADD COLUMN IF NOT EXISTS version_no NUMBER(10,0) NOT NULL DEFAULT 1;

ALTER TABLE SA_SERVICE_INSTANCE ADD COLUMN IF NOT EXISTS is_current BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE SA_SERVICE_INSTANCE ADD COLUMN IF NOT EXISTS version_no NUMBER(10,0) NOT NULL DEFAULT 1;
