-- =============================================================================
-- V1.0.17 -- Repair legacy charge rows from pre-line_index comparison runs
--
-- V1.0.15 changed SA_INVOICE_CHARGE idempotency to invoice_id + line_index.
-- DEV E2E runs before that fix left duplicate legacy rows with NULL line_index
-- beside the rebuilt per-line rows. Those stale rows can inflate anomaly counts
-- until removed. This migration removes only invoices that already have rebuilt
-- non-NULL line_index rows, clears derived rule/LLM anomalies for those invoices,
-- and resets anomaly_status so detection can be rerun against the clean charge set.
-- It intentionally does not call comparison or detection procedures during schema
-- deploy because those procedures may invoke Cortex and can be operationally slow.
-- =============================================================================

USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

CREATE OR REPLACE TRANSIENT TABLE STALE_LINE_INDEX_CHARGE_REPAIR AS
SELECT DISTINCT legacy.invoice_id
FROM SA_INVOICE_CHARGE legacy
WHERE legacy.line_index IS NULL
  AND EXISTS (
      SELECT 1
      FROM SA_INVOICE_CHARGE indexed
      WHERE indexed.invoice_id = legacy.invoice_id
        AND indexed.line_index IS NOT NULL
  );

DELETE FROM ANOMALIES
WHERE invoice_id IN (
    SELECT invoice_id FROM STALE_LINE_INDEX_CHARGE_REPAIR
)
  AND detection_method IN ('rule', 'llm');

DELETE FROM SA_INVOICE_CHARGE
WHERE line_index IS NULL
  AND invoice_id IN (
      SELECT invoice_id FROM STALE_LINE_INDEX_CHARGE_REPAIR
  );

UPDATE INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT
SET anomaly_status = NULL,
    updated_at = CURRENT_TIMESTAMP()
WHERE invoice_id IN (
    SELECT invoice_id FROM STALE_LINE_INDEX_CHARGE_REPAIR
);

DROP TABLE IF EXISTS STALE_LINE_INDEX_CHARGE_REPAIR;
