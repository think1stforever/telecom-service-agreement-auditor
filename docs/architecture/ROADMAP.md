# Service Agreements (SA) — Deployment Roadmap


This roadmap takes the SA platform from initial baseline implementation to deployed and validated against the Apex Fiber smoke test, merged to `main`, and handed off to downstream consumers.

Detailed per-phase plans live in [docs/plans/](../plans/README.md).

## Phase summary

| Phase | Outcome | Manual share | Agent share | ETA gate |
|-------|---------|--------------|-------------|----------|
| **1. Snowflake foundation** | `TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS` populated with all DDL, OAuth working, all 3 Snowpark procedures registered, Cortex Analyst semantic model live | Account provisioning + AD/Snowflake OAuth integration (one-time, requires platform team) | DDL apply, procedure-wrapper SQL generation, validation queries | Snowflake account ready |
| **2. Azure infrastructure** | Function App provisioned, Key Vault secrets populated, Managed Identity has all required scopes | KV secret population, `terraform apply`, MI grants | Tfvars template, validation script, Azure CLI snippet generation | Phase 1 complete + upstream invoice MS event hub exists |
| **3. Deploy + smoke test** | Code published to Function App, end-to-end pipeline validated against the Apex Fiber sample in [`examples/sample_service_order_extract.json`](../../examples/sample_service_order_extract.json) | `func azure functionapp publish`, sample upload, results review | Smoke test script, validation SQL, post-deploy report | Phase 2 complete |
| **4. Merge + handoff** | Baseline release merged, status updated, downstream consumers notified, v2 backlog filed | Release approval/merge, issue tracking closes, severity threshold review meeting | Status doc updates, handoff doc generation | Phase 3 smoke test green |

Each phase plan file calls out **manual** vs **agent-runnable** steps inline.

## Hard prerequisites (block Phase 1)

These cannot be agent-driven — they require human action and/or external teams:

1. **Snowflake account provisioned** in a region with Cortex `COMPLETE` GA (e.g. `aws_us_west_2`). Open question #1 in [ARCHITECTURE.md](ARCHITECTURE.md#10-open-questions). Owner: data-platform team.
2. **Azure AD ↔ Snowflake OAuth integration** configured per [Snowflake docs — Azure AD external OAuth](https://docs.snowflake.com/en/user-guide/oauth-azure). Owner: identity team + data-platform team.
3. **Upstream invoice MS Event Hub** exists and is producing events in the documented payload shape (see [ARCHITECTURE.md §4.3](ARCHITECTURE.md#43-invoice-bridge-consume-existing-ms-output)). Owner: invoice MS team.
4. **Azure resource group + Key Vault** exist (the Terraform reads them as `data` blocks, does not create them).

## Parallel-track decisions (do not block deployment, but block GA rollout)

These can be deferred until after smoke test passes, but must close before user-facing alerts are turned on:

- **Severity threshold defaults** for `delta_pct` cutoffs (open question #3). Currently low (>10%), medium (>20%), high (>50%) for the rule layer; critical is reserved for `DUPLICATE_BILLING` and price variances above 50%. Needs Finance + Vendor Mgmt sign-off before user-facing alerting goes live. Plan: include in Phase 4.
- **Vendor scope for v1** (open question #5) — pilot subset (Apex Fiber + 1-2 others) vs all Telecom Audit Portal vendors. Recommend pilot subset. Plan: include in Phase 4.
- **Dispute workflow consumer service** (open question #4) — out of scope for this repo. Event Hub contract is documented in [ARCHITECTURE.md §3](ARCHITECTURE.md#3-high-level-architecture). Plan: handoff doc in Phase 4.

## Out of scope for v1 (v2 backlog)

The following are intentionally deferred. Each is named explicitly so the v2 surface area is visible and nothing is a surprise at handoff. Spec section refs are to [`docs/architecture/SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md`](SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md) v1.0.

### Additional sources of truth (spec §1, §15)
- **Carrier inventory dump ingestion** — ✅ **Live.** `sa_sub_bridge_inventory` ingests Apex Fiber CSVs via `eh-sa-inventory`, merges to `VENDOR_INVENTORY.SERVICE_INVENTORY` in Snowflake, and writes circuit-level Cosmos docs with snapshot freshness guards. The `INVENTORY_DRIFT` anomaly *detection rule* is still pending (see C1 gap).
- **ServiceNow / CMDB integration** (spec §11, §15 Phase 5). Adds `SA_SERVICE_INSTANCE.cmdb_ci_id` + outbound webhook publishing `ANOMALIES` rows to ServiceNow `incident/task/case`.
- **Network Telemetry metrics feed** + `SA_TELEMETRY_OBSERVATION` table (spec §12, §15 Phase 6). Drives `IDLE_CIRCUIT` anomaly.

### Anomaly types deferred (most depend on the feeds above)
- **`DISCONNECTED_STILL_BILLED`** (spec §9, **CRITICAL** severity). Schema columns already exist on `SA_SERVICE_INSTANCE.deactivated_date`; rule needs a real inventory or telemetry source of disconnect signal.
- **`GHOST_CIRCUIT`** (spec §9, MEDIUM). Requires carrier inventory feed.
- **`INVENTORY_DRIFT`** (spec §9, MEDIUM). Listed in `anomaly_type` schema comment but not currently emitted; requires inventory feed.
- **`SLA_MISMATCH`** / SLA Drift (spec §9, HIGH). Listed in schema comment but not currently emitted. See open question SR3.

### Architectural choices pending decision
- **Schema split** (`RAW / CORE / MART / AI / GOV`) per spec §4. Repo currently uses single `TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS`. See SR1.
- **Streams + Dynamic Tables + Tasks** per spec §10 ("Snowflake-native automation"). Repo currently uses Function-App-orchestrated Snowpark on demand. Concrete first deliverable would be the spec §10 `SERVICE_INSTANCE_CURRENT` dynamic table. See SR2.
- **Cortex Document AI** for full PDF clause extraction (spec §6, §7). v1 uses the structured `POST /service-order` ingest path + Cortex `COMPLETE` for term review. See SR5.

### Governance (spec §14)
- **`SA_GOV.DATA_QUALITY_EXCEPTION` table** (spec §14 DDL). v1 has only a `validation_passed BOOLEAN` flag on `SA_SERVICE_ORDER`; no per-rule exception log, severity, or owner.
- **Review queue** for low-confidence extractions (spec §14 control #4, §15 Phase 1 deliverable). v1 has no row-level `extraction_confidence` field and no `needs_review` extraction status.

### Mart + AI agent surface (spec §13)
- **`SA_MART` schema** with dynamic-table or view-based marts for analytics. Spec §13 Phase 2 questions are answerable from current [`semantic_model.yaml`](../../db/cortex/semantic_model.yaml) but materialization is deferred.
- **AI agents** — savings opportunity, contract renewal advisor, remediation workflow, optimization (spec §13 Phase 3–4).

### Other
- **Multi-region deployment.** v1 is single-region.

## Known gaps vs Contract Store spec v1.0

Surfaced by a gap analysis on 2026-06-09 against [`docs/architecture/SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md`](SNOWFLAKE_NATIVE_ARCHITECTURE_SPEC.md) v1.0. **None block the Phase 3 smoke test against [`examples/sample_service_order_extract.json`](../../examples/sample_service_order_extract.json); all are queued for the post-Phase-3 hardening wave (pre-GA).** Severity reflects spec contract impact, not smoke-test impact.

| # | Gap | Spec ref | Severity | Cost |
|---|-----|----------|----------|------|
| C1 | `anomaly_type` schema comment lists `SLA_MISMATCH`, `INVENTORY_DRIFT` but `sp_detect_anomalies` never emits them — comment-vs-code drift | §9 | serious | S |
| C2 | `SA_GOV.DATA_QUALITY_EXCEPTION` table missing — v1 has only a boolean flag on `SA_SERVICE_ORDER` | §14 | serious | S |
| C3 | Single `TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS` instead of `RAW / CORE / MART / AI / GOV` split | §4 | minor-to-serious (depends on SR1) | M |
| C4 | `SLA_MISMATCH` advertised but no detection rule — spec marks SLA Drift HIGH | §9 | serious | S |
| C5 | `CS_PRICING_COMPONENT` decomposition table missing — repo collapses MRC/NRC into `SA_ORDER_SERVICE` columns | §5 | depends on SR4 | M |
| C6 | Match-scoring algorithm not implemented in `sp_compare_invoice_to_contract` — spec §8 weighted formula (+40 circuit_id, +20 provider, …) is unimplemented | §8 | serious | M |
| C7 | Address normalization keys missing — `SA_LOCATION` lacks `normalized_address_key`, `latitude`, `longitude` | §5, §14#5 | minor | S |
| C8 | `SA_DOCUMENT.document_hash` uniqueness missing — re-uploading the same PDF creates a new row every time | §5, §14#1 | serious | S |
| C9 | `extraction_confidence FLOAT` missing on `SA_DOCUMENT` and `SA_ORDER_SERVICE`; no `needs_review` extraction status; no review queue | §5, §14#4, §15 Phase 1 | serious | M |
| C10 | `match_confidence FLOAT` columns missing on `SA_SERVICE_INSTANCE` and `SA_INVOICE_CHARGE` — spec §8 score has nowhere to persist | §5, §14#6 | serious | M |
| C11 | `SA_INVOICE_CHARGE` lacks per-line `raw_record VARIANT` — lineage pointer lives at header level only | §5, §14#7 | minor | S |
| C12 | Required-field completeness gaps: `SA_ORDER_SERVICE.bandwidth_mbps` is nullable; HTTP `sa_sub_ingest_service_order` only validates parent fields, not per-service | §14#3 | serious (HTTP path) | S |
| C13 | HTTP `sa_sub_ingest_service_order` reconciliation rule validates `ethernet+internet=total` instead of spec's `sum(services.mrc)=total_mrc` — Cortex path validates correctly | §14#2 | serious | S |

Severity: **serious** = breaks spec-published contract, fix before GA. **minor** = correctness improvement, can ship behind. Cost: **S** = <30 min, **M** = half-day, **L** = multi-day.

## Spec review open questions (2026-06-09)

These came out of the spec v1.0 review and need a stakeholder answer before the post-Phase-3 hardening wave is sized. Independent of the [ARCHITECTURE.md](ARCHITECTURE.md#10-open-questions) "open questions" list (which deals with provisioning + thresholds, not spec scope).

| # | Question | Unblocks |
|---|----------|----------|
| SR1 | Does v1 require the spec §4 5-schema split (`RAW / CORE / MART / AI / GOV`), or is single-schema acceptable until v2? | C3 sizing |
| SR2 | Does v1 require Streams + Dynamic Tables + Tasks (spec §10 "Snowflake-native automation"), or is Function-App-orchestrated Snowpark acceptable? — **Temporal-versioning capture: synchronous in-procedure (decided 2026-06-10).** Broader spec §10 question still open. | Architectural surface area + mart materialization |
| SR3 | Does v1 need to fire `SLA_MISMATCH` (HIGH) and `DISCONNECTED_STILL_BILLED` (CRITICAL)? | Sizing of C1, C4; v2 backlog scope |
| SR4 | Does Apex Fiber's invoice payload carry charge categories beyond MRC/NRC (e.g. usage, port fees, cross-connect)? | Whether `CS_PRICING_COMPONENT` (C5) is fix-now or v2 |
| SR5 | Confirm Cortex Document AI deferral to v2 — spec describes Document AI as core in §6/§7 | Stays deferred or escalates to Phase 1+2 |
| SR6 | Is symmetric `PRICE_VARIANCE` (catches under-billing) intentional, or should it match spec OVERBILLING (one-sided)? | Anomaly noise level + Finance review scope |
| SR7 | Is `match_status='matched'` categorical enough for v1, OR do we need persisted `match_confidence FLOAT` (C10) to gate auto-close? | C10 sizing |
| SR8 | Default value for `extraction_confidence` review threshold (C9) — common default 0.7 | C9 sizing + behavior |

## Status snapshot

| Item | Status |
|------|--------|
| Branch | `main` (all phases merged) |
| Tests | 303 / 303 passing |
| Implementation | All handlers + Snowpark procedures deployed |
| Temporal versioning | **In schema** (6 base tables + 6 `_HISTORY` shadow tables). Capture mechanism: synchronous in-procedure MERGE. |
| Spec v1.0 alignment | 13 gaps identified, 0 blocking (see [Known gaps](#known-gaps-vs-contract-store-spec-v10)) |
| Snowflake databases | **Provisioned** (DEV, STAGE, PROD) |
| Snowflake schema + DDL | **Applied** (SERVICE_AGREEMENTS: 9 tables + VENDOR_INVENTORY.SERVICE_INVENTORY; USAC_RHC_SCHEMA; INVOICE_EXTRACT_SCHEMA) |
| Snowpark procedures | **Registered** (all 3 live in DEV/STAGE/PROD) |
| Database role grants | **Applied** |
| Terraform applied | **Yes** (dev/stage/prod) |
| End-to-end smoke test | **Dev validated** — Apex Fiber CSVs ingested, circuits written to Snowflake + Cosmos DB |
