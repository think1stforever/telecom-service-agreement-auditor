-- =============================================================================
-- V1.0.0 - Initial SA schema and tables
-- Migrated from: 001_database_and_schema.sql, 003_tables.sql
-- (Roles and grants are managed outside schemachange via Terraform/sysadmin.)
-- Variables (injected by schemachange --vars):
--   {{ database }}               TELECOM_AUDIT_DB_DEV | TELECOM_AUDIT_DB_STAGE | TELECOM_AUDIT_DB_PROD
--   {{ schema }}                 SERVICE_AGREEMENTS
--   {{ vendor_inventory_schema}} VENDOR_INVENTORY
--   {{ invoice_extract_schema }} INVOICE_EXTRACT_SCHEMA
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS {{ database }}.{{ schema }};
CREATE SCHEMA IF NOT EXISTS {{ database }}.{{ vendor_inventory_schema }};
CREATE SCHEMA IF NOT EXISTS {{ database }}.{{ invoice_extract_schema }};

USE SCHEMA {{ database }}.{{ schema }};

-- Core SA tables
CREATE TABLE IF NOT EXISTS CONTRACTS (
    contract_id        VARCHAR        NOT NULL PRIMARY KEY,
    vendor_id          VARCHAR        NOT NULL,
    vendor_name        VARCHAR,
    effective_date     DATE,
    expiry_date        DATE,
    blob_path          VARCHAR,
    document_id        VARCHAR,
    created_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS SA_DOCUMENT (
    document_id        VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    contract_id        VARCHAR        REFERENCES CONTRACTS(contract_id),
    vendor_name        VARCHAR,
    blob_path          VARCHAR,
    document_type      VARCHAR,
    ingested_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS INVOICES_REF (
    invoice_id         VARCHAR        NOT NULL PRIMARY KEY,
    vendor_id          VARCHAR        NOT NULL,
    period_start       DATE,
    period_end         DATE,
    line_items         VARIANT,
    total_amount       NUMBER(12,4),
    currency           VARCHAR        DEFAULT 'USD',
    source_event_id    VARCHAR,
    blob_path          VARCHAR,
    ingested_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS SA_SERVICE_ORDER (
    so_id              VARCHAR        NOT NULL PRIMARY KEY,
    document_id        VARCHAR,
    contract_id        VARCHAR        REFERENCES CONTRACTS(contract_id),
    provider           VARCHAR        NOT NULL,
    customer           VARCHAR        NOT NULL,
    order_type         VARCHAR        DEFAULT 'New',
    effective_date     DATE,
    term_months        INTEGER,
    ethernet_mrc       NUMBER(12,4),
    ethernet_nrc       NUMBER(12,4),
    internet_mrc       NUMBER(12,4),
    internet_nrc       NUMBER(12,4),
    total_mrc          NUMBER(12,4),
    total_nrc          NUMBER(12,4),
    currency           VARCHAR        DEFAULT 'USD',
    status             VARCHAR        DEFAULT 'active',
    validation_passed  BOOLEAN,
    raw_extraction     VARIANT,
    created_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS SA_LOCATION (
    location_id        VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    raw_address        VARCHAR        NOT NULL UNIQUE,
    street             VARCHAR,
    city               VARCHAR,
    state              VARCHAR,
    zip                VARCHAR,
    floor              VARCHAR,
    building_name      VARCHAR,
    created_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS SA_ORDER_SERVICE (
    service_id         VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    so_id              VARCHAR        NOT NULL REFERENCES SA_SERVICE_ORDER(so_id),
    service_sequence   INTEGER,
    service_family     VARCHAR,
    product_type       VARCHAR,
    bandwidth_mbps     NUMBER(12,2),
    mrc                NUMBER(12,4),
    nrc                NUMBER(12,4),
    service_level      VARCHAR,
    handoff_a          VARCHAR,
    handoff_z          VARCHAR,
    ip_block           VARCHAR,
    confidence_scores  VARIANT,
    location_a_id      VARCHAR        REFERENCES SA_LOCATION(location_id),
    location_z_id      VARCHAR        REFERENCES SA_LOCATION(location_id),
    created_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS SA_SERVICE_INSTANCE (
    instance_id        VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    so_id              VARCHAR        REFERENCES SA_SERVICE_ORDER(so_id),
    circuit_id         VARCHAR,
    vendor_service_id  VARCHAR,
    status             VARCHAR,
    created_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS SA_INVOICE_CHARGE (
    charge_id          VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    invoice_id         VARCHAR        REFERENCES INVOICES_REF(invoice_id),
    circuit_id         VARCHAR,
    charge_amount      NUMBER(12,4),
    charge_type        VARCHAR,
    description        VARCHAR,
    ingested_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS ANOMALIES (
    anomaly_id                  VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    invoice_id                  VARCHAR        NOT NULL REFERENCES INVOICES_REF(invoice_id),
    so_id                       VARCHAR        REFERENCES SA_SERVICE_ORDER(so_id),
    contract_id                 VARCHAR        REFERENCES CONTRACTS(contract_id),
    charge_id                   VARCHAR        REFERENCES SA_INVOICE_CHARGE(charge_id),
    service_instance_id         VARCHAR        REFERENCES SA_SERVICE_INSTANCE(instance_id),
    anomaly_type                VARCHAR        NOT NULL,
    severity                    VARCHAR        NOT NULL,
    description                 VARCHAR,
    invoice_amount              NUMBER(12,4),
    expected_amount             NUMBER(12,4),
    delta_pct                   NUMBER(8,4),
    detection_method            VARCHAR        NOT NULL,
    cortex_reasoning            VARIANT,
    status                      VARCHAR        NOT NULL DEFAULT 'open',
    event_hub_sequence_number   BIGINT,
    detected_at                 TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at                  TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- Vendor inventory tables
USE SCHEMA {{ database }}.{{ vendor_inventory_schema }};

CREATE TABLE IF NOT EXISTS SERVICE_INVENTORY (
    CIRCUIT_ID              VARCHAR(100)    NOT NULL,
    SNAPSHOT_DATE           DATE            NOT NULL,
    SERVICE_NUMBER          VARCHAR(50),
    STATUS                  VARCHAR(30),
    SERVICE_SUMMARY         VARCHAR(2000),
    SERVICE_TYPE            VARCHAR(100),
    SERVICE_CATEGORY        VARCHAR(100),
    SERVICE_SPEED           VARCHAR(50),
    SERVICE_SPEED_MBPS      NUMBER(12,2),
    MRC                     NUMBER(12,2),
    A_LOCATION_ADDRESS      VARCHAR(500),
    HANDOFF_A               VARCHAR(200),
    HANDOFF_Z               VARCHAR(200),
    IP_BLOCK                VARCHAR(100),
    AB_NUMBER               VARCHAR(100),
    MSA_NUMBER              VARCHAR(100),
    CONTRACT                VARCHAR(500),
    INSTALL_DATE            DATE,
    VENDOR                  VARCHAR(100),
    RECORD_SOURCE           VARCHAR(200),
    LOAD_TIMESTAMP          TIMESTAMP_NTZ   DEFAULT CURRENT_TIMESTAMP(),
    CONSTRAINT PK_SERVICE_INVENTORY PRIMARY KEY (CIRCUIT_ID, SNAPSHOT_DATE)
);

CREATE TABLE IF NOT EXISTS {{ database }}.{{ vendor_inventory_schema }}.SOF_CIRCUIT_INVENTORY_XREF (
    INVENTORY_SERVICE_ID    VARCHAR(100)    NOT NULL,
    SO_NUMBER               VARCHAR(100),
    CIRCUIT_SLOT            INTEGER,
    LOCATION_ID             VARCHAR(100),
    INV_STATUS              VARCHAR(30),
    INV_SERVICE_TYPE        VARCHAR(100),
    MATCH_METHOD            VARCHAR(50),
    MATCH_CONFIDENCE        VARCHAR(20),
    MATCH_CANDIDATE_COUNT   INTEGER,
    RESOLUTION_NOTE         VARCHAR(500),
    LOAD_TIMESTAMP          TIMESTAMP_NTZ   DEFAULT CURRENT_TIMESTAMP(),
    CONSTRAINT PK_SOF_CIRCUIT_XREF PRIMARY KEY (INVENTORY_SERVICE_ID)
);

-- Invoice extract schema tables
USE SCHEMA {{ database }}.{{ invoice_extract_schema }};

CREATE TABLE IF NOT EXISTS LLM_INVOICE_EXTRACT (
    invoice_extract_id      VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    vendor_name             VARCHAR        NOT NULL,
    invoice_id              VARCHAR        NOT NULL,
    pdf_file_url            VARCHAR,
    extracted_at            TIMESTAMP_TZ,
    extraction_method       VARCHAR,
    model_deployment        VARCHAR,
    prompt_version          VARCHAR,
    service_category        VARCHAR,
    invoice_number          VARCHAR,
    invoice_date            DATE,
    due_date                DATE,
    po_number               VARCHAR,
    account_number          VARCHAR,
    billing_period_start    DATE,
    billing_period_end      DATE,
    subtotal                NUMBER(14,4),
    tax_amount              NUMBER(14,4),
    total_amount            NUMBER(14,4),
    amount_due              NUMBER(14,4),
    currency                VARCHAR,
    payment_currency        VARCHAR,
    previous_balance        NUMBER(14,4),
    payments_received       NUMBER(14,4),
    adjustments             NUMBER(14,4),
    vendor_identification   VARIANT,
    payment_info            VARIANT,
    warnings                VARIANT,
    confidence_scores       VARIANT,
    notes                   VARCHAR,
    page_count              INTEGER,
    tokens_in               INTEGER,
    tokens_out              INTEGER,
    latency_ms              INTEGER,
    raw_json                VARIANT,
    ingested_at             TIMESTAMP_NTZ  DEFAULT CURRENT_TIMESTAMP(),
    updated_at              TIMESTAMP_NTZ  DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS LLM_INVOICE_LINE (
    line_id                VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    invoice_extract_id     VARCHAR        NOT NULL REFERENCES LLM_INVOICE_EXTRACT(invoice_extract_id),
    line_seq               INTEGER        NOT NULL,
    description            VARCHAR,
    quantity               NUMBER(12,3),
    unit_price             NUMBER(12,4),
    amount                 NUMBER(12,4),
    service_category       VARCHAR,
    service_id             VARCHAR,
    tax_amount             NUMBER(12,4),
    ship_to_location       VARCHAR,
    source_table_index     INTEGER,
    source_row_index       INTEGER,
    raw_record             VARIANT,
    ingested_at            TIMESTAMP_NTZ  DEFAULT CURRENT_TIMESTAMP()
);

ALTER TABLE LLM_INVOICE_LINE CLUSTER BY (service_id);

