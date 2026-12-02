# Contract Store Snowflake-Native Architecture Specification

_Commercial Intelligence, Contract Extraction, Inventory Reconciliation, Invoice Validation, and Anomaly Detection_

**Version 1.0 | Reference Specification**

> [!NOTE]
> **Implementation Mapping (`ADR-001` – `ADR-005`):** This specification served as the foundational blueprint for the platform. All architectural trade-offs and governance controls defined here have been reconciled and implemented in [`docs/adr/`](../adr/README.md):
> - **Schema Topology ([ADR-001](../adr/ADR-001-domain-bounded-snowflake-schema-topology.md)):** Implemented as four domain-bounded schemas (`SERVICE_AGREEMENTS`, `VENDOR_INVENTORY`, `USAC_RHC_SCHEMA`, `INVOICE_EXTRACT_SCHEMA`) in `TELECOM_AUDIT_DB_{ENV}` with `DATA_QUALITY_EXCEPTION` and additive lineage/location/confidence columns (`V1.0.61`).
> - **Automation & Engine ([ADR-002](../adr/ADR-002-snowflake-streams-tasks-and-single-engine-consolidation.md)):** Implemented via Snowflake Streams + Tasks (`INVOICES_REF_ANOMALY_TASK` -> `SP_PROCESS_STREAM_ANOMALIES`) and synchronous `_HISTORY` versioning in a single unified Snowpark engine.
> - **Thresholds & Pricing ([ADR-003](../adr/ADR-003-configurable-severity-and-asymmetric-price-variance.md)):** Implemented via `SA_RULE_CONFIG` (`5%/15%/30%/50%`), asymmetric overbilling/underbilling severity (`classify_price_variance_severity`), and flat `MRC`/`NRC` + `CHARGE_TYPE`.
> - **Extraction & Confidence ([ADR-004](../adr/ADR-004-hybrid-extraction-and-confidence-review-gates.md)):** Implemented via hybrid Azure DI/OpenAI + Cortex `COMPLETE`, weighted match confidence (`>= 0.95`), extraction confidence gates (`< 0.95`), and pinned prompt hashing (`_PROMPT_VERSION = "v2.0.0"`).
> - **4-Way & Telemetry ([ADR-005](../adr/ADR-005-four-way-reconciliation-usac-and-telemetry-integration.md)):** Implemented via `SA_TELEMETRY_OBSERVATION` wired to [`healthcare-network-qoe`](https://github.com/think1stforever/healthcare-network-qoe) and `four_way_rules.py` (`INVENTORY_DRIFT`, `DISCONNECTED_STILL_BILLED`, `IDLE_CIRCUIT`, `SLA_MISMATCH`, and USAC RHC rules).


## 1. Executive Summary

This specification defines a Snowflake-native implementation pattern for Contract Store Commercial Intelligence. The platform ingests carrier Service Order Forms, carrier inventory dumps, invoices, ServiceNow/CMDB records, and Network Telemetry telemetry to create a canonical service-instance control plane. The purpose is to detect commercial, inventory, lifecycle, and operational anomalies by comparing expected state, deployed state, charged state, and observed state.

The Service Order Form establishes expected state and contracted pricing. Carrier inventory establishes deployed state. Carrier invoices establish charged state. Telemetry establishes observed operational state. Anomaly detection identifies where these states diverge.


| Source | Primary Question | Trust Level | Role in Anomaly Detection |
| --- | --- | --- | --- |
| Service Order Form / Contract | What did we buy and approve? | Highest | Expected commercial and technical state |
| Carrier Inventory Dump | What does the carrier report as installed? | Medium | Deployed/provisioned state |
| Carrier Invoice | What are we being charged for? | Lowest | Charged/billed state |
| ServiceNow / CMDB / Contract Store Inventory | What do we believe we operate? | Medium/High | Enterprise inventory state |
| Network Telemetry / Monitoring | Is the service active and useful? | Operational | Observed usage and health state |


## 2. Target Architecture

```
Carrier PDFs / Contracts        Carrier Inventory Dumps        Carrier Invoices
        |                                  |                         |
        v                                  v                         v
Snowflake Internal/External Stages   Raw Landing Tables        Raw Invoice Tables
        |                                  |                         |
        v                                  v                         v
Cortex Document AI / AISQL       Normalization Pipelines     Invoice Parsing
        |                                  |                         |
        v                                  v                         v
Raw JSON VARIANT Tables  --->  Canonical Commercial Model  <---  Billing Facts
                                      |
                                      v
                       Canonical Service Instance / Digital Twin
                                      |
                         +------------+------------+
                         |                         |
                         v                         v
                 Anomaly Detection           AI / Agent Layer
                         |
                         v
                  Remediation Workflow
```


## 3. Logical Data Model

The model centers on CONTRACT_STORE_SERVICE_INSTANCE. This is the digital twin of a contracted network service and links order forms, carrier inventory, invoices, internal inventory, and telemetry.

```
CONTRACT_STORE_DOCUMENT
     |
     v
CONTRACT_STORE_SERVICE_ORDER
     |
     v
CONTRACT_STORE_ORDER_SERVICE  <----> CONTRACT_STORE_LOCATION
     |
     v
CONTRACT_STORE_SERVICE_INSTANCE
  |        |         |          |
  v        v         v          v
INVOICE  INVENTORY  CMDB      TELEMETRY
  \        |         |          /
   \       |         |         /
        CONTRACT_STORE_ANOMALY
```


| Entity | Purpose | Grain |
| --- | --- | --- |
| CONTRACT_STORE_DOCUMENT | Stores original document metadata and raw extraction results. | One row per source document |
| CONTRACT_STORE_SERVICE_ORDER | Represents an executed carrier order or contract amendment. | One row per service order |
| CONTRACT_STORE_ORDER_SERVICE | Represents each contracted service line from an order form. | One row per ordered service |
| CONTRACT_STORE_LOCATION | Normalized service address/site/location table. | One row per unique location |
| CONTRACT_STORE_PRICING_COMPONENT | Decomposes recurring and non-recurring charges. | One row per charge component |
| CONTRACT_STORE_SERVICE_INSTANCE | Canonical digital twin linking contract, inventory, invoice, and telemetry. | One row per logical service/circuit |
| CONTRACT_STORE_CARRIER_INVENTORY | Carrier-provided inventory snapshots. | One row per inventory record per snapshot |
| CONTRACT_STORE_INVOICE_CHARGE | Carrier invoice charge lines. | One row per charge line |
| CONTRACT_STORE_TELEMETRY_OBSERVATION | Operational observations from Network Telemetry/monitoring. | One row per observation or aggregate interval |
| CONTRACT_STORE_ANOMALY | Detected divergence between expected, deployed, charged, and observed states. | One row per anomaly event |


## 4. Physical Snowflake Schema

Recommended Snowflake schemas:


| Schema | Purpose |
| --- | --- |
| CONTRACT_STORE_RAW | Raw landed documents, raw JSON, raw invoices, raw inventory files. |
| CONTRACT_STORE_CORE | Canonical normalized model. |
| CONTRACT_STORE_MART | Analytics-ready dimensional marts and views. |
| CONTRACT_STORE_AI | AI extraction prompts, model outputs, embeddings, agent context, and semantic views. |
| CONTRACT_STORE_GOV | Data quality, lineage, controls, audit, and exception tracking. |

```sql
CREATE DATABASE IF NOT EXISTS CONTRACT_STORE;
CREATE SCHEMA IF NOT EXISTS CONTRACT_STORE.RAW;
CREATE SCHEMA IF NOT EXISTS CONTRACT_STORE.CORE;
CREATE SCHEMA IF NOT EXISTS CONTRACT_STORE.MART;
CREATE SCHEMA IF NOT EXISTS CONTRACT_STORE.AI;
CREATE SCHEMA IF NOT EXISTS CONTRACT_STORE.GOV;
```


## 5. Core DDL

```sql
CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_DOCUMENT (
  DOCUMENT_ID STRING NOT NULL,
  DOCUMENT_HASH STRING,
  PROVIDER STRING,
  DOCUMENT_TYPE STRING,
  FILE_NAME STRING,
  SOURCE_URI STRING,
  LOAD_TS TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP(),
  EXTRACTED_JSON VARIANT,
  EXTRACTION_STATUS STRING,
  EXTRACTION_CONFIDENCE FLOAT,
  PRIMARY KEY (DOCUMENT_ID)
);

CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_SERVICE_ORDER (
  ORDER_ID STRING NOT NULL,
  DOCUMENT_ID STRING,
  PROVIDER STRING,
  CUSTOMER STRING,
  SO_NUMBER STRING,
  ORDER_TYPE STRING,
  EFFECTIVE_DATE DATE,
  TERM_MONTHS NUMBER(5,0),
  TOTAL_MRC NUMBER(18,2),
  TOTAL_NRC NUMBER(18,2),
  CONTRACT_REFERENCE STRING,
  CREATED_TS TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP(),
  PRIMARY KEY (ORDER_ID)
);

CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_LOCATION (
  LOCATION_ID STRING NOT NULL,
  SITE_NAME STRING,
  ADDRESS_RAW STRING,
  ADDRESS_LINE_1 STRING,
  FLOOR STRING,
  CITY STRING,
  STATE STRING,
  ZIP STRING,
  LATITUDE FLOAT,
  LONGITUDE FLOAT,
  NORMALIZED_ADDRESS_KEY STRING,
  PRIMARY KEY (LOCATION_ID)
);

CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_ORDER_SERVICE (
  SERVICE_ID STRING NOT NULL,
  ORDER_ID STRING NOT NULL,
  SERVICE_SEQUENCE NUMBER(10,0),
  SERVICE_FAMILY STRING,
  PRODUCT_TYPE STRING,
  BANDWIDTH_MBPS NUMBER(18,2),
  SLA_PERCENT NUMBER(8,5),
  TERM_MONTHS NUMBER(5,0),
  MRC NUMBER(18,2),
  NRC NUMBER(18,2),
  INSTALL_LEAD_DAYS NUMBER(10,0),
  HANDOFF_A STRING,
  HANDOFF_Z STRING,
  CONNECTOR STRING,
  IP_BLOCK STRING,
  LOCATION_A_ID STRING,
  LOCATION_Z_ID STRING,
  SOURCE_PAGE NUMBER(10,0),
  EXTRACTION_CONFIDENCE FLOAT,
  PRIMARY KEY (SERVICE_ID)
);

CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_PRICING_COMPONENT (
  PRICING_ID STRING NOT NULL,
  SERVICE_ID STRING NOT NULL,
  CHARGE_TYPE STRING,
  CHARGE_CATEGORY STRING,
  OFFICIAL_AMOUNT NUMBER(18,2),
  BILLING_FREQUENCY STRING,
  EFFECTIVE_START DATE,
  EFFECTIVE_END DATE,
  SOURCE_DOCUMENT_ID STRING,
  PRIMARY KEY (PRICING_ID)
);
```

```sql
CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_SERVICE_INSTANCE (
  INSTANCE_ID STRING NOT NULL,
  SERVICE_ID STRING,
  PROVIDER STRING,
  CIRCUIT_ID STRING,
  BILLING_ACCOUNT STRING,
  INVENTORY_ID STRING,
  CMDB_CI_ID STRING,
  PRODUCT_TYPE STRING,
  BANDWIDTH_MBPS NUMBER(18,2),
  CONTRACT_MRC NUMBER(18,2),
  CONTRACT_NRC NUMBER(18,2),
  INVENTORY_STATUS STRING,
  SERVICE_STATUS STRING,
  INSTALL_DATE DATE,
  ACCEPTANCE_DATE DATE,
  DISCONNECT_DATE DATE,
  LOCATION_A_ID STRING,
  LOCATION_Z_ID STRING,
  MATCH_CONFIDENCE FLOAT,
  CREATED_TS TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP(),
  UPDATED_TS TIMESTAMP_NTZ,
  PRIMARY KEY (INSTANCE_ID)
);

CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_CARRIER_INVENTORY (
  INVENTORY_RECORD_ID STRING NOT NULL,
  SNAPSHOT_DATE DATE,
  PROVIDER STRING,
  CIRCUIT_ID STRING,
  BILLING_ACCOUNT STRING,
  PRODUCT_TYPE STRING,
  BANDWIDTH_MBPS NUMBER(18,2),
  LOCATION_A_RAW STRING,
  LOCATION_Z_RAW STRING,
  STATUS STRING,
  INSTALL_DATE DATE,
  DISCONNECT_DATE DATE,
  RAW_RECORD VARIANT,
  PRIMARY KEY (INVENTORY_RECORD_ID)
);

CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_INVOICE_CHARGE (
  INVOICE_CHARGE_ID STRING NOT NULL,
  PROVIDER STRING,
  INVOICE_NUMBER STRING,
  BILLING_ACCOUNT STRING,
  BILLING_PERIOD_START DATE,
  BILLING_PERIOD_END DATE,
  CIRCUIT_ID STRING,
  CHARGE_DESCRIPTION STRING,
  CHARGE_TYPE STRING,
  BILLED_AMOUNT NUMBER(18,2),
  SERVICE_ID STRING,
  INSTANCE_ID STRING,
  MATCH_CONFIDENCE FLOAT,
  RAW_RECORD VARIANT,
  PRIMARY KEY (INVOICE_CHARGE_ID)
);

CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_ANOMALY (
  ANOMALY_ID STRING NOT NULL,
  DETECTED_TS TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP(),
  ANOMALY_TYPE STRING,
  SEVERITY STRING,
  PROVIDER STRING,
  SERVICE_ID STRING,
  INSTANCE_ID STRING,
  INVOICE_CHARGE_ID STRING,
  EXPECTED_VALUE STRING,
  ACTUAL_VALUE STRING,
  VARIANCE_AMOUNT NUMBER(18,2),
  VARIANCE_PERCENT NUMBER(18,4),
  DETECTION_RULE STRING,
  STATUS STRING DEFAULT 'OPEN',
  ASSIGNED_TO STRING,
  PRIMARY KEY (ANOMALY_ID)
);
```


## 6. JSON Schema for Document AI Extraction

The Document AI extraction output should conform to this canonical structure. The extraction layer can retain vendor-specific fields, but the canonical fields below are required for matching and anomaly detection.

```json
{
  "document": {
    "document_id": "string",
    "document_type": "service_order_form",
    "provider": "string",
    "customer": "string",
    "so_number": "string",
    "order_type": "string",
    "effective_date": "date",
    "term_months": 60,
    "source_file_name": "string",
    "confidence": 0.0
  },
  "order_summary": {
    "ethernet_nrc": 0.00,
    "ethernet_mrc": 0.00,
    "internet_nrc": 0.00,
    "internet_mrc": 0.00,
    "total_nrc": 0.00,
    "total_mrc": 0.00
  },
  "services": [
    {
      "service_sequence": 1,
      "service_family": "Ethernet|Internet|DIA|EVPL|Dark Fiber|Other",
      "product_type": "string",
      "bandwidth_mbps": 1000,
      "mrc": 0.00,
      "nrc": 0.00,
      "service_level": "99.999%",
      "install_lead_time_days": 180,
      "handoff_a": "string",
      "handoff_z": "string",
      "connector": "string",
      "ip_block": "string",
      "location_a": { "address_raw": "string" },
      "location_z": { "address_raw": "string" },
      "source_page": 1,
      "field_confidence": {}
    }
  ]
}
```


## 7. Cortex / Document AI Extraction Specification


| Extraction Target | Required? | Notes |
| --- | --- | --- |
| Provider | Yes | Normalize vendor aliases such as Regional Fiber Networks LLC, Regional Fiber, Metro Fiber Telecom. |
| SO Number | Yes | Primary order identifier. |
| Order Type | Yes | New, Change, Disconnect, Renewal, Amendment. |
| Term Months | Yes | Used for expiration and term-violation anomalies. |
| Product Type | Yes | Must preserve exact carrier language and normalized product family. |
| Bandwidth Mbps | Yes | Normalize 100Mbps, 1Gbps, 5Gbps into numeric Mbps. |
| MRC/NRC | Yes | Decimals; no currency symbols in numeric field. |
| SLA | Yes | Normalize 99.999% into numeric and string variants. |
| Locations A/Z | Yes | Capture raw and normalized address. Internet-only services may lack Z location. |
| Handoff/Connector/IP Block | When present | Useful for provisioning and inventory drift. |
| Source Page | Yes | Required for auditability and human review. |
| Confidence | Yes | Field-level confidence where possible. |

```
Example extraction instruction:
Extract all service lines from this carrier service order form. Return only valid JSON following the Contract Store service order schema. Preserve source page numbers and field-level confidence. Normalize bandwidth to Mbps, money to decimal numbers, SLA to percent, and location addresses into raw A/Z address objects. Reconcile service totals to the order summary and mark extraction_status as NEEDS_REVIEW if totals do not match.
```


## 8. Matching Logic: Service Order to Inventory to Invoice


| Match Dimension | Service Order | Inventory | Invoice | Weight |
| --- | --- | --- | --- | --- |
| Provider | Provider | Provider | Provider | High |
| Circuit ID | Often absent at order time | Circuit ID | Circuit ID | Highest when present |
| Billing Account | Sometimes present | Sometimes present | Billing account | High |
| Location A/Z | Contract locations | Provisioned locations | Service address | High |
| Product Type | Contract product | Provisioned product | Billed product | Medium |
| Bandwidth | Contract bandwidth | Provisioned bandwidth | Billed bandwidth | High |
| MRC | Contract MRC | Not reliable | Billed amount | High for invoice validation |
| Term/Date | Effective/term | Install/disconnect | Billing period | Medium |


Recommended match scoring:

```
+40 exact circuit_id match
+20 provider match
+15 billing_account match
+15 normalized location match
+10 bandwidth match
+10 product family match
+10 MRC within tolerance
-25 disconnected inventory with active billing
-25 billed charge with no contract candidate

>=80: Auto-match
60-79: Probable match, review queue
<60: Unmatched / anomaly candidate
```


## 9. Anomaly Detection Framework


| Anomaly Type | Expected State | Compared To | Detection Logic | Severity |
| --- | --- | --- | --- | --- |
| Overbilling | Contract MRC/NRC | Invoice amount | Invoice amount > contract amount beyond tolerance. | High |
| Unauthorized NRC | Contract NRC | Invoice NRC | Invoice contains NRC not authorized by order. | High |
| Duplicate Billing | Single charge per service/period | Invoice lines | Multiple recurring charges for same service and period. | High |
| Missing Billing | Active accepted service | Invoice | Contracted active service has no invoice charge. | Medium |
| Phantom Billing | No contract service | Invoice | Invoice line cannot be tied to any contract or inventory. | High |
| Inventory Drift | Contract product/bandwidth/location | Carrier inventory | Provisioned state differs from ordered state. | Medium |
| SLA Drift | Contract SLA | Inventory or carrier data | SLA is lower than contracted SLA. | High |
| Orphan Inventory | No expected service | Carrier inventory | Inventory record exists without contract. | Medium |
| Ghost Circuit | Contract exists | Inventory | Ordered service never appears in inventory after lead time. | Medium |
| Disconnected Still Billed | Disconnected inventory | Invoice | Disconnected service continues billing after grace period. | Critical |
| Idle Circuit | Active service | Telemetry | Circuit active and billed but no traffic/usage. | Medium |
| Expired Contract Billing | Term end date | Invoice period | Billing continues beyond contract term without renewal. | High |


Example SQL: overbilling anomalies

```sql
INSERT INTO CONTRACT_STORE.CORE.CONTRACT_STORE_ANOMALY (
  ANOMALY_ID, ANOMALY_TYPE, SEVERITY, PROVIDER, SERVICE_ID, INSTANCE_ID,
  INVOICE_CHARGE_ID, EXPECTED_VALUE, ACTUAL_VALUE, VARIANCE_AMOUNT,
  VARIANCE_PERCENT, DETECTION_RULE, STATUS
)
SELECT
  UUID_STRING(), 'OVERBILLING', 'HIGH', i.PROVIDER, s.SERVICE_ID, si.INSTANCE_ID,
  i.INVOICE_CHARGE_ID,
  TO_VARCHAR(s.MRC), TO_VARCHAR(i.BILLED_AMOUNT),
  i.BILLED_AMOUNT - s.MRC,
  CASE WHEN s.MRC = 0 THEN NULL ELSE (i.BILLED_AMOUNT - s.MRC) / s.MRC END,
  'INVOICE_MRC_GT_CONTRACT_MRC', 'OPEN'
FROM CONTRACT_STORE.CORE.CONTRACT_STORE_INVOICE_CHARGE i
JOIN CONTRACT_STORE.CORE.CONTRACT_STORE_SERVICE_INSTANCE si ON i.INSTANCE_ID = si.INSTANCE_ID
JOIN CONTRACT_STORE.CORE.CONTRACT_STORE_ORDER_SERVICE s ON si.SERVICE_ID = s.SERVICE_ID
WHERE i.CHARGE_TYPE = 'MRC'
  AND i.BILLED_AMOUNT > s.MRC + 1.00;
```


## 10. Dynamic Tables, Streams, and Tasks

Use Snowflake-native automation to keep the canonical model and anomaly results current. Raw files land in stages; extraction results are stored in CONTRACT_STORE_DOCUMENT; dynamic tables normalize data; tasks run anomaly detection on a defined schedule.


| Pipeline Object | Purpose |
| --- | --- |
| Stage | Holds PDFs, invoices, inventory dumps, and supporting documents. |
| Raw Table | Stores landing metadata and unmodified parsed JSON/CSV/XML. |
| Stream | Detects new raw records requiring transformation. |
| Dynamic Table | Maintains normalized service orders, services, invoices, and inventory views. |
| Task | Runs extraction, matching, anomaly detection, and data quality checks. |
| Semantic View | Provides business-friendly AI and analyst access. |

```sql
CREATE OR REPLACE DYNAMIC TABLE CONTRACT_STORE.MART.SERVICE_INSTANCE_CURRENT
TARGET_LAG = '1 hour'
WAREHOUSE = TELECOM_AUDIT_WH_M
AS
SELECT
  si.INSTANCE_ID,
  si.PROVIDER,
  si.CIRCUIT_ID,
  os.PRODUCT_TYPE,
  os.BANDWIDTH_MBPS,
  os.MRC AS CONTRACT_MRC,
  MAX(ic.BILLING_PERIOD_END) AS LAST_BILLED_PERIOD,
  SUM(CASE WHEN ic.CHARGE_TYPE='MRC' THEN ic.BILLED_AMOUNT ELSE 0 END) AS LAST_MRC_BILLED
FROM CONTRACT_STORE.CORE.CONTRACT_STORE_SERVICE_INSTANCE si
LEFT JOIN CONTRACT_STORE.CORE.CONTRACT_STORE_ORDER_SERVICE os ON si.SERVICE_ID = os.SERVICE_ID
LEFT JOIN CONTRACT_STORE.CORE.CONTRACT_STORE_INVOICE_CHARGE ic ON si.INSTANCE_ID = ic.INSTANCE_ID
GROUP BY 1,2,3,4,5,6;
```


## 11. ServiceNow / CMDB Integration Model

ServiceNow should be treated as the operational system of record for enterprise configuration items and lifecycle workflow, not as the authoritative pricing source. Contract Store should link CMDB CIs to service instances and expose anomalies back to ServiceNow for remediation workflow.


| ServiceNow Object | Contract Store Mapping | Usage |
| --- | --- | --- |
| cmdb_ci_network_circuit or equivalent CI | CONTRACT_STORE_SERVICE_INSTANCE.CMDB_CI_ID | Operational inventory correlation |
| Vendor / Company | PROVIDER | Carrier normalization |
| Location | CONTRACT_STORE_LOCATION | Site matching and normalization |
| Contract / Entitlement | CONTRACT_STORE_SERVICE_ORDER | Contract metadata cross-reference |
| Incident / Task / Case | CONTRACT_STORE_ANOMALY | Remediation workflow and assignment |


## 12. Network Telemetry Integration

Network Telemetry provide operational evidence that a service is active, impaired, idle, redundant, or unused. This enriches commercial anomalies with operational impact and prioritization.


| Telemetry Signal | Contract Store Use |
| --- | --- |
| Availability / reachability | Detect disconnected, failed, or unused circuits still billed. |
| Traffic volume | Identify idle or underutilized circuits. |
| QoE score | Prioritize circuits with commercial anomalies and poor experience. |
| Incident correlation | Quantify operational impact of carrier services. |
| Route diversity / path metadata | Validate redundancy and risk assumptions. |

```sql
CREATE OR REPLACE TABLE CONTRACT_STORE.CORE.CONTRACT_STORE_TELEMETRY_OBSERVATION (
  OBSERVATION_ID STRING NOT NULL,
  INSTANCE_ID STRING,
  CIRCUIT_ID STRING,
  OBSERVATION_TS TIMESTAMP_NTZ,
  OBSERVATION_WINDOW_MINUTES NUMBER(10,0),
  QOE_SCORE NUMBER(8,4),
  AVAILABILITY_PERCENT NUMBER(8,4),
  RX_BYTES NUMBER(38,0),
  TX_BYTES NUMBER(38,0),
  INCIDENT_COUNT NUMBER(10,0),
  SOURCE_SYSTEM STRING,
  RAW_RECORD VARIANT,
  PRIMARY KEY (OBSERVATION_ID)
);
```


## 13. AI / Agentic Roadmap


| Capability | Description | Phase |
| --- | --- | --- |
| Document extraction | Extract service orders, amendments, invoices, and carrier notices. | 1 |
| Natural language analytics | Ask questions over contracts, inventory, invoices, and anomalies. | 2 |
| Savings opportunity agent | Estimate savings and prioritize remediation. | 3 |
| Contract renewal advisor | Identify expiring services, benchmark pricing, and recommend actions. | 3 |
| Remediation workflow agent | Draft carrier disputes and ServiceNow tasks with supporting evidence. | 4 |
| Optimization agent | Recommend disconnects, consolidations, or bandwidth changes based on telemetry. | 4 |


| Example User Question | Required Data |
| --- | --- |
| Show all fiber WAN circuits billed above contract rates. | Order services + invoice charges + match table |
| Which disconnected services are still billing? | Inventory status + invoice charges |
| Which circuits are active but have no telemetry? | Service instances + telemetry observations |
| What is the annual savings opportunity by carrier? | Anomalies + invoice charges + contract pricing |
| Which contracts expire within 12 months? | Service orders + term/effective dates |


## 14. Data Quality and Governance Controls


| Control | Rule |
| --- | --- |
| Document hash uniqueness | Prevent duplicate ingestion of the same PDF. |
| Order summary reconciliation | Sum of extracted service MRC/NRC must equal order summary totals. |
| Required field completeness | Provider, SO number, product, bandwidth, MRC, and location must exist. |
| Confidence threshold | Fields below threshold route to review. |
| Address normalization | All addresses receive normalized keys and optional geocodes. |
| Match confidence | No automated anomaly closure unless match confidence meets threshold. |
| Lineage preservation | Every canonical record must reference source document/page or raw record. |

```sql
CREATE OR REPLACE TABLE CONTRACT_STORE.GOV.DATA_QUALITY_EXCEPTION (
  EXCEPTION_ID STRING NOT NULL,
  DETECTED_TS TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP(),
  OBJECT_TYPE STRING,
  OBJECT_ID STRING,
  RULE_NAME STRING,
  SEVERITY STRING,
  DESCRIPTION STRING,
  STATUS STRING DEFAULT 'OPEN',
  PRIMARY KEY (EXCEPTION_ID)
);
```


## 15. Implementation Roadmap


| Phase | Scope | Deliverables |
| --- | --- | --- |
| Phase 1 | Service Order ingestion and extraction | Stages, document table, JSON schema, extraction prompts, review queue. |
| Phase 2 | Canonical contract model | Service order, order service, location, pricing tables and DQ checks. |
| Phase 3 | Invoice integration | Invoice charge model, matching logic, overbilling and NRC anomalies. |
| Phase 4 | Carrier inventory integration | Inventory snapshots, service instance matching, drift anomalies. |
| Phase 5 | ServiceNow integration | CMDB correlation and remediation workflow. |
| Phase 6 | Network Telemetry integration | Telemetry-driven idle/disconnected/utilization anomalies. |
| Phase 7 | AI/agent layer | Semantic views, question answering, savings agent, renewal advisor. |


## 16. Engineering Backlog Epics


| Epic | Acceptance Criteria |
| --- | --- |
| Document ingestion | PDFs land in Snowflake stage; metadata and hash captured; duplicates prevented. |
| Document AI extraction | Service order fields extracted into canonical JSON with confidence and source page. |
| Canonical model | Core tables populated and DQ rules executed. |
| Invoice matching | Invoice lines matched to service instances with confidence score. |
| Inventory matching | Carrier inventory records matched to contracted services and service instances. |
| Anomaly detection | Initial rule set populates CONTRACT_STORE_ANOMALY and avoids duplicate open anomalies. |
| Analyst mart | Views expose carrier, site, MRC, NRC, anomaly, and savings metrics. |
| AI readiness | Semantic views and trusted context enable natural language analysis. |


## 17. Success Metrics


| Metric | Target |
| --- | --- |
| Service order ingestion coverage | 100% of official service order forms loaded. |
| Extraction reconciliation | >= 95% pass rate after human review cycle. |
| Invoice match rate | >= 85% auto-match, increasing over time. |
| Open anomaly aging | Tracked by severity and carrier. |
| Validated savings opportunity | Monthly dollar value by carrier/category. |
| Time to detect billing issue | Reduced from manual cycle to automated daily/weekly detection. |
| Commercial source of truth adoption | Contract Store canonical model used for reporting and dispute evidence. |


## 18. Key Design Principle

Do not build the model around PDFs, invoices, or carrier-specific file formats. Build it around the canonical service instance. Then attach contracts, inventory, invoices, CMDB records, and telemetry as evidence sources around that service instance.

This gives Contract Store the same architectural pattern as Network Telemetry: signals become context, context enables correlation, and correlation enables intelligence.
