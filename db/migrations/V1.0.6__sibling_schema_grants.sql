-- =============================================================================
-- V1.0.6 -- Database-role grants on sibling schemas
--
-- Reason: the three sibling schemas (VENDOR_INVENTORY, INVOICE_EXTRACT_SCHEMA,
--   USAC_RHC_SCHEMA) have their table DDL deployed via schemachange (V1.0.0
--   for the first two, V1.0.5 for USAC), but the DATABASE ROLE grants that
--   let the ETL/RO/ADMIN functional roles use these schemas were only ever
--   applied by hand in DEV. This migration deploys them via schemachange so
--   stage and prod get them too.
--
-- Design:
--   Privileges go on Database Roles (DBRs) per
--   docs/standards/snowflake_role_management_standards.md. The existing DBRs
--   TELECOM_AUDIT_DBR_RO / TELECOM_AUDIT_DBR_W / TELECOM_AUDIT_DBR_ADMIN are
--   assumed to exist (they are managed outside schemachange per V1.0.0
--   header). They are rolled up to the ETL/analyst functional roles via
--   Terraform/sysadmin.
--
-- What this deploys, per sibling schema:
--   - USAGE on the schema to RO / W / ADMIN
--   - SELECT ON ALL TABLES to RO
--   - VENDOR_INVENTORY + INVOICE_EXTRACT_SCHEMA: SELECT + INSERT + UPDATE + DELETE + TRUNCATE ON ALL TABLES to W
--   - USAC_RHC_SCHEMA: INSERT + UPDATE + DELETE + TRUNCATE ON ALL TABLES to W  (least-privilege --
--     DBR_W intentionally excludes SELECT here to match schema/010; reads flow through DBR_RO)
--   - ALL ON SCHEMA + ALL ON ALL TABLES to ADMIN
--
-- What this deliberately does NOT deploy:
--   - `ON FUTURE TABLES` grants -- require account-level MANAGE GRANTS which
--     the DDL admin role does not hold. Tracked in
--     the SECURITYADMIN setup script.
--     Every new table added to these schemas MUST have explicit grants
--     written alongside its CREATE TABLE.
--
-- Idempotency: all GRANT statements are idempotent in Snowflake, so re-runs
--   in DEV (where these were applied by hand) are no-ops and first-time
--   runs in stage/prod apply the grants.
--
-- Variables (injected by schemachange --vars):
--   {{ database }}                   TELECOM_AUDIT_DB_DEV | TELECOM_AUDIT_DB_STAGE | TELECOM_AUDIT_DB_PROD
--   {{ ddl_role }}                   TELECOM_AUDIT_DEV_ADMIN_ROLE | TELECOM_AUDIT_STAGE_ADMIN_ROLE | TELECOM_AUDIT_PROD_ADMIN_ROLE
--   {{ vendor_inventory_schema }}    VENDOR_INVENTORY
--   {{ invoice_extract_schema }}     INVOICE_EXTRACT_SCHEMA
--
-- USAC_RHC_SCHEMA is hardcoded here (matching V1.0.5). If it ever needs
-- to be parameterized, add a `usac_rhc_schema` var to schemachange
-- (.github/workflows/deploy_snowflake_schema.yml and db/schemachange.yml)
-- and swap the identifier in both V1.0.5 and here.
--
-- Roles:
--   {{ ddl_role }}   -- TELECOM_AUDIT_*_ADMIN_ROLE. Runs this migration. Must own
--                     the sibling schemas (it does -- V1.0.0 created them under
--                     this role) so it can issue GRANTs on them.
--   TELECOM_AUDIT_DBR_RO / _W / _ADMIN  -- Database Roles that RECEIVE these
--                     grants. They are rolled up to the ETL functional role
--                     (TELECOM_AUDIT_*_ETL_ROLE) via Terraform/sysadmin, so
--                     the ETL role never needs to be granted privileges
--                     directly by schemachange.
--
-- =============================================================================

USE ROLE {{ ddl_role }};
USE DATABASE {{ database }};

-- =============================================================================
-- VENDOR_INVENTORY
-- =============================================================================
GRANT USAGE ON SCHEMA {{ database }}.{{ vendor_inventory_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_RO;
GRANT USAGE ON SCHEMA {{ database }}.{{ vendor_inventory_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_W;
GRANT USAGE ON SCHEMA {{ database }}.{{ vendor_inventory_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_ADMIN;

GRANT SELECT ON ALL TABLES IN SCHEMA {{ database }}.{{ vendor_inventory_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_RO;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA {{ database }}.{{ vendor_inventory_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_W;
GRANT ALL ON SCHEMA {{ database }}.{{ vendor_inventory_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_ADMIN;
GRANT ALL ON ALL TABLES IN SCHEMA {{ database }}.{{ vendor_inventory_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_ADMIN;

-- =============================================================================
-- INVOICE_EXTRACT_SCHEMA
-- =============================================================================
GRANT USAGE ON SCHEMA {{ database }}.{{ invoice_extract_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_RO;
GRANT USAGE ON SCHEMA {{ database }}.{{ invoice_extract_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_W;
GRANT USAGE ON SCHEMA {{ database }}.{{ invoice_extract_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_ADMIN;

GRANT SELECT ON ALL TABLES IN SCHEMA {{ database }}.{{ invoice_extract_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_RO;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA {{ database }}.{{ invoice_extract_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_W;
GRANT ALL ON SCHEMA {{ database }}.{{ invoice_extract_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_ADMIN;
GRANT ALL ON ALL TABLES IN SCHEMA {{ database }}.{{ invoice_extract_schema }}
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_ADMIN;

-- =============================================================================
-- USAC_RHC_SCHEMA
--
-- Note the least-privilege split compared to VENDOR_INVENTORY / INVOICE_EXTRACT
-- above: on USAC, the DBR_W role gets DML only (no SELECT). Read access is
-- delivered exclusively via DBR_RO. This matches the intent recorded in
-- db/schema/010_usac_rhc_schema.sql: analysts / Cortex Analyst / anomaly
-- procedures read via DBR_RO; the CSV loader writes via DBR_W but is NOT
-- expected to read USAC data. If a future consumer needs W+R on USAC,
-- broaden it deliberately (with a follow-up migration) rather than silently.
-- =============================================================================
GRANT USAGE ON SCHEMA {{ database }}.USAC_RHC_SCHEMA
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_RO;
GRANT USAGE ON SCHEMA {{ database }}.USAC_RHC_SCHEMA
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_W;
GRANT USAGE ON SCHEMA {{ database }}.USAC_RHC_SCHEMA
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_ADMIN;

GRANT SELECT ON ALL TABLES IN SCHEMA {{ database }}.USAC_RHC_SCHEMA
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_RO;
GRANT INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA {{ database }}.USAC_RHC_SCHEMA
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_W;
GRANT ALL ON SCHEMA {{ database }}.USAC_RHC_SCHEMA
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_ADMIN;
GRANT ALL ON ALL TABLES IN SCHEMA {{ database }}.USAC_RHC_SCHEMA
    TO DATABASE ROLE {{ database }}.TELECOM_AUDIT_DBR_ADMIN;

