-- V1.0.45: allow persisted historical source lines to retain all identity-method candidates.
USE DATABASE {{ database }};
USE SCHEMA {{ schema }};

ALTER TABLE SA_HIST_SOURCE_LINE
    ALTER COLUMN NORMALIZED_IDENTITY_METHOD SET DATA TYPE VARCHAR(512);
