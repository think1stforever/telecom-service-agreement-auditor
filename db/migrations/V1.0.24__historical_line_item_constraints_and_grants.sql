-- Correct the deployed historical run constraint and grant the runtime read path.
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

ALTER TABLE SA_HIST_RUN DROP CONSTRAINT UQ_SA_HIST_RUN_SCOPE;

GRANT SELECT ON VIEW SA_HIST_FINDING_PUBLIC TO ROLE {{ etl_role }};

SHOW GRANTS ON VIEW SA_HIST_FINDING_PUBLIC;
