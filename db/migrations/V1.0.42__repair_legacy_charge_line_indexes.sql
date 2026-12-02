-- =============================================================================
-- V1.0.42 -- Repair nullable legacy SA_INVOICE_CHARGE.line_index rows
--
-- V1.0.15 made invoice_id + line_index the charge identity. Older comparison
-- runs left NULL line_index values that cannot match the current MERGE. Remove
-- those rows when indexed replacements already exist; otherwise backfill a
-- deterministic source-order index so replay can converge.
-- =============================================================================
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

CREATE OR REPLACE TRANSIENT TABLE SA_INVOICE_CHARGE_NULL_LINE_INDEX_REPAIR AS
WITH indexed_invoices AS (
    SELECT DISTINCT invoice_id
    FROM SA_INVOICE_CHARGE
    WHERE line_index IS NOT NULL
)
SELECT legacy.charge_id,
       legacy.invoice_id,
       ROW_NUMBER() OVER (
           PARTITION BY legacy.invoice_id
           ORDER BY legacy.created_at NULLS LAST, legacy.charge_id
       ) AS repair_line_index,
       IFF(indexed.invoice_id IS NULL, FALSE, TRUE) AS has_indexed_rows
FROM SA_INVOICE_CHARGE legacy
LEFT JOIN indexed_invoices indexed
    ON indexed.invoice_id = legacy.invoice_id
WHERE legacy.line_index IS NULL;

DELETE FROM ANOMALIES
WHERE charge_id IN (
    SELECT charge_id
    FROM SA_INVOICE_CHARGE_NULL_LINE_INDEX_REPAIR
    WHERE has_indexed_rows
)
AND detection_method IN ('rule', 'llm');

UPDATE ANOMALIES
SET status = 'resolved',
    charge_id = NULL,
    updated_at = CURRENT_TIMESTAMP()
WHERE charge_id IN (
    SELECT charge_id
    FROM SA_INVOICE_CHARGE_NULL_LINE_INDEX_REPAIR
    WHERE has_indexed_rows
)
AND detection_method NOT IN ('rule', 'llm');

DELETE FROM SA_INVOICE_CHARGE
WHERE charge_id IN (
    SELECT charge_id
    FROM SA_INVOICE_CHARGE_NULL_LINE_INDEX_REPAIR
    WHERE has_indexed_rows
);

UPDATE SA_INVOICE_CHARGE AS target
SET line_index = repair.repair_line_index,
    updated_at = CURRENT_TIMESTAMP()
FROM SA_INVOICE_CHARGE_NULL_LINE_INDEX_REPAIR AS repair
WHERE target.charge_id = repair.charge_id
  AND repair.has_indexed_rows = FALSE;

DROP TABLE IF EXISTS SA_INVOICE_CHARGE_NULL_LINE_INDEX_REPAIR;
