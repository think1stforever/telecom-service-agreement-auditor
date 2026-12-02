USE DATABASE TELECOM_AUDIT_DB_DEV;
USE SCHEMA SERVICE_AGREEMENTS;

-- AUTO_INGEST=FALSE: handler calls ALTER PIPE ... REFRESH after each PUT.
CREATE PIPE IF NOT EXISTS TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_CONTRACT_PIPE
    AUTO_INGEST = FALSE
AS
COPY INTO TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.CONTRACTS (contract_id, vendor_id, blob_path, raw_text)
FROM (
    SELECT
        $1:contract_id::VARCHAR,
        $1:vendor_id::VARCHAR,
        $1:blob_path::VARCHAR,
        $1
    FROM @TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_CONTRACT_STAGE
)
FILE_FORMAT = (TYPE = 'JSON');

CREATE PIPE IF NOT EXISTS TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_DOCUMENT_PIPE
    AUTO_INGEST = FALSE
AS
COPY INTO TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_DOCUMENT
    (document_id, document_type, provider, blob_path, source_file_name, raw_text)
FROM (
    SELECT
        $1:document_id::VARCHAR,
        $1:document_type::VARCHAR,
        $1:provider::VARCHAR,
        $1:blob_path::VARCHAR,
        $1:source_file_name::VARCHAR,
        $1
    FROM @TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_DOCUMENT_STAGE
)
FILE_FORMAT = (TYPE = 'JSON');

CREATE PIPE IF NOT EXISTS TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_SERVICE_ORDER_PIPE
    AUTO_INGEST = FALSE
AS
COPY INTO TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_SERVICE_ORDER
    (so_id, document_id, contract_id, provider, customer, order_type,
     effective_date, term_months, total_mrc, total_nrc, raw_extraction)
FROM (
    SELECT
        $1:so_id::VARCHAR,
        $1:document_id::VARCHAR,
        $1:contract_id::VARCHAR,
        $1:provider::VARCHAR,
        $1:customer::VARCHAR,
        $1:order_type::VARCHAR,
        $1:effective_date::DATE,
        $1:term_months::INTEGER,
        $1:total_mrc::NUMBER(14,4),
        $1:total_nrc::NUMBER(14,4),
        $1
    FROM @TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_SERVICE_ORDER_STAGE
)
FILE_FORMAT = (TYPE = 'JSON');
