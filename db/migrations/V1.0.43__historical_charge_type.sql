-- V1.0.43: preserve MRC/NRC/adjustment classification in historical source lines.
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

ALTER TABLE SA_HIST_SOURCE_LINE
    ADD COLUMN IF NOT EXISTS CHARGE_TYPE VARCHAR;
