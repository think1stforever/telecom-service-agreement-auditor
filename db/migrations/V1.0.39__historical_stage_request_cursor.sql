-- V1.0.39: persist a pair-level continuation cursor for bounded historical staging.
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

ALTER TABLE SA_HIST_STAGE_REQUEST
    ADD COLUMN IF NOT EXISTS NEXT_PERIOD_PAIR_ID VARCHAR(128);
