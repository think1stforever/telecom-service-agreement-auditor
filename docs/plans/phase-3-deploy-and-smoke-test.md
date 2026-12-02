# Phase 3 — Deploy + smoke test

**Status:** Not started
**Depends on:** Phase 1 + Phase 2 complete (Snowflake live, Azure infra provisioned)
**Blocks:** Phase 4

## Goal

Publish the Function App code and validate the full pipeline against the canonical Apex Fiber sample in [`examples/sample_service_order_extract.json`](../../examples/sample_service_order_extract.json): PDF upload → Cortex extraction → invoice bridge → comparison → anomaly detection → Event Hub publish.

## Prerequisites

- [ ] Phase 1 + Phase 2 exit criteria all green.
- [ ] Azure Function Core Tools 4.x installed locally (`brew install azure/functions/azure-functions-core-tools@4` on macOS).
- [ ] `az` CLI logged into the same subscription used in Phase 2.
- [ ] `snow` CLI configured with read access to `TELECOM_AUDIT_DB_DEV` (for verification queries).
- [ ] `curl` and `jq` installed.
- [ ] Sample PDF available at `tests/fixtures/apex_fiber_so_2025-10001.pdf` — if not, manually export the SO PDF referenced in [`examples/sample_service_order_extract.json`](../../examples/sample_service_order_extract.json) and place it there. (The agent step 3.2 will accept a placeholder PDF made of the JSON-as-text if the real PDF isn't available.)

## Exit criteria

- [ ] `func azure functionapp publish` succeeds.
- [ ] `GET /api/health` returns `200`.
- [ ] PDF upload → 1 row in `SA_DOCUMENT` with `extraction_status='validated'`, 1 row in `SA_SERVICE_ORDER` with `validation_passed=TRUE`, ≥1 rows in `SA_ORDER_SERVICE`.
- [ ] Synthetic invoice event → 1 row in `INVOICES_REF` (idempotent on replay).
- [ ] `POST /api/trigger-analysis` → ≥1 rows in `ANOMALIES`, all with `event_hub_sequence_number IS NOT NULL` after publish.
- [ ] Smoke test script in Step 3.4 returns exit code 0.
- [ ] No new Function App errors in Application Insights (or Log Stream) during the smoke test window.
- [ ] Smoke test report committed to `docs/plans/phase-3-smoke-test-results.md`.

---

## Steps

### Step 3.1 — MANUAL: Publish Function App code

**Owner:** Deploy operator.

```bash
cd repos/telecom-service-agreement-auditor
az login --tenant "$AZURE_TENANT_ID"   # if not already
func azure functionapp publish "$FUNCTION_APP_NAME" --python
```

Expected output: build succeeds, all 6 functions show in the deployed list (`sa_func_main`, `sa_sub_ingest_contract`, `sa_sub_ingest_service_order`, `sa_sub_bridge_invoice`, `sa_sub_trigger_analysis`, `sa_sub_publish_anomaly`).

If publish fails on Python version mismatch, check `requirements.txt` is installable with Python 3.12 (the Terraform module pins this).

### Step 3.2 — AGENT: Generate end-to-end smoke test script

**Goal:** Reproducible smoke test that any operator can run without remembering the manual sequence.

**Automation Task:** Generate SA platform smoke test (`scripts/phase3_smoke_test.sh`) using the prompt below.

**Prompt:**
> Goal: Create `scripts/phase3_smoke_test.sh` that exercises the full SA pipeline end-to-end against the deployed Function App and Snowflake account. Each step prints `[STEP N/7] <name>` and the script exits non-zero on any failure.
>
> Required env vars (read from operator env): `FUNCTION_APP_HOSTNAME`, `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_USER`, `SNOWFLAKE_WAREHOUSE`, `INVOICE_EVENTHUB_NAMESPACE`, `INVOICE_EVENT_HUB_NAME`, `INVOICE_EVENTHUB_CONNECTION_STRING` (full connection string for `az eventhubs eventhub send`). Validate all are set; exit 1 with usage if any missing.
>
> Steps:
> 1. **Health check.** `curl -fsS https://$FUNCTION_APP_HOSTNAME/api/health`. Expect 200, body `{"status":"ok","service":"sa"}`.
> 2. **Mint SAS.** `curl -fsS -X POST https://$FUNCTION_APP_HOSTNAME/api/contracts/sas`. Capture `.sas_url` from response. Expect HTTPS URL with `sv=` query param.
> 3. **Upload sample PDF.** Use the SAS URL to `PUT` `tests/fixtures/apex_fiber_so_2025-10001.pdf` (or fall back to a one-line text file if the fixture doesn't exist — log a warning). Expect 201.
> 4. **Wait for extraction (poll up to 90s).** Query `SELECT extraction_status, validation_passed FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_DOCUMENT JOIN TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_SERVICE_ORDER USING (document_id) ORDER BY ingested_at DESC LIMIT 1;` every 5s. Pass when `extraction_status='validated'` AND `validation_passed=TRUE`. Fail on `extraction_status='failed'` or 90s timeout.
> 5. **Send synthetic invoice event.** Build a JSON payload matching the Apex Fiber `examples/sample_service_order_extract.json` (invoice_id `INV-SMOKE-$(date +%s)`, vendor_id `apex-fiber`, total_amount `27500.00`, period_start `2022-12-01`, period_end `2022-12-31`, line_items mirroring the SO services). Send via `az eventhubs eventhub send` (or REST if `az` doesn't support it).
> 6. **Verify invoice landed.** Query `SELECT COUNT(*) FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.INVOICES_REF WHERE invoice_id='INV-SMOKE-XXX'`. Expect 1.
> 7. **Trigger analysis.** `curl -fsS -X POST https://$FUNCTION_APP_HOSTNAME/api/trigger-analysis -H 'Content-Type: application/json' -d '{"invoice_id":"INV-SMOKE-XXX"}'`. Expect 200. Then query `SELECT anomaly_type, severity, detection_method, event_hub_sequence_number FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.ANOMALIES WHERE invoice_id='INV-SMOKE-XXX' ORDER BY detected_at DESC;`. For a happy-path Apex Fiber invoice, expect 0 rule anomalies; for a deliberately mismatched invoice, expect ≥1.
>
> Print a final `[OK]` summary table with row counts per table.
>
> Constraints: bash only; uses `curl`, `jq`, `az`, and `snow sql`; idempotent (each run uses a fresh `INV-SMOKE-<timestamp>` so re-runs don't collide); no docstrings; no inline comments restating what the code does (per .github/copilot-instructions.md).
>
> Deliverable: `scripts/phase3_smoke_test.sh`. Confirm path in reply.

**Verification:** `bash -n scripts/phase3_smoke_test.sh` (syntax check); the agent should also include a `--dry-run` flag that prints all curls/queries without executing.

### Step 3.3 — AGENT: Generate validation SQL pack

**Automation Task:** Generate Phase 3 validation SQL (`scripts/phase3_validation_queries.sql`) using the prompt below.

**Prompt:**
> Goal: Create `scripts/phase3_validation_queries.sql` — a single SQL file with parameterized queries an operator can paste into Snowsight to verify smoke-test outcomes.
>
> Each query has a `-- description` comment line above it (the only allowed comment per .github/copilot-instructions.md) and uses `:invoice_id` as a parameter. Provide a header comment showing how to run with parameter binding via `snow sql -f scripts/phase3_validation_queries.sql --variable invoice_id=INV-SMOKE-XXX`.
>
> Queries to include:
> 1. Document extraction status for the most recent ingest.
> 2. Service order + line counts for the most recent ingest, with reconciliation check.
> 3. Invoice header by `:invoice_id`.
> 4. Charges for `:invoice_id` with match status counts.
> 5. Anomalies for `:invoice_id` grouped by type and severity.
> 6. Anomalies missing `event_hub_sequence_number` (should be empty after publish).
> 7. Cortex usage check: `SELECT SNOWFLAKE.CORTEX.COMPLETE('snowflake-arctic', 'ping')` to verify the warehouse can hit Cortex.
>
> Deliverable: `scripts/phase3_validation_queries.sql`. Confirm path in reply.

### Step 3.4 — MANUAL: Run the smoke test

**Owner:** Deploy operator.

```bash
export FUNCTION_APP_HOSTNAME="$(terraform -chdir=infra output -raw function_app_default_hostname)"
export SNOWFLAKE_ACCOUNT="..."
# (set the rest of the env vars per scripts/phase3_smoke_test.sh usage block)

bash scripts/phase3_smoke_test.sh
```

Expected exit code: 0. Expected wall-clock: 30-90s depending on Cortex latency.

### Step 3.5 — MANUAL: Sanity-check Application Insights

**Owner:** Deploy operator.

In the Azure portal, open the Function App's **Application Insights → Logs** and run:

```kusto
traces
| where timestamp > ago(15m)
| where message has "sa." or message has "phase"
| summarize count() by bin(timestamp, 1m), severityLevel
```

Expected: a steady stream of structured log events from the smoke run, with `severityLevel` ≤ 2 (Info) for all entries. Any `severityLevel == 3` (Warning) or `4` (Error) requires investigation before declaring the phase done.

### Step 3.6 — AGENT: Generate post-deploy report

**Automation Task:** Author Phase 3 smoke test results report (`docs/plans/phase-3-smoke-test-results.md`) using the prompt below.

**Prompt:**
> Goal: Create `docs/plans/phase-3-smoke-test-results.md` documenting the outcome of the Phase 3 smoke test.
>
> Sections:
> - **Run metadata** — timestamp, operator, environment, git SHA (from `git rev-parse HEAD`), Function App URL, Snowflake account.
> - **Steps & outcomes** — table of all 7 smoke steps with PASS/FAIL/skipped and any per-step notes.
> - **Row counts** — table snapshot from `phase3_validation_queries.sql` results (operator pastes the JSON output of `snow sql --format json`; agent renders into markdown).
> - **Application Insights findings** — summary of any warnings/errors observed, with KQL query links.
> - **Decision** — one-sentence: "Phase 3 PASS / FAIL". Block Phase 4 if FAIL.
>
> Use placeholders for operator-supplied data (`<paste here>`) so the agent can author the file shape, and a human fills in run-specific values.
>
> Constraints: markdown only; tables for tabular data; no embedded screenshots; no docstrings.
>
> Deliverable: `docs/plans/phase-3-smoke-test-results.md`. Confirm path in reply.

### Step 3.7 — MANUAL: Triage Dependabot alerts

**Owner:** Deploy operator.

Open the repository's **Security -> Dependabot** tab in GitHub. For each alert:
- If transitive and unfixable: file an exception in the Dependabot tab with reasoning.
- If fixable: bump in `requirements.txt`, run tests, include in the same PR or a follow-up.

Do not let these block merge unless they touch a runtime path used by the platform (currently 0 of the 3 alerts do, per the v1 audit).

---

## Validation commands

```bash
# Smoke test (full run)
bash scripts/phase3_smoke_test.sh

# SQL validation pack
snow sql -f scripts/phase3_validation_queries.sql --variable invoice_id=INV-SMOKE-<timestamp>

# Application Insights query (paste into portal)
# traces
# | where timestamp > ago(1h)
# | where customDimensions.run_id != ""
# | order by timestamp desc
```

## Risks

| Risk | Mitigation |
|------|------------|
| Cortex extraction returns malformed JSON, causing validation to fail on a known-good SO | The procedure handles markdown fences (`_parse_cortex_response`); if Cortex returns prose, prompt-engineer in `_CORTEX_PROMPT` and rerun. Fallback: file `validation_errors` and inspect the raw extraction. |
| Event Hub send permissions wrong (managed identity has only `Send`, not `Listen`) | Smoke test step 5 uses the namespace-level connection string for sending, not the MI. Listen-side is owned by the invoice MS team and not exercised here. |
| Smoke run pollutes the live database with `INV-SMOKE-*` rows | Each run uses a unique timestamp suffix. Add a cleanup query at the end: `DELETE FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.ANOMALIES WHERE invoice_id LIKE 'INV-SMOKE-%'; DELETE FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.SA_INVOICE_CHARGE WHERE invoice_id LIKE 'INV-SMOKE-%'; DELETE FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.INVOICES_REF WHERE invoice_id LIKE 'INV-SMOKE-%';` (run as part of the cleanup section in `phase3_smoke_test.sh` if `--cleanup` flag is passed). |
| Function App cold start adds 10-30s to step 1 | Acceptable. If consistently slow, consider switching to Premium plan in Phase 4 — but only if business justifies the always-on cost. |

## Rollback

If smoke test fails:

1. Capture log output and the failing step.
2. **Do not roll back Terraform** — the infra is fine. The fix is in code, configuration, or the OAuth integration.
3. If code issue: fix locally, commit, push, re-run Step 3.1.
4. If configuration issue (e.g. wrong KV secret): fix in Step 2.2, restart the Function App from the portal, re-run smoke test.
5. If OAuth issue: revisit Step 1.2 — the Snowflake `LOGIN_NAME` typically does not match the AD object ID exactly.

The smoke test is fully idempotent — replay as many times as needed.
