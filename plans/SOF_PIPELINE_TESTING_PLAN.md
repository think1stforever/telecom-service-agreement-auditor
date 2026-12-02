# SOF Ingestion Pipeline — Testing Plan

## Scope

The Service Order Form (SOF) pipeline ingests a contract PDF dropped on blob
storage and lands structured service-order data in Snowflake. The chain is:

```
blob drop (sa-contracts/*)
  -> sa_sub_ingest_contract        writes SA_DOCUMENT, emits IngestSOF
  -> sa_sub_sof_consumer           routes PDF -> sof_analysis, non-PDF -> SOFExtracted
  -> sa_sub_sof_analysis           LLM extract -> sof_analysis_result
  -> sa_sub_sof_consumer_result    re-tags -> SOFExtracted
  -> sa_sub_bridge_sof             writes SA_SERVICE_ORDER / SA_ORDER_SERVICE / SA_LOCATION
```

Event Hub topology (tag-based routing on two hubs):

| Hub (`SOF_EVENT_HUB_NAME`) | Consumers | Hub (`SOF_ANALYSIS_EH_NAME`) | Consumers |
| --- | --- | --- | --- |
| service-order-form | `sof_consumer`, `bridge_sof` | sof-analysis | `sof_analysis`, `sof_consumer_result` |

All external systems (Snowflake, Azure OpenAI, Document Intelligence, Blob
download, Event Hub producers) are stubbed in tests. No Azure resources are
required to run the suite.

## Test Layers

### 1. Unit tests (per function) — `apps/function-app/tests/`

Existing coverage:

- `test_ingest_contract.py` / `test_ingest_contract_sof.py` — SA_DOCUMENT insert,
  deferred-v2 status, provider parsing, SOF intake publish, non-SOF no-publish.
- `test_sof_consumer.py` — PDF→analysis, non-PDF→extracted, tag skip, invalid
  JSON skip, file-type inference.
- `test_sof_consumer_result.py` — result re-tag/forward.
- `test_sof_analysis.py`, `test_sof_di_extract.py`, `test_sof_pdf_extract.py` —
  extraction internals.
- `test_bridge_sof.py` — happy-path merge, tag skip, repost delete-before-insert,
  validation true, missing `so_id` skip.

### 2. Missing branch coverage (added by this plan)

`test_ingest_contract_branches.py`:

- SOF blob but Event Hub not configured → logs error, no publish, no raise.
- Short blob path (`<= 2` parts) → `provider="unknown"`, default document type.
- Snowflake connection failure → exception is re-raised (trigger retry).

`test_sof_consumer_branches.py`:

- Downstream `send_event_with_tags` raises → error logged, loop continues.
- Multiple events in one batch processed independently.
- Payload with no `tags` key → skipped.

`test_bridge_sof_branches.py`:

- Invalid JSON event → parse error, connection never opened.
- Totals do not reconcile → `validation_passed = False` persisted.
- Service with no/blank location → location id `None`, row still written.
- `SA_LOCATION` lookup returns no row → fallback location id used.
- Multiple services → one `SA_ORDER_SERVICE` insert per service.

### 3. End-to-end (in-memory bus) — `test_sof_e2e.py`

Parametrized successor to the former `scripts/local_sof_sim.py` manual script
(now removed). Wires the five functions to an in-memory event bus that mirrors
the real hub/consumer topology and replays events until the bus drains,
asserting on the captured Snowflake SQL log.

Scenarios:

| Scenario | Input | Expected Snowflake writes |
| --- | --- | --- |
| `pdf_single_service` | PDF SOF, 1 reconciling service | SA_DOCUMENT, SA_SERVICE_ORDER (valid=True), 1 SA_ORDER_SERVICE |
| `pdf_multi_service` | PDF SOF, 2 services | SA_DOCUMENT, SA_SERVICE_ORDER, 2 SA_ORDER_SERVICE |
| `pdf_totals_mismatch` | PDF SOF, totals off | SA_SERVICE_ORDER with valid=False |
| `pdf_no_locations` | PDF SOF, service w/o locations | SA_SERVICE_ORDER, 1 SA_ORDER_SERVICE, no SA_LOCATION merge |
| `non_pdf_missing_so_id` | `.json` blob, no `so_id` | SA_DOCUMENT only; bridge skips (no SA_SERVICE_ORDER) |

## Running

```bash
cd apps/function-app
pytest                               # full suite
pytest tests/test_sof_e2e.py -v      # e2e only
pytest -k branches -v                # new branch tests
```

## Live Dev End-to-End Test Plan

Run this after the branch is merged to `main` and deployed to the dev Function
App. It validates the full pipeline against real Azure + Snowflake resources.

### 0. What is validated

A SOF PDF dropped in blob storage flows through five functions and lands
structured rows in Snowflake:

```
blob drop (sa-contracts/{provider}/sof/{file}.pdf)
  -> sa_sub_ingest_contract      SA_DOCUMENT, emits IngestSOF       [eh-sa-service-order-form]
  -> sa_sub_sof_consumer         routes PDF                         [-> eh-sa-sof-analysis]
  -> sa_sub_sof_analysis         Azure OpenAI/DI extract            [emits sof_analysis_result]
  -> sa_sub_sof_consumer_result  re-tag SOFExtracted                [-> eh-sa-service-order-form]
  -> sa_sub_bridge_sof           SA_SERVICE_ORDER / SA_ORDER_SERVICE / SA_LOCATION
```

### 1. Pre-flight checks

Deployment / config:

- [ ] Dev Function App deployed from merged `main`; all 10 functions present,
  especially `sof_consumer`, `sof_consumer_result`, `sof_analysis`, `bridge_sof`.
- [ ] App settings populated (per `local.settings.json.example`):
  `SOF_EVENT_HUB_*`, `SOF_ANALYSIS_EH_*`, `BLOB_ACCOUNT_NAME`,
  `SA_CONTRACTS_CONTAINER=sa-contracts`, `OPENAI_*`, `KEYVAULT_URL`,
  `AZURE_DI_*`, `SNOWFLAKE_*` (DB `TELECOM_AUDIT_DB_DEV`, schema `SERVICE_AGREEMENTS`).
- [ ] Event Hubs + dedicated consumer groups exist:
  `eh-sa-service-order-form` -> `cg-sof-router`, `cg-sof-bridge`;
  `eh-sa-sof-analysis` -> `cg-sof-llm`, `cg-sof-result`.
- [ ] Function App Managed Identity has: Blob Data Contributor on the storage
  account, `get`/`list` on Key Vault secret `ai-api-key`, access to Azure OpenAI
  and Document Intelligence.
- [ ] Snowflake tables exist: `SA_DOCUMENT`, `SA_SERVICE_ORDER`,
  `SA_ORDER_SERVICE`, `SA_LOCATION` (`db/schema/003_tables.sql`).

Health check:

```bash
curl -s "https://<sa-func-dev>.azurewebsites.net/api/sa_func_main/health?code=<FUNCTION_KEY>"
# expect: {"status":"ok","service":"sa"}
```

Baseline counts (for post-run diff):

```sql
USE DATABASE TELECOM_AUDIT_DB_DEV; USE SCHEMA SERVICE_AGREEMENTS;
SELECT COUNT(*) FROM SA_DOCUMENT;
SELECT COUNT(*) FROM SA_SERVICE_ORDER;
SELECT COUNT(*) FROM SA_ORDER_SERVICE;
```

### 2. Test data

Use a real Apex Fiber SOF PDF (offline fixtures use SO `2025-10001`). Pick a
unique `so_id` per run for clean lookups. The blob name must end in `.pdf` and
contain `sof` (the `_is_sof` gate) and follow `{provider}/sof/{file}.pdf` so the
provider is parsed correctly.

Target blob path: `sa-contracts/apex-fiber/sof/e2e-20260616-001-sof.pdf`

### 3. Happy-path run

Step 1 — mint a SAS and upload (exercises the real ingest path):

```bash
curl -s -X POST "https://<sa-func-dev>.azurewebsites.net/api/sa_func_main/contracts/sas?code=<FUNCTION_KEY>"
# -> {"sas_url": "https://<acct>.blob.core.windows.net/sa-contracts?<token>"}

az storage blob upload \
  --blob-url "https://<acct>.blob.core.windows.net/sa-contracts/apex-fiber/sof/e2e-20260616-001-sof.pdf?<token>" \
  --file ./e2e-sof.pdf
```

Step 2 — watch it flow (Application Insights, ordered by `timestamp`):

| Order | Function | Log event |
| --- | --- | --- |
| 1 | ingest_contract | `contract_blob_received` then `sof_intake_published` |
| 2 | sof_consumer | `sof_forwarded_for_analysis` |
| 3 | sof_analysis | `sof_analysis_completed` (field `services_extracted`) |
| 4 | sof_consumer_result | `sof_result_forwarded` |
| 5 | bridge_sof | `sof_bridged` (fields `so_id`, `services_created`, `validation_passed`) |

```kusto
traces
| where timestamp > ago(15m)
| where message has_any ("contract_blob_received","sof_intake_published",
    "sof_forwarded_for_analysis","sof_analysis_completed","sof_result_forwarded","sof_bridged")
| project timestamp, message, operation_Id
| order by timestamp asc
```

Step 3 — verify Snowflake:

```sql
SELECT so_id, provider, customer, total_mrc, total_nrc, validation_passed, status
FROM SA_SERVICE_ORDER WHERE so_id = '<extracted so_id>';

SELECT s.service_id, s.service_family, s.product_type, s.bandwidth_mbps, s.mrc,
       la.raw_address AS loc_a, lz.raw_address AS loc_z
FROM SA_ORDER_SERVICE s
LEFT JOIN SA_LOCATION la ON la.location_id = s.location_a_id
LEFT JOIN SA_LOCATION lz ON lz.location_id = s.location_z_id
WHERE s.so_id = '<extracted so_id>';
```

PASS criteria:

- [ ] `ingest_contract` logs `contract_blob_received` then `sof_intake_published`
  (the ingest step no longer writes to Snowflake — it only logs and publishes to Event Hub).
- [ ] Exactly one `SA_SERVICE_ORDER` row for the `so_id`; `validation_passed`
  TRUE when `ethernet+internet` totals reconcile to `total_mrc/nrc`.
- [ ] One `SA_ORDER_SERVICE` row per service; locations resolved in `SA_LOCATION`.
- [ ] No exceptions in App Insights; no messages stuck on the consumer groups.

### 4. Idempotency / re-post

Re-upload the same SOF (same `so_id`):

- [ ] `bridge_sof` MERGEs the header (no duplicate `SA_SERVICE_ORDER` row) and
  deletes-then-reinserts service lines (no duplicate `SA_ORDER_SERVICE` rows).
  Counts unchanged from the first run.

### 5. Negative / branch scenarios

| Scenario | Trigger | Expected |
| --- | --- | --- |
| Non-SOF PDF | upload `apex-fiber/msa/contract.pdf` | `contract_blob_received` logged, no `IngestSOF`, nothing written to Snowflake |
| Non-PDF SOF | upload `...sof/x.json` | routed straight to SOFExtracted; bridge skips if no `so_id` (`sof_bridge_write_error`) |
| Totals mismatch | SOF whose line totals don't sum | `validation_passed = FALSE`, row still written |
| Bad/corrupt PDF | garbage `.pdf` named with `sof` | `sof_analysis_failed` logged, no SA_SERVICE_ORDER row, no crash |

### 6. Observability & triage

- App Insights Failures blade for `*_failed` / `*_parse_error` / `*_write_error`.
- Event Hub metrics: incoming vs outgoing on both hubs; consumer-group lag for
  `cg-sof-router`, `cg-sof-llm`, `cg-sof-result`, `cg-sof-bridge`.
- Ingest re-raises on failure (blob trigger retries) — watch for repeated
  `contract_ingest_failed`.

### 7. Cleanup (dev)

```sql
DELETE FROM SA_ORDER_SERVICE WHERE so_id = '<so_id>';
DELETE FROM SA_SERVICE_ORDER WHERE so_id = '<so_id>';
DELETE FROM SA_DOCUMENT WHERE source_file_name = 'e2e-20260616-001-sof.pdf';
```

### 8. Sign-off

- [ ] Happy path PASS, idempotency PASS, at least the non-SOF and totals-mismatch
  negatives PASS, no unexpected errors in App Insights.

## Out of Scope / Follow-ups

- Real Azure OpenAI / Document Intelligence extraction quality (covered by
  fixture-based extraction tests, not live calls).
- Live Event Hub checkpoint / consumer-group behavior.

---

## Snowflake Prerequisites (required before bridge_sof can write)

The `sa_sub_bridge_sof` function connects to Snowflake via RSA keypair auth and
writes to `TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS`. The following must be in place
before the bridge can succeed in any environment.

### 1. Snowflake service user with RSA public key

```sql
-- Run as SECURITYADMIN / USERADMIN
CREATE USER IF NOT EXISTS SVC_SA_DEV
  DEFAULT_ROLE     = 'ADMIN_TELECOM_AUDIT_DB_DEV'
  DEFAULT_WAREHOUSE = 'TELECOM_AUDIT_WH_M';

ALTER USER SVC_SA_DEV SET RSA_PUBLIC_KEY = '<base64-encoded-public-key>';
```

The corresponding private key PEM must be stored in Key Vault (see step 4).

### 2. Role grants

```sql
-- Run as SECURITYADMIN
GRANT ROLE ADMIN_TELECOM_AUDIT_DB_DEV TO USER SVC_SA_DEV;

-- Run as SYSADMIN or role owner
GRANT USAGE ON DATABASE TELECOM_AUDIT_DB_DEV TO ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
GRANT USAGE ON SCHEMA TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS TO ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
GRANT USAGE ON WAREHOUSE TELECOM_AUDIT_WH_M TO ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS TO ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
GRANT SELECT, INSERT, UPDATE, DELETE ON FUTURE TABLES IN SCHEMA TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS TO ROLE ADMIN_TELECOM_AUDIT_DB_DEV;
```

### 3. Tables exist

Apply the schema DDL in order:

```bash
# From the repo root, in a Snowflake worksheet or CLI
USE DATABASE TELECOM_AUDIT_DB_DEV;
USE SCHEMA SERVICE_AGREEMENTS;
-- Run these files in sequence:
--   db/schema/001_database_and_schema.sql
--   db/schema/002_stages.sql
--   db/schema/003_tables.sql  (creates SA_SERVICE_ORDER, SA_LOCATION, SA_ORDER_SERVICE)
--   db/schema/005_roles_and_grants.sql
--   db/schema/006_history_tables.sql
```

Verify:

```sql
SELECT table_name FROM information_schema.tables
WHERE table_schema = 'SERVICE_AGREEMENTS'
  AND table_name IN ('SA_SERVICE_ORDER', 'SA_ORDER_SERVICE', 'SA_LOCATION');
-- Expected: 3 rows
```

### 4. Key Vault secrets (SA Key Vault)

| Secret name | Value |
|---|---|
| `SNOWFLAKE-USERNAME` | The Snowflake service username (e.g., `SVC_SA_DEV`) |
| `SNOWFLAKE-PKEY` | The RSA private key in PEM format (unencrypted PKCS8, matching the public key on the user) |

These are referenced in `infra/terraform/modules/sa-function-app/main.tf` as
`SNOWFLAKE_USER` and `SNOWFLAKE_PRIVATE_KEY` via Key Vault references.

### 5. Validation after deploy

Upload a SOF PDF and run:

```kusto
traces
| where timestamp > ago(30m)
| where message has "sof_bridge"
| project timestamp, message
| order by timestamp desc
```

| Message | Meaning |
|---|---|
| `sof_bridge_connection_error \| error=...` | Connection failed (check user/key/grants) |
| `sof_bridge_write_error \| error=...` | Connected but SQL failed (check table exists / NOT NULL fields) |
| `sof_bridged \| so_id=... services_created=N` | Success — data is in Snowflake |

### 6. Verify in Snowflake

```sql
SELECT so_id, provider, customer, total_mrc, validation_passed
FROM SA_SERVICE_ORDER
ORDER BY updated_at DESC
LIMIT 5;
```
