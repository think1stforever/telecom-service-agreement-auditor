# Enterprise Data Warehouse — Snowflake Role Management Standards

> **Source:** Enterprise Data Warehouse standards repository, captured here on 2026-06-10 for in-repo reference and pattern alignment.
> **Owner:** IDE / Data Platform team
> **Last Updated (upstream):** June 10, 2026
> **Status:** Active

This document is the canonical reference for how Snowflake roles are organized in `TELECOM_AUDIT_DB_*`. Any new role-management work in this repo must follow this hierarchy. Drift from these standards is not acceptable as a steady-state design.

---

## Summary

- Access must flow through the standard hierarchy: **User (optional: -> AD Security Group) -> Functional Role (FR) -> Database Role (DBR) -> Object Privileges**.
- **Functional Roles** are the identity layer. They represent a team, job function, or access persona and are assigned to users through AD group onboarding.
- **Database Roles** are the permission layer. They hold the actual grants inside a database and are the only place object privileges should be managed.
- Do **not** grant data access directly to individual users or directly to functional roles.

---

## Role Hierarchy

This standard separates identity management from privilege management.

### Standard Flow

```text
User
  -> AD Security Group
    -> Functional Role (FR)
      -> Database Role (DBR)
        -> Database / Schema / Object Privileges
```

---

## Management Standards

### 1. Use Functional Roles for identity only

Functional Roles are account-level roles used to represent who a user is in the platform.

- FRs should map cleanly to a team or access pattern.
- FR membership should come from AD group onboarding through IAM / SailPoint.
- FRs should stay thin and should not accumulate direct object grants.

### 2. Use Database Roles for permissions

Database Roles are database-scoped and must contain the actual Snowflake privileges.

- Grant object privileges to DBRs.
- Grant DBRs to FRs.
- Keep DBRs aligned to a clear permission boundary such as `RO`, `W`, `REPORTING_RO`, or pipeline-specific access.

### 3. Never grant directly to users

Direct grants to users break auditability and create drift.

- No direct object grants to individual users.
- No direct long-term grants to service accounts outside the approved role model.
- Any exception should be temporary, documented, and removed after remediation.

### 4. Prefer least privilege and composable roles

Access should be assembled from small, understandable DBRs rather than broad custom grants.

- Separate read, write, reporting, and operational access where practical.
- Avoid overlapping DBRs when one standard DBR already covers the need.
- Review existing DBRs before creating new ones.

### 5. Keep naming and scope consistent

- Follow the established Snowflake naming conventions for FRs and DBRs.
- Keep DBRs environment-appropriate and database-specific.
- When possible, use one DBR pattern consistently across `DEV`, `STAGE`, and `PROD`.

---

## Approved Administration Pattern

When onboarding or changing access, use this order:

1. Create or identify the correct Functional Role.
2. Create or identify the required Database Role.
3. Apply object privileges to the DBR.
4. Grant the DBR to the FR.
5. Validate effective access through role-grant review.

**Preferred SQL pattern (DBR → FR roll-up):**

```sql
GRANT DATABASE ROLE <database>.<DBR_name> TO ROLE <FR_name>;
```

**Composable DBR roll-up (smaller DBR contained by a larger DBR):**

```sql
GRANT DATABASE ROLE <database>.<DBR_smaller> TO DATABASE ROLE <database>.<DBR_larger>;
```

---

## Anti-Patterns

The following patterns are not acceptable as a steady-state design:

- Granting `SELECT`, `USAGE`, or DML privileges directly to a user.
- Granting object privileges directly to an FR instead of a DBR.
- Creating one-off custom roles when an existing FR + DBR combination already fits.
- Letting access drift across environments with inconsistent role naming or grant models.

---

## How this repo applies the standard

| Layer | Where it lives in this repo |
|-------|------------------------------|
| Database creation + base DBRs (`DBR_RO`, `DBR_W`, `DBR_ADMIN`) per env | The `SECURITYADMIN` role-provisioning script |
| FR ↔ DBR roll-ups (`RO_/W_/ADMIN_TELECOM_AUDIT_DB_<env>` ← DBRs) | Same plan, Step 1 |
| Future grants on schema-scoped objects | Same plan, Step 2 |
| Repo-internal `TELECOM_AUDIT_DB_DEV` / `SERVICE_AGREEMENTS` grants | [`db/schema/005_roles_and_grants.sql`](../../db/schema/005_roles_and_grants.sql) |
| Per-purpose composable DBRs (e.g. `DBR_SCHEMA_CREATE`) | [`db/admin/role_management/`](../../db/admin/role_management/) |

When proposing a new role-related change, walk this table top-to-bottom and pick the lowest layer that already covers the need before adding a new file.

---

## Related Documentation

These companion templates reflect the Enterprise Data Warehouse naming conventions; replace with local paths if additional governance docs are added later.

| Document | Description |
| -------- | ----------- |
| Enterprise Data Warehouse — Snowflake Standards (`snowflake_conventions.md`) | Core database, schema, and object naming standards |
| AD Group Onboarding (`process/snowflake_ad_group_onboarding.md`) | Process for mapping AD groups to Snowflake functional roles |
| Enterprise Snowflake Naming Standards (`snowflake_naming_standards.md`) | Example FR/DBR naming and hierarchy patterns |
