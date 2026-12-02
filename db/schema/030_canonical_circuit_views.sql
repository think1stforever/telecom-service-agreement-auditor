-- =============================================================================
-- Canonical CIRCUIT_ID layer
--
-- CIRCUIT_ID is the source of truth for identifying a vendor circuit across
-- inventory, invoices, and service order forms. It is the normalized
-- (uppercase, alphanumeric-only) form of the vendor's SERVICE_ID.
--
-- Objects created:
--   UDF:  NORMALIZE_CIRCUIT_ID(VARCHAR) -> VARCHAR
--   UDF:  NORMALIZE_STREET_ADDR(VARCHAR) -> VARCHAR
--   View: V_CIRCUIT_INVENTORY   (latest inventory snapshot per circuit)
--   View: V_INVOICE_LINE        (invoice lines with CIRCUIT_ID)
--   View: V_CIRCUIT_ORDER_XREF  (SOF <-> inventory cross-reference)
--   View: V_CIRCUIT_MASTER      (one row per CIRCUIT_ID, provenance flags)
--   View: V_CIRCUIT_UNMATCHED   (circuits present in < 3 sources, flagged)
--   View: V_CIRCUIT_COVERAGE    (aggregate coverage % report)
--
-- Executor role: TELECOM_AUDIT_ADMIN_ROLE (inherits ADMIN_TELECOM_AUDIT_DB_DEV)
-- =============================================================================

USE ROLE TELECOM_AUDIT_ADMIN_ROLE;
USE WAREHOUSE TELECOM_AUDIT_WH_XS;
USE DATABASE TELECOM_AUDIT_DB_DEV;
USE SCHEMA SERVICE_AGREEMENTS;

-- -----------------------------------------------------------------------------
-- UDF: strip hyphens, spaces, special chars -> uppercase alphanumeric
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION NORMALIZE_CIRCUIT_ID(raw STRING)
RETURNS STRING
LANGUAGE SQL
IMMUTABLE
AS $$ UPPER(REGEXP_REPLACE(NVL(raw,''), '[^A-Za-z0-9]', '')) $$;

-- -----------------------------------------------------------------------------
-- UDF: normalize street address for SOF <-> inventory address matching
-- Uppercases, strips after first comma, expands common abbreviations.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION NORMALIZE_STREET_ADDR(raw STRING)
RETURNS STRING
LANGUAGE JAVASCRIPT
AS $$
    if (!RAW) return null;
    var s = RAW.toUpperCase().split(',')[0].trim();
    var abbr = {
        'BLVD':'BOULEVARD','AVE':'AVENUE','DR':'DRIVE','RD':'ROAD',
        'ST':'STREET','HWY':'HIGHWAY','PKWY':'PARKWAY','LN':'LANE',
        'CT':'COURT','PL':'PLACE','TER':'TERRACE',
        'E':'EAST','W':'WEST','N':'NORTH','S':'SOUTH',
        'NE':'NORTHEAST','NW':'NORTHWEST','SE':'SOUTHEAST','SW':'SOUTHWEST'
    };
    return s.replace(/\b(\w+)\b/g, function(w){ return abbr[w] || w; });
$$;

-- -----------------------------------------------------------------------------
-- V_CIRCUIT_INVENTORY
-- One row per canonical CIRCUIT_ID - latest snapshot from VENDOR_INVENTORY.SERVICE_INVENTORY.
-- SERVICE_INVENTORY stores the raw circuit ID as written by the vendor; normalization
-- is applied here at query time via NORMALIZE_CIRCUIT_ID() so joins to V_INVOICE_LINE
-- and V_CIRCUIT_ORDER_XREF (which also normalize) resolve correctly.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW V_CIRCUIT_INVENTORY AS
SELECT
    NORMALIZE_CIRCUIT_ID(CIRCUIT_ID) AS CIRCUIT_ID,
    CIRCUIT_ID              AS VENDOR_SERVICE_ID,
    STATUS,
    SERVICE_TYPE,
    SERVICE_CATEGORY,
    SERVICE_SPEED,
    SERVICE_SPEED_MBPS,
    MRC                     AS MONTHLY_BILLING_COST,
    MRC,
    A_LOCATION_ADDRESS,
    HANDOFF_A,
    HANDOFF_Z,
    IP_BLOCK,
    MSA_NUMBER,
    CONTRACT,
    VENDOR,
    SNAPSHOT_DATE,
    RECORD_SOURCE,
    LOAD_TIMESTAMP
FROM VENDOR_INVENTORY.SERVICE_INVENTORY
QUALIFY ROW_NUMBER() OVER (
    PARTITION BY NORMALIZE_CIRCUIT_ID(CIRCUIT_ID)
    ORDER BY SNAPSHOT_DATE DESC, LOAD_TIMESTAMP DESC, CIRCUIT_ID ASC
) = 1;

-- -----------------------------------------------------------------------------
-- V_INVOICE_LINE
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW V_INVOICE_LINE AS
SELECT
    l.LINE_ID, l.INVOICE_EXTRACT_ID, l.LINE_SEQ,
    NORMALIZE_CIRCUIT_ID(l.SERVICE_ID) AS CIRCUIT_ID,
    l.SERVICE_ID                       AS VENDOR_SERVICE_ID,
    l.SERVICE_ID                       AS SERVICE_ID,
    l.DESCRIPTION, l.QUANTITY, l.UNIT_PRICE, l.AMOUNT, l.SERVICE_CATEGORY,
    l.SHIP_TO_LOCATION, l.TAX_AMOUNT,
    e.INVOICE_NUMBER, e.INVOICE_DATE, e.BILLING_PERIOD_START, e.BILLING_PERIOD_END,
    e.VENDOR_NAME, l.INGESTED_AT
FROM INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE l
LEFT JOIN INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_EXTRACT e
       ON e.INVOICE_EXTRACT_ID = l.INVOICE_EXTRACT_ID;

-- -----------------------------------------------------------------------------
-- V_CIRCUIT_ORDER_XREF
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW V_CIRCUIT_ORDER_XREF AS
SELECT
    NORMALIZE_CIRCUIT_ID(INVENTORY_SERVICE_ID) AS CIRCUIT_ID,
    INVENTORY_SERVICE_ID                       AS VENDOR_SERVICE_ID,
    SO_NUMBER, CIRCUIT_SLOT, LOCATION_ID,
    INV_STATUS, INV_SERVICE_TYPE,
    MATCH_METHOD, MATCH_CONFIDENCE, MATCH_CANDIDATE_COUNT, RESOLUTION_NOTE,
    LOAD_TIMESTAMP
FROM VENDOR_INVENTORY.SOF_CIRCUIT_INVENTORY_XREF
WHERE INVENTORY_SERVICE_ID IS NOT NULL;

-- -----------------------------------------------------------------------------
-- V_CIRCUIT_MASTER - one row per canonical CIRCUIT_ID with provenance flags.
-- IN_INVENTORY : circuit exists in the vendor inventory feed
-- IN_INVOICE   : circuit appears on at least one invoice line
-- IN_SOF_XREF  : circuit has a matched service order
-- MATCH_CONFIDENCE / MATCH_CANDIDATE_COUNT reflect the address-matching quality
-- used to build SOF_CIRCUIT_INVENTORY_XREF (HIGH=1 candidate, MEDIUM=2, LOW=3+,
-- UNRESOLVED=0 / NULL address). Most matches are MEDIUM because Meridian Health sites
-- typically have 2-4 circuits each (internet + ethernet pairs).
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW V_CIRCUIT_MASTER AS
WITH all_ids AS (
    SELECT DISTINCT CIRCUIT_ID, 'INVENTORY' AS source FROM V_CIRCUIT_INVENTORY
    UNION ALL
    SELECT DISTINCT CIRCUIT_ID, 'INVOICE'   FROM V_INVOICE_LINE       WHERE NULLIF(CIRCUIT_ID,'') IS NOT NULL
    UNION ALL
    SELECT DISTINCT CIRCUIT_ID, 'SOF_XREF'  FROM V_CIRCUIT_ORDER_XREF WHERE NULLIF(CIRCUIT_ID,'') IS NOT NULL
)
SELECT
    a.CIRCUIT_ID,
    BOOLOR_AGG(a.source = 'INVENTORY') AS IN_INVENTORY,
    BOOLOR_AGG(a.source = 'INVOICE')   AS IN_INVOICE,
    BOOLOR_AGG(a.source = 'SOF_XREF')  AS IN_SOF_XREF,
    COALESCE(MAX(i.VENDOR_SERVICE_ID), MAX(l.VENDOR_SERVICE_ID), MAX(x.VENDOR_SERVICE_ID)) AS VENDOR_SERVICE_ID,
    MAX(i.STATUS)                      AS INVENTORY_STATUS,
    MAX(i.MONTHLY_BILLING_COST)        AS INVENTORY_MRC,
    MAX(i.A_LOCATION_ADDRESS)          AS A_LOCATION_ADDRESS,
    MAX(x.SO_NUMBER)                   AS SO_NUMBER,
    MAX(x.MATCH_CONFIDENCE)            AS MATCH_CONFIDENCE,
    MAX(x.MATCH_CANDIDATE_COUNT)       AS MATCH_CANDIDATE_COUNT,
    MAX(x.MATCH_METHOD)                AS MATCH_METHOD
FROM all_ids a
LEFT JOIN V_CIRCUIT_INVENTORY  i ON i.CIRCUIT_ID = a.CIRCUIT_ID
LEFT JOIN V_INVOICE_LINE        l ON l.CIRCUIT_ID = a.CIRCUIT_ID
LEFT JOIN V_CIRCUIT_ORDER_XREF x ON x.CIRCUIT_ID = a.CIRCUIT_ID
GROUP BY a.CIRCUIT_ID;

-- -----------------------------------------------------------------------------
-- V_CIRCUIT_UNMATCHED
-- Circuits present in at least one source but not all three.
-- MISSING_FROM is a pipe-separated list of sources the circuit is absent from.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW V_CIRCUIT_UNMATCHED AS
SELECT
    CIRCUIT_ID,
    VENDOR_SERVICE_ID,
    INVENTORY_STATUS,
    INVENTORY_MRC,
    SO_NUMBER,
    IN_INVENTORY,
    IN_INVOICE,
    IN_SOF_XREF,
    TRIM(
        IFF(NOT IN_INVENTORY, 'INVENTORY|', '') ||
        IFF(NOT IN_INVOICE,   'INVOICE|',   '') ||
        IFF(NOT IN_SOF_XREF,  'SOF_XREF|',  ''),
        '|'
    ) AS MISSING_FROM,
    CASE
        WHEN NOT IN_INVENTORY AND NOT IN_INVOICE                  THEN 'SOF_ONLY'
        WHEN NOT IN_INVENTORY AND NOT IN_SOF_XREF                 THEN 'INVOICE_ONLY'
        WHEN NOT IN_INVOICE   AND NOT IN_SOF_XREF                 THEN 'INVENTORY_ONLY'
        WHEN NOT IN_INVENTORY                                      THEN 'MISSING_FROM_INVENTORY'
        WHEN NOT IN_INVOICE                                        THEN 'MISSING_FROM_INVOICE'
        WHEN NOT IN_SOF_XREF                                       THEN 'MISSING_FROM_SOF'
        ELSE 'UNKNOWN'
    END AS UNMATCHED_REASON
FROM V_CIRCUIT_MASTER
WHERE NOT (IN_INVENTORY AND IN_INVOICE AND IN_SOF_XREF);

-- -----------------------------------------------------------------------------
-- V_CIRCUIT_COVERAGE - aggregate coverage report
-- One row with % of circuits fully matched across all three sources.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW V_CIRCUIT_COVERAGE AS
WITH totals AS (
    SELECT
        COUNT(*)                                                           AS total_unique_circuits,
        COUNT_IF(IN_INVENTORY)                                             AS circuits_in_inventory,
        COUNT_IF(IN_INVOICE)                                               AS circuits_in_invoice,
        COUNT_IF(IN_SOF_XREF)                                              AS circuits_in_sof,
        COUNT_IF(IN_INVENTORY AND IN_INVOICE AND IN_SOF_XREF)              AS circuits_matched_all_three,
        COUNT_IF(IN_INVENTORY AND IN_INVOICE AND NOT IN_SOF_XREF)          AS matched_inv_invoice_no_sof,
        COUNT_IF(IN_INVENTORY AND IN_SOF_XREF AND NOT IN_INVOICE)          AS matched_inv_sof_no_invoice,
        COUNT_IF(IN_INVOICE AND IN_SOF_XREF AND NOT IN_INVENTORY)          AS matched_invoice_sof_no_inv,
        COUNT_IF(IN_INVENTORY AND NOT IN_INVOICE AND NOT IN_SOF_XREF)      AS orphan_inventory_only,
        COUNT_IF(IN_INVOICE AND NOT IN_INVENTORY AND NOT IN_SOF_XREF)      AS orphan_invoice_only,
        COUNT_IF(IN_SOF_XREF AND NOT IN_INVENTORY AND NOT IN_INVOICE)      AS orphan_sof_only
    FROM V_CIRCUIT_MASTER
)
SELECT
    total_unique_circuits,
    circuits_in_inventory,
    circuits_in_invoice,
    circuits_in_sof,
    circuits_matched_all_three,
    matched_inv_invoice_no_sof,
    matched_inv_sof_no_invoice,
    matched_invoice_sof_no_inv,
    orphan_inventory_only,
    orphan_invoice_only,
    orphan_sof_only,
    ROUND(circuits_matched_all_three * 100.0 / NULLIF(total_unique_circuits, 0), 1) AS pct_fully_matched,
    ROUND(circuits_in_inventory      * 100.0 / NULLIF(total_unique_circuits, 0), 1) AS pct_in_inventory,
    ROUND(circuits_in_invoice        * 100.0 / NULLIF(total_unique_circuits, 0), 1) AS pct_in_invoice,
    ROUND(circuits_in_sof            * 100.0 / NULLIF(total_unique_circuits, 0), 1) AS pct_in_sof,
    CURRENT_TIMESTAMP() AS report_generated_at
FROM totals;

-- -----------------------------------------------------------------------------
-- Grants
-- -----------------------------------------------------------------------------
GRANT SELECT ON VIEW V_CIRCUIT_INVENTORY  TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;
GRANT SELECT ON VIEW V_INVOICE_LINE       TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;
GRANT SELECT ON VIEW V_CIRCUIT_ORDER_XREF TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;
GRANT SELECT ON VIEW V_CIRCUIT_MASTER     TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;
GRANT SELECT ON VIEW V_CIRCUIT_UNMATCHED  TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;
GRANT SELECT ON VIEW V_CIRCUIT_COVERAGE   TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;

GRANT SELECT ON VIEW V_CIRCUIT_INVENTORY  TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
GRANT SELECT ON VIEW V_INVOICE_LINE       TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
GRANT SELECT ON VIEW V_CIRCUIT_ORDER_XREF TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
GRANT SELECT ON VIEW V_CIRCUIT_MASTER     TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
GRANT SELECT ON VIEW V_CIRCUIT_UNMATCHED  TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
GRANT SELECT ON VIEW V_CIRCUIT_COVERAGE   TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
