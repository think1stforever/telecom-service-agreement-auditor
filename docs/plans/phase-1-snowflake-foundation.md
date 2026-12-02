# Phase 1 — Snowflake foundation

**Status:** Not started
**Depends on:** None (this is the entry phase)
**Blocks:** Phase 2, 3, 4

## Goal

Stand up `TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS` in a Snowflake account, register all Snowpark procedures as callable stored procs, and upload the Cortex Analyst semantic model — so the Function App in Phase 2 has a working data plane to talk to.

## Prerequisites

- [ ] Snowflake account provisioned in a region with Cortex `COMPLETE` GA (e.g. `aws_us_west_2` or `aws_us_east_1`). Open question #1 in [ARCHITECTURE.md](../architecture/ARCHITECTURE.md#10-open-questions).
- [ ] At least one warehouse provisioned (small minimum, medium recommended for Cortex throughput). Note the warehouse name — needed for `SNOWFLAKE_WAREHOUSE` env var in Phase 2.
- [ ] `snow` CLI installed locally (`brew install snowflake-cli` on macOS) or accessible in CI. Reference: [Snowflake CLI docs](https://docs.snowflake.com/en/developer-guide/snowflake-cli/index).
- [ ] Operator has `ACCOUNTADMIN` (or equivalent provisioning) role in the target account.

## Exit criteria

- [ ] All 9 SA tables exist (validated via `SHOW TABLES`)
- [ ] All 4 SA roles exist with correct grants (validated via `SHOW GRANTS TO ROLE SA_*`)
- [ ] All 3 stages exist with directory tables enabled
- [ ] All 3 pipes exist with `AUTO_INGEST = FALSE`
- [ ] All 3 Snowpark procedures registered and callable
- [ ] Cortex Analyst semantic model registered
- [ ] Smoke test query `SELECT 1 FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.CONTRACTS LIMIT 0` succeeds as the OAuth-mapped Function App user
- [ ] Connection details captured for Phase 2 Key Vault: `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_DATABASE`, `SNOWFLAKE_SCHEMA`, `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_ROLE`

---

## Steps

### Step 1.1 — MANUAL: Provision Snowflake account

**Owner:** Data platform team (open ticket).

**Required attributes:**
- Region with **Cortex `COMPLETE` GA** — currently `aws_us_west_2`, `aws_us_east_1`, `azure_eastus2` per Snowflake's GA matrix.
- Edition: **Enterprise or higher** (Cortex requires Enterprise+).
- Cortex Document AI **whitelisted** if v2 is on the roadmap (deferred per ARCHITECTURE.md §10 q#2 — okay to skip for v1).
- Warehouse: at least one X-Small for ingest, plus a separate Medium-or-larger warehouse for Cortex calls (recommended to isolate cost).

**Capture for downstream phases:**
- Account locator (e.g. `myorg-myaccount`)
- Region URL
- Warehouse name(s)
- Snowflake user name that will represent the Function App identity (e.g. `SA_FUNC_APP_SVC`)

### Step 1.2 — MANUAL: Configure Azure AD ↔ Snowflake OAuth integration

**Owner:** Identity team + data-platform team.

**Why:** [`apps/function-app/src/shared/__init__.py`](../../apps/function-app/src/shared/__init__.py) connects using RSA key-pair auth (`SNOWFLAKE_PRIVATE_KEY` + `SNOWFLAKE_HOST`), or External OAuth where configured. Ensure the Function App service user and role grants are provisioned before deployment.

**One-time actions in Azure AD:**
1. Register an app representing the Snowflake resource (e.g. `snowflake-sa-prod`).
2. Expose a scope (typically `session:role-any`).
3. Grant the Function App's managed identity (created in Phase 2) `delegated` permission on that scope.

**One-time actions in Snowflake:**
1. `CREATE SECURITY INTEGRATION ... TYPE = EXTERNAL_OAUTH external_oauth_type = AZURE ...` — full template in [Snowflake docs — Azure AD external OAuth](https://docs.snowflake.com/en/user-guide/oauth-azure).
2. `CREATE USER SA_FUNC_APP_SVC ... LOGIN_NAME='<azure_ad_object_id>' DEFAULT_ROLE = SA_INGEST_ROLE;`
3. `GRANT ROLE SA_INGEST_ROLE TO USER SA_FUNC_APP_SVC;`

**Validation:** After Phase 2 Function App is up, the smoke test query in Step 1.7 must succeed when executed as the Function App identity.

### Step 1.3 — AGENT: Generate `CREATE OR REPLACE PROCEDURE` wrappers

**Goal:** Translate the three pure-Python handlers in [`db/snowpark/procedures/`](../../db/snowpark/procedures/) into deployable SQL `CREATE OR REPLACE PROCEDURE` statements.

**Automation Task:** Generate Snowpark procedure registration SQL using the prompt below.

**Prompt:**
> Goal: Create `snowflake/snowpark/procedures/sql/006_register_procedures.sql` (a new file) that registers the three Snowpark procedures defined in `snowflake/snowpark/procedures/sp_extract_service_order.py`, `sp_compare_invoice_to_contract.py`, and `sp_detect_anomalies.py` as Snowflake stored procedures.
>
> For each procedure:
> - Use `CREATE OR REPLACE PROCEDURE TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.<proc_name>(invoice_id VARCHAR)` (or `document_id VARCHAR` for the extract procedure) returning `VARCHAR`.
> - Set `LANGUAGE PYTHON`, `RUNTIME_VERSION = '3.11'`, `PACKAGES = ('snowflake-snowpark-python')`, `HANDLER = 'handler'`.
> - Inline the body of each `.py` file as the `AS $$ ... $$` block.
> - Set `EXECUTE AS OWNER` and grant `USAGE` to `SA_EXTRACT_ROLE` (extract proc) or `SA_PROC_ROLE` (compare + detect procs).
>
> Constraints:
> - Read-only: do not modify the existing `.py` source files.
> - Output the new SQL file only; no Python edits.
> - Add a header comment explaining how to deploy: `snow sql -f snowflake/schema/006_register_procedures.sql`.
> - No docstrings or section banners (per `.github/copilot-instructions.md`).
>
> Deliverable: a single SQL file written to `snowflake/schema/006_register_procedures.sql`. Confirm path in your reply.

**Expected deliverable:** Single new SQL file. No Python changes.

**Verification:** `python3 -c "from snowflake.snowpark import Session" && grep -c 'CREATE OR REPLACE PROCEDURE' snowflake/schema/006_register_procedures.sql` should return `3`.

### Step 1.4 — AGENT (or MANUAL): Apply DDL files in order

**Goal:** Land schema, stages, tables, pipes, grants, and procedures in the Snowflake account.

**If `snow` CLI is configured locally with the account credentials:**
```bash
cd repos/telecom-service-agreement-auditor
for f in snowflake/schema/00*.sql; do
  echo "=== Applying $f ==="
  snow sql -f "$f"
done
```

**If running through the Snowsight UI manually:**
- Open each file in `snowflake/schema/` in numerical order.
- Paste into a Snowsight worksheet using the `ACCOUNTADMIN` role.
- Run.

**Order is required.** `001` creates the database, `002` the stages, `003` the tables (which `004`'s pipes reference), `005` the grants, `006` the procedures.

**Idempotency:** All DDL uses `CREATE … IF NOT EXISTS` and `CREATE OR REPLACE`, so re-running is safe.

### Step 1.5 — AGENT: Verify schema landed correctly

**Automation Task:** Validate Snowflake DDL applied (`scripts/phase1_validate.sh`) using the prompt below.

**Prompt:**
> Read [`docs/plans/phase-1-snowflake-foundation.md`](phase-1-snowflake-foundation.md) and produce a single bash script at `scripts/phase1_validate.sh` that runs the following queries via `snow sql -q` and exits non-zero if any expected row is missing:
>
> 1. `SHOW TABLES IN SCHEMA TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS` — must include CONTRACTS, INVOICES_REF, ANOMALIES, SA_DOCUMENT, SA_SERVICE_ORDER, SA_ORDER_SERVICE, SA_LOCATION, SA_INVOICE_CHARGE, SA_SERVICE_INSTANCE.
> 2. `SHOW STAGES IN SCHEMA TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS` — must include SA_CONTRACT_STAGE, SA_SERVICE_ORDER_STAGE, SA_DOCUMENT_STAGE.
> 3. `SHOW PIPES IN SCHEMA TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS` — must include SA_CONTRACT_PIPE, SA_DOCUMENT_PIPE, SA_SERVICE_ORDER_PIPE.
> 4. `SHOW PROCEDURES IN SCHEMA TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS` — must include SP_EXTRACT_SERVICE_ORDER, SP_COMPARE_INVOICE_TO_CONTRACT, SP_DETECT_ANOMALIES.
> 5. `SHOW ROLES LIKE 'SA_%'` — must include SA_INGEST_ROLE, SA_READ_ROLE, SA_PROC_ROLE, SA_EXTRACT_ROLE.
>
> The script should print "OK: phase 1 schema validated" and exit 0 on success, or print which check failed and exit 1.
>
> Constraints: bash only, no Python; no docstrings; idempotent (safe to run multiple times); use `snow sql -q '<query>' --format json` and `jq` for parsing.

**Expected deliverable:** `scripts/phase1_validate.sh`.

### Step 1.6 — MANUAL or AGENT: Upload Cortex Analyst semantic model

**Manual path (recommended for first deploy):**

```bash
cd repos/telecom-service-agreement-auditor
snow sql -q "PUT file://snowflake/cortex/semantic_model.yaml @TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_DOCUMENT_STAGE/cortex/ AUTO_COMPRESS=FALSE OVERWRITE=TRUE"
```

Then in **Snowsight → AI & ML → Cortex Analyst → Add semantic model**, point at `@TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_DOCUMENT_STAGE/cortex/semantic_model.yaml` and register it.

**Agent path (if Cortex Analyst REST API access is set up):**

Use an automation agent or script to generate `scripts/upload_semantic_model.sh` that posts the YAML via the [Cortex Analyst API](https://docs.snowflake.com/en/sql-reference/sql/create-cortex-search-service).

### Step 1.7 — MANUAL: Smoke-test the OAuth-mapped Function App identity

Before declaring Phase 1 done, verify that the user created in Step 1.2 can connect:

```bash
snow sql --account "$SNOWFLAKE_ACCOUNT" \
         --user "$SA_FUNC_APP_SVC_LOGIN" \
         --authenticator externalbrowser \
         -q "SELECT 1 FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.CONTRACTS LIMIT 0;"
```

Expected: `0 rows returned` (the table is empty but the query is authorized). If this fails, the OAuth integration in Step 1.2 is misconfigured.

---

## Validation queries (run after all steps)

```sql
-- Tables exist
USE DATABASE TELECOM_AUDIT_DB_DEV;
USE SCHEMA SERVICE_AGREEMENTS;
SHOW TABLES;

-- Pipes are AUTO_INGEST=FALSE
SHOW PIPES;

-- Procedures registered
SHOW PROCEDURES;

-- Grants verify the Function App role can write
SHOW GRANTS TO ROLE SA_INGEST_ROLE;

-- Cortex availability check
SELECT SNOWFLAKE.CORTEX.COMPLETE('snowflake-arctic', 'test') AS check;
```

## Risks

| Risk | Mitigation |
|------|------------|
| Cortex `COMPLETE` is in private preview in your region | Verify region selection in Step 1.1; fall back to `aws_us_west_2` |
| OAuth integration misconfigured → Function App 401s in Phase 2 | Run Step 1.7 smoke test before declaring phase done |
| `006_register_procedures.sql` body too large for inline `AS $$ ... $$` block (Snowflake has a stage-based deployment path for >15MB procedures) | Files are <50KB each; not a concern for v1. If it ever becomes one, switch to `IMPORTS = ('@TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_DOCUMENT_STAGE/procedures/<file>.py')` |
| Snowflake account name format mismatch (legacy vs new format) | Use the new `<orgname>-<accountname>` format; the legacy `<account>.<region>` format also works for `authenticator=oauth` but is deprecated |

## Rollback

```sql
-- Nuclear option: drop the whole database (only if account is dedicated to SA)
DROP DATABASE IF EXISTS TELECOM_AUDIT_DB_DEV CASCADE;

-- Targeted: drop just the schema
USE DATABASE TELECOM_AUDIT_DB_DEV;
DROP SCHEMA IF EXISTS SERVICE_AGREEMENTS CASCADE;
```

Roles persist account-wide and are not auto-dropped — clean up with `DROP ROLE SA_INGEST_ROLE;` etc. if you need a fully clean slate.
