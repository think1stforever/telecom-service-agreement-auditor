# Deployment plans

Per-phase plans for taking the Service Agreements platform from branch to production. See the top-level [ROADMAP.md](../architecture/ROADMAP.md) for phase summary and gating prerequisites.

| Phase | Plan | Status |
|-------|------|--------|
| 1 | [Snowflake foundation](phase-1-snowflake-foundation.md) | Not started |
| 2 | [Azure infrastructure](phase-2-azure-infrastructure.md) | Not started |
| 3 | [Deploy + smoke test](phase-3-deploy-and-smoke-test.md) | Not started |
| 4 | [Merge + handoff](phase-4-merge-and-handoff.md) | Not started |

## Plan file conventions

Every phase plan follows the same structure so an agent can pick it up cold:

1. **Goal** — one sentence outcome.
2. **Prerequisites** — checklist of items that must be done before starting.
3. **Exit criteria** — checklist of items that must be true to declare the phase done.
4. **Steps** — ordered, each tagged either:
   - **MANUAL** — human action required, with owner role and rationale.
   - **AGENT** — automatable step with prompt and expected deliverable.
5. **Validation queries / commands** — copy-paste verification once steps complete.
6. **Risks & rollback** — what to watch and how to back out.

When executing a plan, update the per-step checkbox and the phase status in the table above.
