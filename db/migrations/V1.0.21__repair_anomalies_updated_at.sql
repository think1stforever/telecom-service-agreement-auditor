-- =============================================================================
-- V1.0.21 -- Repair deployed ANOMALIES timestamp schema drift
--
-- V1.0.20 persists anomaly updates through ANOMALIES.UPDATED_AT. Some deployed
-- environments predate that column even though the source DDL defines it.
-- Repair the deployed table with a forward-only, idempotent migration.
-- =============================================================================
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

ALTER TABLE ANOMALIES ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP_TZ;
