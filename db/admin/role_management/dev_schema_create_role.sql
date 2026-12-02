-- =============================================================================
-- TELECOM_AUDIT_DB_DEV: schema-create database role
--
-- Adds a new composable Database Role (DBR) that holds the CREATE SCHEMA
-- privilege at the database level for TELECOM_AUDIT_DB_DEV, then rolls it up
-- into the existing ADMIN DBR so the existing ADMIN_TELECOM_AUDIT_DB_DEV
-- functional role inherits the capability.
--
-- Compliant with: docs/standards/snowflake_role_management_standards.md
--
-- Hierarchy after this script runs (DEV only):
--   ADMIN_TELECOM_AUDIT_DB_DEV (FR)
--     -> TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_ADMIN (DBR)
--          -> TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_W (existing)
--          -> TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_RO (existing)
--          -> TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_SCHEMA_CREATE (new)
--               -> CREATE SCHEMA ON DATABASE TELECOM_AUDIT_DB_DEV
--
-- Privilege boundary: this DBR holds CREATE SCHEMA + USAGE on the database
-- only (USAGE is required so members can resolve the database when issuing
-- CREATE SCHEMA). It does not grant OWNERSHIP or any data-plane access. Users
-- acquire those via the existing RO/W DBRs in the standard chain. This keeps the
-- new DBR composable and least-privilege per the standards section 4.
--
-- Idempotent: every statement uses IF NOT EXISTS or is a re-grant safe to
-- run repeatedly.
--
-- Executor role: ADMIN_TELECOM_AUDIT_DB_DEV (the FR that owns the DEV
-- database). The STAGE sysadmin plan uses SYSADMIN because that runbook
-- is for the central SYSADMIN team; for in-DEV self-service changes the
-- app-team's own admin FR is the right scope and what's actually
-- assigned to team members. Note: the DBR created here is therefore owned
-- by ADMIN_TELECOM_AUDIT_DB_DEV, while the original RO/W/ADMIN DBRs are
-- owned by SYSADMIN. Document the ownership difference if it matters for
-- your audit posture; in practice it's irrelevant for grant resolution.
--
-- Prerequisites (must already exist; from STAGE sysadmin plan replicated
-- into DEV):
--   - DATABASE TELECOM_AUDIT_DB_DEV
--   - DATABASE ROLE TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_ADMIN
--   - ROLE ADMIN_TELECOM_AUDIT_DB_DEV (the FR; granted to current user)
--
-- Applied: 2026-06-10 via Python connector under the ADMIN_TELECOM_AUDIT_DB_DEV
--   role. The OWNER of the new DBR is ADMIN_TELECOM_AUDIT_DB_DEV.
--
-- =============================================================================

USE ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
USE DATABASE TELECOM_AUDIT_DB_DEV;

-- 1. Create the new DBR. IF NOT EXISTS makes this safe to re-run.
CREATE DATABASE ROLE IF NOT EXISTS
  TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_SCHEMA_CREATE;

-- 2. Grant CREATE SCHEMA on the database to the new DBR.
GRANT CREATE SCHEMA ON DATABASE TELECOM_AUDIT_DB_DEV
  TO DATABASE ROLE TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_SCHEMA_CREATE;

-- 3. USAGE on the database (so members can resolve the database
--    when issuing CREATE SCHEMA). USAGE is also held by ADMIN today;
--    granting it here makes the new DBR self-sufficient if it is ever
--    rolled up into a different parent.
GRANT USAGE ON DATABASE TELECOM_AUDIT_DB_DEV
  TO DATABASE ROLE TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_SCHEMA_CREATE;

-- 4. Roll up: include the new DBR inside the existing ADMIN DBR. This
--    keeps the standard chain (ADMIN > W > RO) and adds SCHEMA_CREATE
--    as a sibling capability under ADMIN. Users with ADMIN_TELECOM_AUDIT_DB_DEV
--    (the FR) inherit CREATE SCHEMA without any FR change.
GRANT DATABASE ROLE TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_SCHEMA_CREATE
  TO DATABASE ROLE TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_ADMIN;

-- =============================================================================
-- Verification (read-only - paste these to confirm the apply succeeded)
-- =============================================================================

-- Should now list 4 DBRs (was 3): ADMIN, W, RO, SCHEMA_CREATE
SHOW DATABASE ROLES IN DATABASE TELECOM_AUDIT_DB_DEV;

-- Confirm the new DBR has CREATE SCHEMA + USAGE:
SHOW GRANTS TO DATABASE ROLE TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_SCHEMA_CREATE;

-- Confirm SCHEMA_CREATE is rolled up under ADMIN:
SHOW GRANTS TO DATABASE ROLE TELECOM_AUDIT_DB_DEV.TELECOM_AUDIT_DBR_ADMIN;

-- End-to-end check (should return rows when run as a member of
-- ADMIN_TELECOM_AUDIT_DB_DEV - i.e. an admin can see the inherited grant):
SHOW GRANTS ON DATABASE TELECOM_AUDIT_DB_DEV;
