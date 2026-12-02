USE DATABASE TELECOM_AUDIT_DB_DEV;
USE SCHEMA SERVICE_AGREEMENTS;

-- MSA: terms and conditions only (SLAs, indemnity, governance).
-- The Service Order Form (SA_SERVICE_ORDER) is the sole pricing authority
-- for contracted services - rates, locations, speeds and feeds.
CREATE TABLE IF NOT EXISTS CONTRACTS (
    contract_id     VARCHAR        NOT NULL PRIMARY KEY,
    vendor_id       VARCHAR        NOT NULL,
    msa_reference   VARCHAR,
    effective_date  DATE,
    expiry_date     DATE,
    blob_path       VARCHAR,
    raw_text        VARIANT,
    status          VARCHAR        DEFAULT 'active',
    created_at      TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at      TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    -- Temporal versioning: see [snowflake/schema/006_history_tables.sql](./006_history_tables.sql).
    -- valid_from = when this version became current; valid_to = NULL until superseded.
    version_no      NUMBER(10,0)   NOT NULL DEFAULT 1,
    valid_from      TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    valid_to        TIMESTAMP_TZ,
    is_current      BOOLEAN        NOT NULL DEFAULT TRUE,
    updated_by      VARCHAR        DEFAULT CURRENT_USER()
);

-- Invoice header rows bridged from the sa-orderforms/incoming blob trigger.
-- source_event_id stores the blob name of the triggering file.
CREATE TABLE IF NOT EXISTS INVOICES_REF (
    invoice_id        VARCHAR        NOT NULL PRIMARY KEY,
    vendor_id         VARCHAR        NOT NULL,
    account_scope_key VARCHAR(256),
    invoice_date      DATE,
    period_start      DATE,
    period_end        DATE,
    blob_path         VARCHAR,
    line_items        VARIANT,
    total_amount      NUMBER(14,4),
    currency          VARCHAR        DEFAULT 'USD',
    source_event_id   VARCHAR,
    source_manifest_complete BOOLEAN,
    expected_source_count NUMBER(18,0),
    observed_source_count NUMBER(18,0),
    source_manifest_id VARCHAR(256),
    source_watermark_at TIMESTAMP_TZ,
    ingested_at       TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    version_no        NUMBER(10,0)   NOT NULL DEFAULT 1,
    valid_from        TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    valid_to          TIMESTAMP_TZ,
    is_current        BOOLEAN        NOT NULL DEFAULT TRUE,
    updated_by        VARCHAR        DEFAULT CURRENT_USER()
);

-- Canonical document registry - one row per ingested PDF.
-- extraction_status lifecycle: pending -> extracted -> validated | failed
CREATE TABLE IF NOT EXISTS SA_DOCUMENT (
    document_id        VARCHAR        NOT NULL PRIMARY KEY DEFAULT UUID_STRING(),
    document_type      VARCHAR        NOT NULL,
    provider           VARCHAR,
    customer           VARCHAR,
    stage_path         VARCHAR,
    blob_path          VARCHAR,
    source_file_name   VARCHAR,
    raw_text           VARIANT,
    extraction_status  VARCHAR        NOT NULL DEFAULT 'pending',
    validation_errors     VARIANT,
    document_hash         VARCHAR(64),
    extraction_confidence FLOAT,
    ingested_at           TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    extracted_at          TIMESTAMP_TZ,
    updated_at            TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- Service Order: the binding pricing contract for specific circuits.
-- Hierarchy: CONTRACTS (MSA) -> SA_SERVICE_ORDER -> SA_ORDER_SERVICE
-- Comparison chain: SA_INVOICE_CHARGE -> SA_ORDER_SERVICE -> SA_SERVICE_ORDER -> CONTRACTS
CREATE TABLE IF NOT EXISTS SA_SERVICE_ORDER (
    so_id              VARCHAR        NOT NULL PRIMARY KEY,
    document_id        VARCHAR        REFERENCES SA_DOCUMENT(document_id),
    contract_id        VARCHAR        REFERENCES CONTRACTS(contract_id),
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
    currency           VARCHAR        DEFAULT 'USD',
    status             VARCHAR        NOT NULL DEFAULT 'active',
    -- Validated on write: ethernet_mrc + internet_mrc = total_mrc (within $0.01)
    -- Validated on write: ethernet_nrc + internet_nrc = total_nrc (within $0.01)
    validation_passed  BOOLEAN        NOT NULL DEFAULT FALSE,
    raw_extraction     VARIANT,
    created_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at         TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    version_no         NUMBER(10,0)   NOT NULL DEFAULT 1,
    valid_from         TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    valid_to           TIMESTAMP_TZ,
    is_current         BOOLEAN        NOT NULL DEFAULT TRUE,
    updated_by         VARCHAR        DEFAULT CURRENT_USER()
);

-- Endpoint address for service A/Z ends. Deduplicated by raw_address on insert.
CREATE TABLE IF NOT EXISTS SA_LOCATION (
    location_id    VARCHAR        NOT NULL PRIMARY KEY DEFAULT UUID_STRING(),
    raw_address    VARCHAR        NOT NULL,
    street         VARCHAR,
    city           VARCHAR,
    state          VARCHAR,
    zip            VARCHAR,
    floor                  VARCHAR,
    building_name          VARCHAR,
    normalized_address_key VARCHAR(512),
    latitude               FLOAT,
    longitude              FLOAT,
    created_at             TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- Individual service line items within an SO.
-- Required: so_id, product_type, mrc, location_a_id.
-- Ethernet services require location_z_id; Internet may have null location_z_id.
-- confidence_scores: JSON object of per-field extraction confidence 0.0-1.0.
CREATE TABLE IF NOT EXISTS SA_ORDER_SERVICE (
    service_id             VARCHAR        NOT NULL PRIMARY KEY DEFAULT UUID_STRING(),
    so_id                  VARCHAR        NOT NULL REFERENCES SA_SERVICE_ORDER(so_id),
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
    extraction_confidence  FLOAT,
    location_a_id          VARCHAR        NOT NULL REFERENCES SA_LOCATION(location_id),
    location_z_id          VARCHAR        REFERENCES SA_LOCATION(location_id),
    created_at             TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    version_no             NUMBER(10,0)   NOT NULL DEFAULT 1,
    valid_from             TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    valid_to               TIMESTAMP_TZ,
    is_current             BOOLEAN        NOT NULL DEFAULT TRUE,
    updated_by             VARCHAR        DEFAULT CURRENT_USER()
);

-- Granular invoice line item matched to an SO service.
-- match_status: 'matched' | 'unmatched' | 'partial'
-- charge_type:  'MRC' | 'NRC' | 'usage' | 'adjustment'
CREATE TABLE IF NOT EXISTS SA_INVOICE_CHARGE (
    charge_id                  VARCHAR        NOT NULL PRIMARY KEY DEFAULT UUID_STRING(),
    invoice_id                 VARCHAR        NOT NULL REFERENCES INVOICES_REF(invoice_id),
    line_index                 NUMBER(10,0),
    so_id                      VARCHAR        REFERENCES SA_SERVICE_ORDER(so_id),
    service_id                 VARCHAR        REFERENCES SA_ORDER_SERVICE(service_id),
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
    match_status               VARCHAR        NOT NULL DEFAULT 'unmatched',
    match_confidence           FLOAT,
    raw_record                 VARIANT,
    invoiced_bandwidth_mbps    NUMBER(12,2),
    contracted_bandwidth_mbps  NUMBER(12,2),
    ship_to_location           VARCHAR,
    created_at                 TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at                 TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    version_no                 NUMBER(10,0)   NOT NULL DEFAULT 1,
    valid_from                 TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    valid_to                   TIMESTAMP_TZ,
    is_current                 BOOLEAN        NOT NULL DEFAULT TRUE,
    updated_by                 VARCHAR        DEFAULT CURRENT_USER()
);

-- Circuit/service inventory linking physical circuits to SOs and service lines.
CREATE TABLE IF NOT EXISTS SA_SERVICE_INSTANCE (
    instance_id       VARCHAR        NOT NULL PRIMARY KEY DEFAULT UUID_STRING(),
    circuit_id        VARCHAR        NOT NULL,
    so_id             VARCHAR        REFERENCES SA_SERVICE_ORDER(so_id),
    service_id        VARCHAR        REFERENCES SA_ORDER_SERVICE(service_id),
    status            VARCHAR        NOT NULL DEFAULT 'active',
    match_confidence  FLOAT,
    activated_date    DATE,
    deactivated_date  DATE,
    location_a_id     VARCHAR        REFERENCES SA_LOCATION(location_id),
    location_z_id     VARCHAR        REFERENCES SA_LOCATION(location_id),
    created_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    version_no        NUMBER(10,0)   NOT NULL DEFAULT 1,
    valid_from        TIMESTAMP_TZ   NOT NULL DEFAULT CURRENT_TIMESTAMP(),
    valid_to          TIMESTAMP_TZ,
    is_current        BOOLEAN        NOT NULL DEFAULT TRUE,
    updated_by        VARCHAR        DEFAULT CURRENT_USER()
);

-- Detected billing anomaly.
-- anomaly_type values: PRICE_VARIANCE, UNAUTHORIZED_NRC, DUPLICATE_BILLING,
--   duplicate_circuit_on_invoice,
--   MISSING_BILLING, PHANTOM_BILLING, BANDWIDTH_MISMATCH, SLA_MISMATCH,
--   INVENTORY_DRIFT, CONTRACT_EXPIRATION, ORPHAN_CIRCUIT
-- detection_method: 'rule' | 'llm'
-- Duplicate-circuit idempotency: sp_detect_anomalies merges exact new-type rows
--   on invoice_id, anomaly_type, detection_method, and nullable-safe charge_id,
--   preserving anomaly_id and operator status.
--   Historical DUPLICATE_BILLING rows are retained separately because their
--   old occurrence order cannot be reconstructed safely.
--   Both duplicate-circuit types are excluded from replay refresh purges.
CREATE TABLE IF NOT EXISTS ANOMALIES (
    anomaly_id                  VARCHAR        NOT NULL DEFAULT UUID_STRING() PRIMARY KEY,
    invoice_id                  VARCHAR        NOT NULL REFERENCES INVOICES_REF(invoice_id),
    so_id                       VARCHAR        REFERENCES SA_SERVICE_ORDER(so_id),
    contract_id                 VARCHAR        REFERENCES CONTRACTS(contract_id),
    charge_id                   VARCHAR        REFERENCES SA_INVOICE_CHARGE(charge_id),
    circuit_id                  VARCHAR,
    service_instance_id         VARCHAR        REFERENCES SA_SERVICE_INSTANCE(instance_id),
    anomaly_type                VARCHAR        NOT NULL,
    severity                    VARCHAR        NOT NULL,
    description                 VARCHAR,
    invoice_amount              NUMBER(12,4),
    expected_amount             NUMBER(12,4),
    delta_pct                   NUMBER(8,4),
    detection_method            VARCHAR        NOT NULL,
    cortex_reasoning            VARIANT,
    prompt_version              VARCHAR(32),
    prompt_hash                 VARCHAR(64),
    model_id                    VARCHAR(64),
    billing_direction           VARCHAR(16),
    status                      VARCHAR        NOT NULL DEFAULT 'open',
    event_hub_sequence_number   BIGINT,
    detected_at                 TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at                  TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- Configurable anomaly & governance thresholds (ADR-003).
CREATE TABLE IF NOT EXISTS SA_RULE_CONFIG (
    config_key    VARCHAR(128)   NOT NULL PRIMARY KEY,
    config_value  VARCHAR(256)   NOT NULL,
    value_type    VARCHAR(32)    NOT NULL,
    description   VARCHAR(1000),
    updated_at    TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_by    VARCHAR        DEFAULT CURRENT_USER()
);

-- Structured data quality quarantine & review exception log (ADR-001).
CREATE TABLE IF NOT EXISTS DATA_QUALITY_EXCEPTION (
    exception_id      VARCHAR        NOT NULL PRIMARY KEY DEFAULT UUID_STRING(),
    source_table      VARCHAR(128)   NOT NULL,
    source_record_id  VARCHAR(256)   NOT NULL,
    rule_code         VARCHAR(64)    NOT NULL,
    severity          VARCHAR(16)    NOT NULL,
    field_name        VARCHAR(128),
    message           VARCHAR(2000)  NOT NULL,
    status            VARCHAR(32)    NOT NULL DEFAULT 'open',
    owner             VARCHAR(128),
    created_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    resolved_at       TIMESTAMP_TZ,
    updated_at        TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);

-- Observed network QoE & utilization summaries from healthcare-network-qoe (ADR-005).
CREATE TABLE IF NOT EXISTS SA_TELEMETRY_OBSERVATION (
    observation_id         VARCHAR        NOT NULL PRIMARY KEY DEFAULT UUID_STRING(),
    circuit_id             VARCHAR(256)   NOT NULL,
    normalized_circuit_id  VARCHAR(256)   NOT NULL,
    site_code              VARCHAR(64),
    window_start           TIMESTAMP_TZ   NOT NULL,
    window_end             TIMESTAMP_TZ   NOT NULL,
    avg_utilization_pct    NUMBER(6,2),
    active_days_30d        INTEGER,
    mean_qoe_score         NUMBER(5,2),
    availability_pct       NUMBER(6,3),
    last_seen_at           TIMESTAMP_TZ,
    source_system          VARCHAR(64)    DEFAULT 'healthcare_network_qoe',
    ingested_at            TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP(),
    updated_at             TIMESTAMP_TZ   DEFAULT CURRENT_TIMESTAMP()
);
