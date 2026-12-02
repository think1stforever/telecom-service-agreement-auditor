-- =============================================================================
-- V1.0.12 -- Resume anomaly task after LLM stream/procedure redeploys
--
-- V1.0.9 recreates INVOICES_REF_ANOMALY_TASK with LLM stream predicates.
-- V1.0.10 and V1.0.11 redeploy the compare/detect procedures it calls.
-- Resume only after all three changes are in place so a task run cannot process
-- LLM invoice stream rows with stale procedure bodies during deployment.
-- =============================================================================

USE ROLE {{ ddl_role }};
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

GRANT OPERATE ON TASK INVOICES_REF_ANOMALY_TASK TO ROLE {{ etl_role }};

ALTER TASK INVOICES_REF_ANOMALY_TASK RESUME;

