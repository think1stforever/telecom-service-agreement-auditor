-- =============================================================================
-- Deploy Streamlit Anomaly Dashboard
--
-- Uploads the app from @STREAMLIT_STAGE and creates the Streamlit object.
-- Executor role: TELECOM_AUDIT_ADMIN_ROLE
-- =============================================================================

USE ROLE TELECOM_AUDIT_ADMIN_ROLE;
USE WAREHOUSE TELECOM_AUDIT_WH_XS;
USE DATABASE TELECOM_AUDIT_DB_DEV;
USE SCHEMA SERVICE_AGREEMENTS;

CREATE STAGE IF NOT EXISTS STREAMLIT_STAGE
  DIRECTORY = (ENABLE = TRUE)
  COMMENT = 'Stage for Streamlit app files';

-- Upload files (run from local machine):
--   PUT 'file:///<path>/streamlit_app.py' @STREAMLIT_STAGE/ AUTO_COMPRESS=FALSE OVERWRITE=TRUE;
--   PUT 'file:///<path>/environment.yml'  @STREAMLIT_STAGE/ AUTO_COMPRESS=FALSE OVERWRITE=TRUE;

CREATE OR REPLACE STREAMLIT ANOMALY_DASHBOARD
  ROOT_LOCATION = '@TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.STREAMLIT_STAGE'
  MAIN_FILE = 'streamlit_app.py'
  QUERY_WAREHOUSE = 'TELECOM_AUDIT_WH_XS'
  COMMENT = 'Service Agreement Anomaly Dashboard - Apex Fiber billing anomaly detection'
  TITLE = 'Service Agreement Anomaly Dashboard';

-- Grants
USE ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
GRANT USAGE ON STREAMLIT ANOMALY_DASHBOARD TO DATABASE ROLE TELECOM_AUDIT_DBR_ADMIN;
GRANT USAGE ON STREAMLIT ANOMALY_DASHBOARD TO DATABASE ROLE TELECOM_AUDIT_DBR_W;
GRANT USAGE ON STREAMLIT ANOMALY_DASHBOARD TO DATABASE ROLE TELECOM_AUDIT_DBR_RO;
