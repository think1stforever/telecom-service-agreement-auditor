# Telecom Service Agreement Auditor Environment Data Reset - Runbook

Tooling to RESET and RESTORE Telecom Service Agreement Auditor data in the **dev** and
**stage** environments only. Local-workstation operation.

The canonical, linkable copy of this procedure lives in the team knowledge
repository: `db/admin/env_reset/README.md`.
Keep the two in sync when the procedure changes.

> WARNING: The reset steps delete data. They are guarded (allowlisted
> environments, protected tables/containers, dry-run by default) but you are
> responsible for confirming the target before running with `--execute`.

## Prerequisites

- Python venv at `.venv` with `db/admin/env_reset/requirements.txt` installed
  (ships the CVE-patched `snowflake-connector-python==4.7.1`).
- Snowflake key-pair auth: `SNOWFLAKE_PRIVATE_KEY_PATH` set to the private key
  for a role with reset rights (`TELECOM_AUDIT_DEV_ADMIN_ROLE` for dev). Roles must
  be granted before any `--execute` run.
- Azure sign-in for `DefaultAzureCredential` (`az login`) with data-plane RBAC on
  the target Cosmos account and the ingestion storage account.
- Golden dataset checked out locally (see `--local-root`), with its
  `filelist.json` manifest.

Run all commands from the `db/` directory so the package imports resolve.

## Environment credentials (dev vs stage)

Every command takes `--env dev` or `--env stage`. Credentials are selected from
the environment with an `_STAGE` suffix convention:

- **Snowflake** settings fall back per-setting: when `--env stage` is used, each
  `SNOWFLAKE_*` value prefers its `*_STAGE` variant and falls back to the
  un-suffixed value when the `_STAGE` variant is blank. This keeps the shared
  account/user/warehouse/key DRY while only the role differs. Suffixable keys:
  `SNOWFLAKE_USER`, `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_ROLE`, `SNOWFLAKE_WAREHOUSE`,
  `SNOWFLAKE_SCHEMA`, `SNOWFLAKE_PAT`, `SNOWFLAKE_PRIVATE_KEY_PATH`,
  `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE`.
  - dev role: `TELECOM_AUDIT_DEV_ADMIN_ROLE` -> database `TELECOM_AUDIT_DB_DEV`
  - stage role: `TELECOM_AUDIT_STAGE_ADMIN_ROLE` -> database `TELECOM_AUDIT_DB_STAGE`
    (set as `SNOWFLAKE_ROLE_STAGE`).
- **Cosmos** secrets do **not** fall back stage->dev. With `--env stage` the
  tooling reads only `COSMOS_CONNECTION_STRING_STAGE`, `COSMOS_ACCOUNT_KEY_STAGE`,
  and `COSMOS_ENDPOINT_STAGE`; if those are blank it falls through to AAD
  (`az login`) rather than reusing the dev secret. This prevents accidentally
  writing to the wrong account. Accounts: dev `cosmos-telecom-audit-dev`, stage
  `cosmos-telecom-audit-stage`.

See `.env.example` for the full variable list including the `_STAGE` overrides.

## Guardrails (built in)

- Only `dev` and `stage` are resolvable environments; anything else fails closed.
- Protected Snowflake table `SCHEMACHANGE_HISTORY` is never truncated.
- Protected Cosmos container `change_records` is never emptied.
- Every reset/restore command is **dry-run by default**; pass `--execute` to act.

## Sequence

### 1. RESET Snowflake

```
python -m admin.env_reset.reset_snowflake --env dev            # dry-run (preview)
python -m admin.env_reset.reset_snowflake --env dev --execute  # after review
```

Discovers BASE TABLE objects in the target database schema and truncates each
(except protected tables).

### 2. RESET Cosmos

```
python -m admin.env_reset.reset_cosmos --env dev                        # dry-run
python -m admin.env_reset.reset_cosmos --env dev --containers invoices,inventory,service-orders --execute
```

Deletes documents per-partition from the requested containers (protected
containers are rejected if requested).

### 3. RESTORE golden dataset (SOF + Inventory)

```
python -m admin.env_reset.restore_golden \
    --env dev \
    --manifest <path-to>/filelist.json \
    --local-root <path-to>/GoldenDataSet \
    --inventory-container <env-inventory-container> \
    --ingest-account <env-ingestion-storage-account>            # dry-run

# add --execute to upload
```

Uploads SOF PDFs to `sa-orderforms/incoming/pdf/{vendor}/...` and Inventory CSVs
to `{inventory-container}/incoming/csv/{vendor}/...`, which fire the ingestion
blob triggers. SOFs are uploaded before Inventory.

`--ingest-account` is allowlisted per environment (`sttelecomauditdev01` for dev,
`sttelecomauditstage01` for stage). A non-matching account is rejected before any
upload, so an `--execute` run cannot write into the wrong (e.g. prod) account.

### 4. RESTORE invoices (operator-manual)

Invoices are **not** uploaded by the tooling. After SOF + Inventory ingestion has
settled, trigger invoice processing manually:

```
POST /email/v1/processinvoiceemails
```

### 5. VERIFY

```
python -m admin.env_reset.verify_environment --env dev --manifest <path-to>/filelist.json
```

Compares live Snowflake counts (`SA_SERVICE_ORDER`, `INVOICES_REF`) against the
expected counts derived from the golden manifest. Exits non-zero if any check
fails. Run only after ingestion (including operator invoice trigger) has settled;
there is no polling.

## Module map

| Module | Purpose |
| --- | --- |
| `allowlists.py` | Environment + protected-object guardrails |
| `golden_manifest.py` | Parse `filelist.json`, build the SOF/Inventory restore plan |
| `reset_snowflake.py` | Discover + truncate base tables (dry-run default) |
| `reset_cosmos.py` | Per-document container deletes (dry-run default) |
| `restore_golden.py` | Upload SOF + Inventory to ingestion containers |
| `verify_environment.py` | Post-restore count checks |

## Run log

Record each `--execute` run here to preserve post-reset validation evidence.

| Date | Env | Store | Operator | Result | Post-reset validation |
| --- | --- | --- | --- | --- | --- |
| `<date>` | dev | Snowflake | `<operator>` | truncated=23 failed=0 | tables at 0 rows |
| `<date>` | dev | Cosmos | `<operator>` | invoices/inventory/service-orders emptied | dry-run count 0 |
| `<date>` | stage | Snowflake | `<operator>` | truncated=22 failed=0 | tables at 0 rows |
| `<date>` | stage | Cosmos | `<operator>` | emptied, failed=0 | dry-run count 0 |

## Owner sign-off

| Environment | Snowflake | Cosmos | Post-reset validation | Signed off by | Date |
| --- | --- | --- | --- | --- | --- |
| dev | Cleared (truncated=23, failed=0) | invoices/inventory/service-orders emptied | Confirmed 0 rows / 0 documents | `<designated-owner>` | `<date>` |
| stage | Cleared (truncated=22, failed=0) | invoices/inventory/service-orders emptied, failed=0 | Confirmed 0 rows / 0 documents | `<designated-owner>` | `<date>` |

Structure preserved (TRUNCATE only; `SCHEMACHANGE_HISTORY` and container config
intact). `sa-golden-dataset` reference data untouched.
