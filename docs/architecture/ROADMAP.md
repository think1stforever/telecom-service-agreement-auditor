# Platform Evolution Roadmap

This roadmap tracks implemented architectural capabilities across `TELECOM_AUDIT_DB_{DEV,STAGE,PROD}` and upcoming ecosystem extensions.

All foundational architectural decisions and specification controls have been finalized in [Architecture Decision Records (ADR-001 through ADR-005)](../adr/README.md).

---

## Implemented Core Platform (v1 – v2 Baseline)

| Capability | Status | Governing ADR / Artifacts |
|---|---|---|
| **Domain-Bounded 4-Schema Topology** | **Implemented** | [ADR-001](../adr/ADR-001-domain-bounded-snowflake-schema-topology.md) · `SERVICE_AGREEMENTS`, `VENDOR_INVENTORY`, `USAC_RHC_SCHEMA`, `INVOICE_EXTRACT_SCHEMA` |
| **Governance Exception Queue & Lineage** | **Implemented** | [ADR-001](../adr/ADR-001-domain-bounded-snowflake-schema-topology.md) · `DATA_QUALITY_EXCEPTION`, `document_hash`, `normalized_address_key`, `latitude`/`longitude`, `raw_record` (`V1.0.61`) |
| **Snowflake Streams + Tasks & Single Engine** | **Implemented** | [ADR-002](../adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md) · `INVOICES_REF_STREAM`, `LLM_INVOICE_*_STREAM`, `INVOICES_REF_ANOMALY_TASK`, synchronous `_HISTORY` tables |
| **Configurable Rule Thresholds & Asymmetric Variance** | **Implemented** | [ADR-003](../adr/ADR-003-configurable-severity-and-asymmetric-price-variance.md) · `SA_RULE_CONFIG` (`5%/15%/30%/50%`), `classify_price_variance_severity`, `billing_direction` |
| **Hybrid PDF Extraction & Confidence Gates** | **Implemented** | [ADR-004](../adr/ADR-004-hybrid-extraction-and-confidence-review-gates.md) · Document Intelligence + Azure OpenAI + Cortex `COMPLETE`, `compute_match_confidence` (`>= 0.95`), `evaluate_extraction_gate` (`< 0.95`), prompt hashing (`v2.0.0`) |
| **Four-Way Reconciliation & USAC RHC Audit** | **Implemented** | [ADR-005](../adr/ADR-005-four-way-reconciliation-usac-and-telemetry-integration.md) · `SA_TELEMETRY_OBSERVATION`, `four_way_rules.py` (`INVENTORY_DRIFT`, `DISCONNECTED_STILL_BILLED`, `IDLE_CIRCUIT`, `SLA_MISMATCH`, USAC rules), [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe) seam |
| **Historical Trailing 12-Month Ledger** | **Implemented (Opt-In)** | `SA_HIST_*` ledger, Blob lease coordination, Entra-scoped pseudonymized API (`historical_line_item_scan.py`) |
| **Multi-Env CI/CD & Offline Verification** | **Implemented** | `.github/workflows/` (`ci.yml`, `deploy_snowflake_schema.yml`, `deploy_function_app.yml`, `release_function_app.yml`, `terraform_*.yml`) |

---

## Forward Roadmap (Platform Extensions)

### 1. ServiceNow / CMDB Bidirectional Write-Back
- Correlate `SA_SERVICE_INSTANCE.cmdb_ci_id` with enterprise `cmdb_ci_network_circuit` configuration items.
- Route high/critical `ANOMALIES` rows directly into ServiceNow incidents/tasks with pre-attached SOF, invoice, and QoE evidence bundles.

### 2. Automated Carrier Dispute & Credit Memo Workflow
- Add outbound carrier dispute connectors consuming `sa-anomalies` Event Hub messages to file standardized billing dispute packets and track credit-memo recovery against original `anomaly_id` records.

### 3. Automated `healthcare-network-qoe` Sync Task
- Deploy a scheduled cross-database Snowflake Task syncing 5-minute link features (`QOE_LIVE_FEAT_SDWAN_LINK_5M`) and composite scores (`QOE_DASHBOARD_LIVE_SCORE`) from `HEALTH_OPS_DB.STG_OBSERVE` into `SA_TELEMETRY_OBSERVATION` on an automated cadence.

### 4. Multi-Region Active-Active Resilience
- Extend Terraform root modules (`infra/terraform/environments/`) and Event Hub / Cosmos DB replication topologies for multi-region failover across healthcare enterprise regions.

### 5. Agentic Renewal & Network Optimization Advisor
- Leverage Cortex Analyst (`db/cortex/semantic_model.yaml`) and historical telemetry/billing trends to recommend circuit right-sizing, dark-fiber consolidation, and 90-day renewal negotiations ahead of MSA auto-renewal windows.
