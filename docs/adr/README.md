# Architecture Decision Records (ADRs)

This directory records the authoritative architectural decisions governing the **Healthcare Telecom Service Agreement Auditor** platform across Snowflake schema topology, stream-driven orchestration, configurable rule governance, hybrid LLM extraction, and 4-way reconciliation with USAC RHC subsidies and network telemetry.

All decisions listed below are **Accepted** and implemented across `db/migrations/`, `db/schema/`, `db/snowpark/procedures/`, and `db/cortex/semantic_model.yaml`.

## ADR Index

| ADR | Title | Status | Resolves | Primary Implementation Artifacts |
|---|---|---|---|---|
| [ADR-001](ADR-001-domain-bounded-snowflake-schema-topology.md) | Domain-Bounded Snowflake Schema Topology & Governance Controls | **Accepted** | Schema split, governance log, lineage/location/dedup columns | `V1.0.61__adr_governance_confidence_and_four_way_rules.sql`, `003_tables.sql`, `semantic_model.yaml` |
| [ADR-002](ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md) | Snowflake Streams + Tasks & Single-Engine Anomaly Consolidation | **Accepted** | Event trigger strategy, temporal history capture, single engine | `V1.0.2`, `V1.0.9`, `V1.0.12`, `V1.0.35`, `sp_process_stream_anomalies.py`, `sp_detect_anomalies.py` |
| [ADR-003](ADR-003-configurable-severity-and-asymmetric-price-variance.md) | Configurable Severity Thresholds & Asymmetric Price Variance | **Accepted** | Variance thresholds, overbilling vs underbilling severity, pricing schema | `SA_RULE_CONFIG`, `four_way_rules.py` (`classify_price_variance_severity`), `V1.0.61` |
| [ADR-004](ADR-004-hybrid-extraction-and-confidence-review-gates.md) | Hybrid Extraction Architecture, Confidence Gates & Prompt Auditing | **Accepted** | PDF extraction runtime, confidence gating, match scoring, prompt auditability | `sof_analysis.py`, `sp_detect_anomalies.py` (`_PROMPT_VERSION`, `_PROMPT_HASH`), `four_way_rules.py` (`compute_match_confidence`, `evaluate_extraction_gate`) |
| [ADR-005](ADR-005-four-way-reconciliation-usac-and-telemetry-integration.md) | Four-Way Reconciliation, USAC RHC Audit & Telemetry Integration | **Accepted** | Telemetry schema wiring, 4-way rules, USAC RHC reimbursement rules | `SA_TELEMETRY_OBSERVATION`, `four_way_rules.py`, [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe) |
