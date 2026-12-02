# Snowflake Role Management Standard

This standard defines the Role-Based Access Control (RBAC) architecture for `TELECOM_AUDIT_DB_{DEV,STAGE,PROD}`. Every migration, DDL script, and service principal assignment in this repository must follow this hierarchy.

---

## 1. Summary

- Access flows strictly through four layers: **User / Service Principal -> Identity Group -> Functional Role (FR) -> Database Role (DBR) -> Object Privileges**.
- **Functional Roles (FRs)** are account-level identity roles representing a team, environment pipeline, or access persona.
- **Database Roles (DBRs)** are database-scoped permission containers that hold all object privileges (`SELECT`, `INSERT`, `UPDATE`, `DELETE`, `USAGE`, `OWNERSHIP`).
- Object privileges are **never** granted directly to individual users or directly to Functional Roles.

---

## 2. Standard Role Hierarchy

```text
User / Service Principal
  -> Identity Group
    -> Functional Role (FR)
      -> Database Role (DBR)
        -> Database / Schema / Table / Procedure Privileges
```

---

## 3. Core Management Rules

### 3.1 Functional Roles for Identity Only
- Map FRs cleanly to operational personas (`TELECOM_AUDIT_{ENV}_ADMIN_ROLE`, `TELECOM_AUDIT_{ENV}_ETL_ROLE`, `RO_/W_/ADMIN_TELECOM_AUDIT_DB_{ENV}`).
- Keep FRs thin; never attach raw table or view privileges directly to an FR.

### 3.2 Database Roles for Permissions
- Grant schema, table, view, stage, pipe, and procedure privileges exclusively to DBRs (`TELECOM_AUDIT_DBR_RO`, `TELECOM_AUDIT_DBR_W`, `TELECOM_AUDIT_DBR_ADMIN`, `TELECOM_AUDIT_DBR_SCHEMA_CREATE`).
- Roll DBRs into environment-appropriate FRs:

```sql
GRANT DATABASE ROLE <database>.<DBR_name> TO ROLE <FR_name>;
```

- Compose smaller DBRs into parent DBRs cleanly:

```sql
GRANT DATABASE ROLE <database>.<DBR_smaller> TO DATABASE ROLE <database>.<DBR_larger>;
```

### 3.3 Least Privilege & Explicit Migration Grants
- Separate read (`DBR_RO`), write (`DBR_W`), and DDL ownership (`DBR_ADMIN`) boundaries. For example, on `USAC_RHC_SCHEMA`, `DBR_W` holds DML-only (`INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`) while analytical reads flow through `DBR_RO` (`V1.0.6`).
- Because `ON FUTURE TABLES` grants require account-level `MANAGE GRANTS`, every schemachange migration (`db/migrations/`) that creates a new table or view must include explicit DBR/ETL `GRANT` statements alongside the `CREATE` statement (see `V1.0.61__adr_governance_confidence_and_four_way_rules.sql` and `R__canonical_circuit_views.sql`).

### 3.4 Environment Consistency
- Maintain identical DBR names and privilege boundaries across `DEV`, `STAGE`, and `PROD` under `TELECOM_AUDIT_DB_{ENV}`.

---

## 4. Anti-Patterns to Reject in Code Review

- Granting `SELECT`, `USAGE`, or DML directly to individual users.
- Granting table or view privileges directly to Functional Roles outside DBR roll-ups (except account/task operational bindings documented in migrations such as `GRANT OPERATE ON TASK ... TO ROLE {{ etl_role }}`).
- Creating one-off custom roles when `DBR_RO` / `DBR_W` / `DBR_ADMIN` already covers the boundary.
- Omitting explicit `GRANT` statements on newly introduced tables or views in `db/migrations/`.

---

## 5. Repository Implementation Map

| Layer | Repository Artifact |
|---|---|
| Core `SERVICE_AGREEMENTS` DBR/role grants | [db/schema/005_roles_and_grants.sql](../../db/schema/005_roles_and_grants.sql) |
| Sibling schema grants (`VENDOR_INVENTORY`, `INVOICE_EXTRACT_SCHEMA`, `USAC_RHC_SCHEMA`) | [db/migrations/V1.0.6__sibling_schema_grants.sql](../../db/migrations/V1.0.6__sibling_schema_grants.sql) |
| Task `OPERATE` & governance table grants | `V1.0.2`, `V1.0.12`, [V1.0.61](../../db/migrations/V1.0.61__adr_governance_confidence_and_four_way_rules.sql) |
| Composable schema-create DBR | [db/admin/role_management/dev_schema_create_role.sql](../../db/admin/role_management/dev_schema_create_role.sql) |
| Environment FR/DBR hierarchy & verification queries | [Snowflake Role Hierarchy Reference](../guides/snowflake-role-hierarchy.md) |
