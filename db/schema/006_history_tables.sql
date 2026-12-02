USE DATABASE TELECOM_AUDIT_DB_DEV;
USE SCHEMA SERVICE_AGREEMENTS;

-- Temporal shadow tables. One row per historical version of each tracked entity.
-- Base tables (in 003_tables.sql) hold the CURRENT version only (where is_current=TRUE).
-- _HISTORY tables hold every prior version, snapshotted before each UPDATE.
--
-- change_type values: 'UPDATE' (row superseded by a newer version) | 'DELETE'
--   (entity removed) | 'INSERT_OVERRIDE' (insert into a slot that already had
--   a value, e.g. backfill).
--
-- Capture mechanism is intentionally NOT implemented in this DDL - the team
-- decides per-handler whether to capture in the Snowpark procedure (synchronous,
-- atomic with the UPDATE) or via a Snowflake STREAM + TASK pair (asynchronous,
-- spec section 10 alignment). Either way the shape of the _HISTORY rows is fixed here.
--
-- Primary key on each _HISTORY table is composite (entity_id, version_no) so a
-- given entity can have multiple history rows but at most one row per version.

CREATE TABLE IF NOT EXISTS CONTRACTS_HISTORY (
    contract_id     VARCHAR        NOT NULL,
    version_no      NUMBER(10,0)   NOT NULL,
    valid_from      TIMESTAMP_TZ   NOT NULL,
    valid_to        TIMESTAMP_TZ   NOT NULL,
    change_type     VARCHAR        NOT NULL,
    archived_at     TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    archived_by     VARCHAR        NOT NULL DEFAULT CURRENT_USER(),
    vendor_id       VARCHAR        NOT NULL,
    msa_reference   VARCHAR,
    effective_date  DATE,
    expiry_date     DATE,
    blob_path       VARCHAR,
    raw_text        VARIANT,
    status          VARCHAR,
    created_at      TIMESTAMP_TZ,
    updated_at      TIMESTAMP_TZ,
    updated_by      VARCHAR,
    PRIMARY KEY (contract_id, version_no)
);

CREATE TABLE IF NOT EXISTS INVOICES_REF_HISTORY (
    invoice_id        VARCHAR        NOT NULL,
    version_no        NUMBER(10,0)   NOT NULL,
    valid_from        TIMESTAMP_TZ   NOT NULL,
    valid_to          TIMESTAMP_TZ   NOT NULL,
    change_type       VARCHAR        NOT NULL,
    archived_at       TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    archived_by       VARCHAR        NOT NULL DEFAULT CURRENT_USER(),
    vendor_id         VARCHAR        NOT NULL,
    invoice_date      DATE,
    period_start      DATE,
    period_end        DATE,
    blob_path         VARCHAR,
    line_items        VARIANT,
    total_amount      NUMBER(14,4),
    currency          VARCHAR,
    source_event_id   VARCHAR,
    ingested_at       TIMESTAMP_TZ,
    updated_at        TIMESTAMP_TZ,
    updated_by        VARCHAR,
    PRIMARY KEY (invoice_id, version_no)
);

CREATE TABLE IF NOT EXISTS SA_SERVICE_ORDER_HISTORY (
    so_id              VARCHAR        NOT NULL,
    version_no         NUMBER(10,0)   NOT NULL,
    valid_from         TIMESTAMP_TZ   NOT NULL,
    valid_to           TIMESTAMP_TZ   NOT NULL,
    change_type        VARCHAR        NOT NULL,
    archived_at        TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    archived_by        VARCHAR        NOT NULL DEFAULT CURRENT_USER(),
    document_id        VARCHAR,
    contract_id        VARCHAR,
    provider           VARCHAR        NOT NULL,
    customer           VARCHAR        NOT NULL,
    order_type         VARCHAR,
    effective_date     DATE,
    term_months        INTEGER,
    ethernet_mrc       NUMBER(14,4),
    ethernet_nrc       NUMBER(14,4),
    internet_mrc       NUMBER(14,4),
    internet_nrc       NUMBER(14,4),
    total_mrc          NUMBER(14,4)   NOT NULL,
    total_nrc          NUMBER(14,4),
    currency           VARCHAR,
    status             VARCHAR        NOT NULL,
    validation_passed  BOOLEAN,
    raw_extraction     VARIANT,
    created_at         TIMESTAMP_TZ,
    updated_at         TIMESTAMP_TZ,
    updated_by         VARCHAR,
    PRIMARY KEY (so_id, version_no)
);

CREATE TABLE IF NOT EXISTS SA_ORDER_SERVICE_HISTORY (
    service_id             VARCHAR        NOT NULL,
    version_no             NUMBER(10,0)   NOT NULL,
    valid_from             TIMESTAMP_TZ   NOT NULL,
    valid_to               TIMESTAMP_TZ   NOT NULL,
    change_type            VARCHAR        NOT NULL,
    archived_at            TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    archived_by            VARCHAR        NOT NULL DEFAULT CURRENT_USER(),
    so_id                  VARCHAR        NOT NULL,
    service_sequence       INTEGER,
    service_family         VARCHAR,
    product_type           VARCHAR        NOT NULL,
    bandwidth_mbps         NUMBER(12,2),
    mrc                    NUMBER(12,4)   NOT NULL,
    nrc                    NUMBER(12,4),
    service_level          VARCHAR,
    install_lead_time_days INTEGER,
    handoff_a              VARCHAR,
    handoff_z              VARCHAR,
    ip_block               VARCHAR,
    source_page            INTEGER,
    confidence_scores      VARIANT,
    location_a_id          VARCHAR,
    location_z_id          VARCHAR,
    created_at             TIMESTAMP_TZ,
    updated_by             VARCHAR,
    PRIMARY KEY (service_id, version_no)
);

CREATE TABLE IF NOT EXISTS SA_INVOICE_CHARGE_HISTORY (
    charge_id                  VARCHAR        NOT NULL,
    version_no                 NUMBER(10,0)   NOT NULL,
    valid_from                 TIMESTAMP_TZ   NOT NULL,
    valid_to                   TIMESTAMP_TZ   NOT NULL,
    change_type                VARCHAR        NOT NULL,
    archived_at                TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    archived_by                VARCHAR        NOT NULL DEFAULT CURRENT_USER(),
    invoice_id                 VARCHAR        NOT NULL,
    line_index                 NUMBER(10,0),
    so_id                      VARCHAR,
    service_id                 VARCHAR,
    circuit_id                 VARCHAR,
    service_family             VARCHAR,
    product_type               VARCHAR,
    billing_period_start       DATE,
    billing_period_end         DATE,
    charge_type                VARCHAR,
    description                VARCHAR,
    invoiced_amount            NUMBER(12,4),
    contracted_amount          NUMBER(12,4),
    delta_pct                  NUMBER(8,4),
    match_status               VARCHAR        NOT NULL,
    invoiced_bandwidth_mbps    NUMBER(12,2),
    contracted_bandwidth_mbps  NUMBER(12,2),
    created_at                 TIMESTAMP_TZ,
    updated_at                 TIMESTAMP_TZ,
    updated_by                 VARCHAR,
    PRIMARY KEY (charge_id, version_no)
);

CREATE TABLE IF NOT EXISTS SA_SERVICE_INSTANCE_HISTORY (
    instance_id       VARCHAR        NOT NULL,
    version_no        NUMBER(10,0)   NOT NULL,
    valid_from        TIMESTAMP_TZ   NOT NULL,
    valid_to          TIMESTAMP_TZ   NOT NULL,
    change_type       VARCHAR        NOT NULL,
    archived_at       TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    archived_by       VARCHAR        NOT NULL DEFAULT CURRENT_USER(),
    circuit_id        VARCHAR        NOT NULL,
    so_id             VARCHAR,
    service_id        VARCHAR,
    status            VARCHAR        NOT NULL,
    activated_date    DATE,
    deactivated_date  DATE,
    location_a_id     VARCHAR,
    location_z_id     VARCHAR,
    created_at        TIMESTAMP_TZ,
    updated_at        TIMESTAMP_TZ,
    updated_by        VARCHAR,
    PRIMARY KEY (instance_id, version_no)
);
