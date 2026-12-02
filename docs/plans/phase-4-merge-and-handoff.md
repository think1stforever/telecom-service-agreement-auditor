# Phase 4 — Merge + handoff

**Status:** Not started
**Depends on:** Phase 3 smoke test PASS
**Blocks:** None (terminal phase for v1)

## Goal

Merge the baseline release PR to `main`, mark the platform live in documentation, hand off the dispute-workflow consumer contract to its downstream team, and file the v2 backlog before context fades.

## Prerequisites

- [ ] Phase 3 exit criteria green; `docs/plans/phase-3-smoke-test-results.md` shows PASS.
- [ ] All PR review threads remain resolved (none re-opened by reviewers after the latest push).
- [ ] CI checks on the release PR are green.
- [ ] Operator has merge permission on `main` (or has identified an approver who does).
- [ ] Dependabot triage from Phase 3 Step 3.7 complete (alerts either fixed or formally accepted).

## Exit criteria

- [ ] Release PR merged to `main` with the chosen merge strategy (org default).
- [ ] Feature/integration branch deleted.
- [ ] [`ARCHITECTURE.md`](../architecture/ARCHITECTURE.md) status note updated from "implemented (v1)" to "deployed (v1)".
- [ ] [`ROADMAP.md`](../architecture/ROADMAP.md) status snapshot table updated to reflect Phase 1-4 completion.
- [ ] All tracking work items closed with deployment evidence linked.
- [ ] Dispute-workflow consumer team has the Event Hub contract document and a sample anomaly payload.
- [ ] V2 backlog filed in ADO (Cortex Document AI, severity threshold tuning, vendor expansion, multi-region).
- [ ] Severity threshold review meeting scheduled with Finance + Vendor Mgmt.

---

## Steps

### Step 4.1 — MANUAL: Final approval of the release PR

**Owner:** PR approver (per branch protection rules).

Confirm:
- Smoke test results doc (`docs/plans/phase-3-smoke-test-results.md`) is committed on the branch.
- All review threads still resolved.
- CI green.

Request approval via the PR UI; do not merge until approval lands.

### Step 4.2 — MANUAL: Merge the release PR

**Owner:** Approved merger.

```bash
gh pr merge <pr-number> --squash --delete-branch
```

Use squash unless org policy requires merge-commit. The resulting commit on `main` summarizes all constituent changes.

### Step 4.3 — AGENT: Update status notes in `ARCHITECTURE.md` and `ROADMAP.md`

**Automation Task:** Update SA platform status notes to deployed using the prompt below.

**Prompt:**
> Goal: Update two status sections to reflect that the SA platform is deployed (v1) on the date this is run.
>
> File 1 — `docs/architecture/ARCHITECTURE.md` § "Executive overview" status block:
> Replace the current "Status: implemented (v1)" callout with "Status: deployed (v1)" and update the prose so it reads:
> > **Status: deployed (v1).** All Function App handlers, the canonical Snowflake schema, the Snowpark extraction/comparison/anomaly procedures, and the Cortex Analyst semantic model are deployed and validated end-to-end against the Apex Fiber smoke test (see `docs/plans/phase-3-smoke-test-results.md`). The blob trigger on `sa_sub_ingest_contract` is enabled. Severity-threshold tuning, vendor scope expansion, and Cortex Document AI for full PDF clause extraction (v2) are tracked separately in the post-deploy backlog.
>
> File 2 — `docs/architecture/ROADMAP.md` § "Status snapshot" table:
> Update each row to reflect post-deployment state:
> - `Branch` → `main` (baseline release merged)
> - `PR` → `Merged: initial baseline PR`
> - `Snowflake account` → `Provisioned and live`
> - `Terraform applied` → `Yes`
> - `End-to-end smoke test` → `PASS — see docs/plans/phase-3-smoke-test-results.md`
>
> Constraints: do not touch any other section; do not add new sections; preserve all existing markdown link targets; no docstrings.
>
> Deliverable: 2 edited files. Confirm both paths and exact edited line ranges in your reply.

### Step 4.4 — MANUAL: Close tracking work items

**Owner:** Deploy operator (or PM).

For each linked work item:
1. Navigate to the work item in ADO.
2. Set state to **Closed** (or **Done** per the team's process).
3. Paste the merged PR URL and a link to `docs/plans/phase-3-smoke-test-results.md` in the closing comment.
4. Confirm any linked test cases are marked passing.

### Step 4.5 — AGENT: Generate dispute-workflow handoff document

**Automation Task:** Generate handoff doc for the dispute workflow team (`docs/plans/handoff-dispute-workflow.md`) using the prompt below.

**Prompt:**
> Goal: Create `docs/plans/handoff-dispute-workflow.md` — a self-contained brief the dispute-workflow consumer team can use to integrate with the SA `sa-anomalies` Event Hub.
>
> Sections:
> 1. **Context** — what SA does, what an "anomaly" is, why the consumer needs to read this stream. Reference [`ARCHITECTURE.md`](../architecture/ARCHITECTURE.md) §1 and §5.
> 2. **Event Hub coordinates** — namespace + hub name (use placeholders since these are env-specific), required Azure RBAC scope (`Azure Event Hubs Data Receiver`), partition count (2), retention (1 day; consumer must keep up).
> 3. **Payload schema** — the exact JSON shape published by `sa_sub_publish_anomaly` (read the source at [`publish_anomaly.py`](../../apps/function-app/src/functions/publish_anomaly.py) and reflect the column dump). Include sample payloads for each `anomaly_type` (PRICE_VARIANCE, UNAUTHORIZED_NRC, DUPLICATE_BILLING, MISSING_BILLING, PHANTOM_BILLING, BANDWIDTH_MISMATCH, SLA_MISMATCH, INVENTORY_DRIFT, CONTRACT_EXPIRATION, ORPHAN_CIRCUIT).
> 4. **Idempotency contract** — `event_hub_sequence_number` is the dedup key. Consumer must tolerate at-least-once delivery. The same `anomaly_id` may appear multiple times if the producer retries before sequence number is recorded back to `ANOMALIES`.
> 5. **Severity → action mapping** — placeholder table for the consumer to fill in based on their dispute SLAs (low/medium/high/critical).
> 6. **Replay strategy** — how to backfill historical anomalies if the consumer is added after the stream is live (`SELECT * FROM TELECOM_AUDIT_DB_DEV.SERVICE_AGREEMENTS.ANOMALIES WHERE detected_at > ?` via Snowflake read role).
> 7. **Open questions for the consumer team** — auth mechanism (managed identity vs SAS), retry topology, dead-letter handling.
>
> Constraints: markdown only; sample payloads must be realistic JSON (use the Apex Fiber SO from `examples/sample_service_order_extract.json` as the source of dimensional values); no docstrings.
>
> Deliverable: `docs/plans/handoff-dispute-workflow.md`. Confirm path in reply.

### Step 4.6 — AGENT: File v2 backlog as ADO tickets (or markdown)

**Automation Task:** Author v2 backlog spec (`docs/plans/v2-backlog.md`) using the prompt below.

**Prompt:**
> Goal: Create `docs/plans/v2-backlog.md` — a prioritized backlog of follow-up work that was deferred from v1.
>
> One row per item with these columns:
> - **Title** — actionable verb-led title.
> - **Priority** — P0/P1/P2 (P0 = blocks v2, P1 = quality-of-life, P2 = nice-to-have).
> - **Effort** — S/M/L (≤1 sprint / ≤1 quarter / >1 quarter).
> - **Trigger** — what condition makes this item urgent.
> - **Linked open question** — reference to ARCHITECTURE.md §10 if applicable.
>
> Items to seed (extend the agent's research with anything else found in `ARCHITECTURE.md`):
> 1. Cortex Document AI integration for full PDF clause extraction (replace the lightweight blob-metadata `raw_text` placeholder). Open question #2.
> 2. Severity threshold tuning workshop with Finance + Vendor Mgmt. Open question #3.
> 3. Vendor scope expansion beyond the v1 pilot subset. Open question #5.
> 4. Cortex prompt versioning + replay strategy for legal review. Open question #6.
> 5. Inventory feed wiring for `INVENTORY_DRIFT` and `ORPHAN_CIRCUIT` anomaly detection (currently stubbed — schema supports it, no upstream feed).
> 6. Multi-region failover (currently single-region per ROADMAP.md).
> 7. Application Insights → Grafana / Splunk export for SOC visibility.
> 8. Backfill mode for historical SO PDFs (currently `sa_sub_ingest_contract` is event-driven only).
> 9. Confidence-score-driven manual review queue (services with extraction confidence < 0.8 should park in a review state, not auto-accept).
>
> Each item should have a 1-sentence "why now or later" rationale.
>
> Constraints: markdown table; no docstrings; no auto-creation of tracking tickets (this is a spec for planning review).
>
> Deliverable: `docs/plans/v2-backlog.md`. Confirm path in reply.

### Step 4.7 — MANUAL: Schedule severity threshold review

**Owner:** Project lead.

Send calendar invite to:
- Finance lead (or designated billing-anomaly owner)
- Vendor management lead
- SA platform owner

Agenda: review the default 5%/10%/20%/critical thresholds for `delta_pct` in [`sp_detect_anomalies.py`](../../db/snowpark/procedures/sp_detect_anomalies.py) and decide whether to tighten/loosen for v1 production cutover. Capture the decision in `docs/plans/v2-backlog.md` and (if changed) raise a follow-up PR.

### Step 4.8 — MANUAL: Notify stakeholders

**Owner:** Project lead.

One-paragraph announcement to:
- Telecom Audit Portal program leadership
- Invoice MS team (informational — they should know SA is consuming their stream)
- Dispute workflow consumer team (informational + handoff doc link)
- Data platform team (informational — note the Cortex usage so they can monitor warehouse spend)

Template:
> SA v1 is live. PDF service-order ingestion → Cortex extraction → invoice anomaly detection → Event Hub publish is operational against the Apex Fiber pilot. Baseline release merged on `<date>`. Smoke test results: `<link>`. Dispute consumer handoff: `<link>`. v2 backlog: `<link>`. Questions to `<owner>`.

---

## Risks

| Risk | Mitigation |
|------|------------|
| Status update PR (Step 4.3) conflicts with branch-protection checks | Author the status update on a follow-up branch and merge as a separate small PR if needed; do not block Phase 4 closure on it. |
| Dispute workflow consumer team isn't ready to subscribe | Stream remains buffered for 1 day per Terraform `message_retention=1`. If they need more, raise a follow-up to bump retention before they go live. |
| Severity thresholds are wrong → noisy alert volume on day one | The platform writes anomalies but does not yet emit user-facing notifications. Consumer-side alerting is gated on the dispute workflow team's tuning. Acceptable to ship and iterate. |

## Rollback

A merged-to-`main` deployment is hard to revert cleanly. If a critical regression surfaces:

1. **Do not** force-push or rewrite history on `main`.
2. Open a revert PR (`gh pr create --base main --head revert/sa-v1`) restoring the prior state of the affected files.
3. If the regression is data-side (Snowflake), use `DELETE` / `TRUNCATE` on the offending tables — schema is preserved.
4. If the regression is in the Function App handlers, redeploy the previous `func azure functionapp publish` package or rollback via Azure portal "Deployment slots" if configured.

The `moved` block in Terraform means infra is unaffected by code-side rollbacks — never `terraform destroy` to fix a code regression.
