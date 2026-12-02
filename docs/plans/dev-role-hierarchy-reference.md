# TELECOM_AUDIT_DB_DEV — Role Hierarchy & Grants Reference

**Generated:** 2026-06-10  
**Account:** <orgname>-<account>  
**Database:** TELECOM_AUDIT_DB_DEV

---

## Role Hierarchy (visual)

```
SYSADMIN (account-level, owns all DB roles)
│
├── ADMIN_TELECOM_AUDIT_DB_DEV (account-level role, OWNS the database)
│   ├── Granted to: TELECOM_AUDIT_ADMIN_ROLE (functional role)
│   ├── Granted to: TELECOM_AUDIT_SVC_DEV (service account)
│   └── Has USAGE on: TELECOM_AUDIT_DBR_ADMIN
│
├── TELECOM_AUDIT_ADMIN_ROLE (account-level functional role)
│   ├── Granted to users: <redacted — see IAM / ticketing system>
│   ├── Has USAGE on: ADMIN_TELECOM_AUDIT_DB_DEV
│   │                  ADMIN_TELECOM_AUDIT_DB_STAGE
│   │                  ADMIN_TELECOM_AUDIT_DB_STAGE
│   │                  ADMIN_TELECOM_AUDIT_DB_PROD
│   └── Warehouse: TELECOM_AUDIT_WH_XS (USAGE + MONITOR)
│
└── TELECOM_AUDIT_DEV_ENG_ROLE (account-level functional role)
    ├── Granted to users: <redacted — see IAM / ticketing system>
    ├── Has USAGE on: TELECOM_AUDIT_DBR_ADMIN (DEV — full access)
    │                  TELECOM_AUDIT_DBR_RO (STAGE — read only)
    │                  TELECOM_AUDIT_DBR_RO (PROD — read only)
    └── Warehouses: TELECOM_AUDIT_WH_M, TELECOM_AUDIT_WH_S (USAGE + MONITOR)
```

## Database Role Inheritance Chain

```
TELECOM_AUDIT_DBR_ADMIN        (top — inherits everything below)
  │
  ├── TELECOM_AUDIT_DBR_W      (write — inherits RO below)
  │     │
  │     └── TELECOM_AUDIT_DBR_RO   (read-only — base level)
  │
  └── TELECOM_AUDIT_DBR_SCHEMA_CREATE  (can create schemas only)
```

---

## Database Role Privileges

### TELECOM_AUDIT_DBR_RO (Read-Only)

| Privilege | Object | Scope |
|-----------|--------|-------|
| USAGE | DATABASE | TELECOM_AUDIT_DB_DEV |
| USAGE | SCHEMA | SERVICE_AGREEMENTS |
| USAGE | SCHEMA | VENDOR_INVENTORY |
| USAGE | SCHEMA | DEV |
| USAGE | PROCEDURE | SP_EXTRACT_SERVICE_ORDER, SP_COMPARE_INVOICE_TO_CONTRACT, SP_DETECT_ANOMALIES |
| SELECT | TABLE | All tables in SERVICE_AGREEMENTS (9 tables) |
| SELECT | TABLE | VENDOR_INVENTORY.CARRIER_B_CIRCUIT_INVENTORY |

### TELECOM_AUDIT_DBR_W (Write — inherits all of DBR_RO above)

| Privilege | Object | Scope |
|-----------|--------|-------|
| INSERT, UPDATE, DELETE, TRUNCATE | TABLE | All tables in SERVICE_AGREEMENTS |
| INSERT, UPDATE, DELETE, TRUNCATE | TABLE | VENDOR_INVENTORY.CARRIER_B_CIRCUIT_INVENTORY |
| READ, WRITE | STAGE | SA_CONTRACT_STAGE, SA_DOCUMENT_STAGE, SA_SERVICE_ORDER_STAGE |
| READ, WRITE | STAGE | SERVICE_AGREEMENTS.VENDOR_CSV_STAGE |
| READ, WRITE | STAGE | VENDOR_INVENTORY.VENDOR_CSV_STAGE |
| OPERATE, MONITOR | PIPE | SA_CONTRACT_PIPE, SA_DOCUMENT_PIPE, SA_SERVICE_ORDER_PIPE |
| USAGE | PROCEDURE | SP_EXTRACT_SERVICE_ORDER, SP_COMPARE_INVOICE_TO_CONTRACT, SP_DETECT_ANOMALIES |
| USAGE | FILE_FORMAT | SERVICE_AGREEMENTS.CSV_FORMAT, VENDOR_INVENTORY.CSV_FORMAT |
| CREATE TEMPORARY TABLE | SCHEMA | SERVICE_AGREEMENTS, VENDOR_INVENTORY, DEV |

### TELECOM_AUDIT_DBR_ADMIN (Admin — inherits all of DBR_W + DBR_RO)

| Privilege | Object | Scope |
|-----------|--------|-------|
| OWNERSHIP | TABLE | All tables (SERVICE_AGREEMENTS + VENDOR_INVENTORY) |
| OWNERSHIP | STAGE | All stages (SERVICE_AGREEMENTS + VENDOR_INVENTORY) |
| OWNERSHIP | PROCEDURE | All 3 Snowpark procedures |
| OWNERSHIP | FILE_FORMAT | CSV_FORMAT (both schemas) |
| CREATE TABLE, VIEW, STAGE, FUNCTION, PROCEDURE, SEQUENCE, FILE FORMAT | SCHEMA | SERVICE_AGREEMENTS, VENDOR_INVENTORY, DEV |

### TELECOM_AUDIT_DBR_SCHEMA_CREATE (Schema creation only)

| Privilege | Object | Scope |
|-----------|--------|-------|
| USAGE | DATABASE | TELECOM_AUDIT_DB_DEV |
| CREATE SCHEMA | DATABASE | TELECOM_AUDIT_DB_DEV |

---

## Who Has What (summary)

| User / Service | Account Role | DB Role (DEV) | Effective Access |
|----------------|-------------|---------------|-----------------|
| <admin users — redacted> | TELECOM_AUDIT_ADMIN_ROLE | DBR_ADMIN (via ADMIN_TELECOM_AUDIT_DB_DEV) | Full admin on all 4 envs |
| <dev-eng users — redacted> | TELECOM_AUDIT_DEV_ENG_ROLE | DBR_ADMIN (DEV), DBR_RO (STAGE, PROD) | Full write DEV, read-only STAGE/PROD |
| TELECOM_AUDIT_SVC_DEV | ADMIN_TELECOM_AUDIT_DB_DEV | DBR_ADMIN | Full admin (service account) |

---

## Known Gaps

| Issue | Impact | Fix |
|-------|--------|-----|
| No FUTURE grants | New objects in new schemas require manual grant pass | Needs SYSADMIN (item 2 in provisioning script) |
| No security integration (OAuth) | Function App can't authenticate to Snowflake | Needs SECURITYADMIN (item 3 in provisioning script) |
| STAGE/PROD missing DBR_ADMIN role for dev eng | Dev engineers have RO only in STAGE/PROD | By design — devs shouldn't write to upper envs |
