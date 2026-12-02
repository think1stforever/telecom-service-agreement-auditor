-- =============================================================================
-- V1.0.3 -- Resume INVOICES_REF_ANOMALY_TASK (owned and resumed by DDL admin)
--
-- Design: the DDL admin role ({{ ddl_role }}) that created the task in V1.0.2
--   keeps ownership and resumes it here. OPERATE is (re)granted to the ETL role
--   ({{ etl_role }}) so the function app can suspend/resume the task independently
--   of schemachange. Both statements are idempotent: GRANT OPERATE is a no-op when
--   already present, and RESUME on a running task is a no-op.
--
--   The task is intentionally NOT transferred to the ETL role: that role has no
--   EXECUTE TASK privilege and could never resume a task it owned.
--
-- PREREQUISITE (every environment): ALTER TASK ... RESUME requires the task owner
--   role ({{ ddl_role }}) to hold EXECUTE TASK ON ACCOUNT. This grant must be in
--   place in each environment before this migration runs:
--       GRANT EXECUTE TASK ON ACCOUNT TO ROLE {{ ddl_role }};
--   Without it, RESUME fails with error 091089.
--
-- =============================================================================

USE ROLE {{ ddl_role }};
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

-- Ensure the function app (ETL role) can operate the task; no-op if already granted.
GRANT OPERATE ON TASK INVOICES_REF_ANOMALY_TASK TO ROLE {{ etl_role }};

-- Resume the task. The DDL admin role owns it and holds EXECUTE TASK ON ACCOUNT
-- (see prerequisite above). No-op if the task is already running.
ALTER TASK INVOICES_REF_ANOMALY_TASK RESUME;
