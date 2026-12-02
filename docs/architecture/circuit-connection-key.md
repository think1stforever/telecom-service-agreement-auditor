# Circuit ID Connection Key

> **Purpose:** Canonical cross-reference linking the same physical healthcare WAN/MAN circuit across carrier inventory, Service Order Forms (SOFs), carrier invoices, USAC RHC credits, and network QoE telemetry.  
> **DDL & Views:** [R__canonical_circuit_views.sql](../../db/migrations/R__canonical_circuit_views.sql), [030_canonical_circuit_views.sql](../../db/schema/030_canonical_circuit_views.sql)  
> **Match Scoring:** [four_way_rules.py](../../db/snowpark/procedures/four_way_rules.py) (`compute_match_confidence`)

---

## 1. Canonical Cross-Schema Join Key

The **connection key** is the normalized `CIRCUIT_ID` joining every independent data plane inside `TELECOM_AUDIT_DB_{ENV}`:

| Data Plane | Snowflake Source | Raw Field |
|---|---|---|
| **Vendor Inventory (Deployed)** | `VENDOR_INVENTORY.SERVICE_INVENTORY` | `CIRCUIT_ID` (raw carrier format, normalized in `V_CIRCUIT_INVENTORY`) |
| **Invoices (Charged)** | `INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE` & `SERVICE_AGREEMENTS.SA_INVOICE_CHARGE` | `SERVICE_ID` / `CIRCUIT_ID` |
| **Service Order Forms (Expected)** | `VENDOR_INVENTORY.SOF_CIRCUIT_INVENTORY_XREF` & `SA_SERVICE_INSTANCE` | `INVENTORY_SERVICE_ID` / `CIRCUIT_ID` |
| **USAC RHC Credits** | `USAC_RHC_SCHEMA.USAC_CREDIT` | `RELATED_CIRCUIT` / `CIRCUIT_NUMBER` |
| **Network Telemetry (Observed)** | `SERVICE_AGREEMENTS.SA_TELEMETRY_OBSERVATION` | `CIRCUIT_ID` / `NORMALIZED_CIRCUIT_ID` |

---

## 2. Normalization Contract

Carrier service identifiers arrive with inconsistent punctuation, spacing, and casing (for example, `12345-ENET-WAN`, `12345ENETWAN`, `12 345-enet-wan`). The immutable Snowflake UDF `NORMALIZE_CIRCUIT_ID()` strips all non-alphanumeric characters and uppercases the result:

```sql
NORMALIZE_CIRCUIT_ID('12345-ENET-WAN')  -->  '12345ENETWAN'
```

Inventory `CIRCUIT_ID` values remain stored in `SERVICE_INVENTORY` in their native carrier formatting for dispute traceability, while canonical views (`V_CIRCUIT_INVENTORY`, `V_INVOICE_LINE`, `V_CIRCUIT_ORDER_XREF`) normalize all keys uniformly at query time.

---

## 3. Canonical Circuit Views (`R__canonical_circuit_views.sql`)

| Object | Type | Purpose |
|---|---|---|
| `NORMALIZE_CIRCUIT_ID` | SQL UDF | Strips non-alphanumeric characters and uppercases |
| `NORMALIZE_STREET_ADDR` | JS UDF | Uppercases, truncates street line before comma, expands street and directional abbreviations |
| `V_CIRCUIT_INVENTORY` | View | Latest snapshot per normalized circuit from `SERVICE_INVENTORY` |
| `V_INVOICE_LINE` | View | LLM invoice lines enriched with normalized `CIRCUIT_ID` and header dates |
| `V_CIRCUIT_ORDER_XREF` | View | SOF-to-inventory cross-references with normalized `CIRCUIT_ID` |
| `V_CIRCUIT_MASTER` | View | One row per `CIRCUIT_ID` with presence flags (`IN_INVENTORY`, `IN_INVOICE`, `IN_SOF_XREF`) |
| `V_CIRCUIT_UNMATCHED` | View | Circuits missing from one or more planes, classified by `UNMATCHED_REASON` |
| `V_CIRCUIT_COVERAGE` | View | Aggregate coverage counts and match percentages across all planes |

### `V_CIRCUIT_UNMATCHED` Classification

| `UNMATCHED_REASON` | Meaning |
|---|---|
| `INVENTORY_ONLY` | Present in carrier inventory only; not yet billed or mapped to a Service Order |
| `INVOICE_ONLY` | Billed on invoice without inventory or SOF backing (`PHANTOM_BILLING` candidate) |
| `SOF_ONLY` | Contracted on SOF without provisioned inventory or billing |
| `MISSING_FROM_INVENTORY` | On invoices and SOF but absent from carrier inventory snapshot |
| `MISSING_FROM_INVOICE` | Active in inventory and SOF without current billing (`MISSING_BILLING` candidate) |
| `MISSING_FROM_SOF` | Active in inventory and billed with no SOF record (`UNCONTRACTED_SERVICE` candidate) |

---

## 4. Example Diagnostic Queries

```sql
-- Overall cross-plane coverage snapshot
SELECT * FROM SERVICE_AGREEMENTS.V_CIRCUIT_COVERAGE;

-- Circuits billed and inventoried without an authorizing Service Order
SELECT CIRCUIT_ID, VENDOR_SERVICE_ID, INVENTORY_MRC
FROM SERVICE_AGREEMENTS.V_CIRCUIT_UNMATCHED
WHERE UNMATCHED_REASON = 'MISSING_FROM_SOF'
ORDER BY INVENTORY_MRC DESC NULLS LAST;

-- Join inventory, billing, and observed network QoE for a circuit
SELECT
    m.CIRCUIT_ID,
    m.INVENTORY_MRC AS contracted_mrc,
    il.AMOUNT AS invoiced_amount,
    il.AMOUNT - m.INVENTORY_MRC AS variance,
    t.MEAN_QOE_SCORE,
    t.AVG_UTILIZATION_PCT
FROM SERVICE_AGREEMENTS.V_CIRCUIT_MASTER m
JOIN SERVICE_AGREEMENTS.V_INVOICE_LINE il ON il.CIRCUIT_ID = m.CIRCUIT_ID
LEFT JOIN SERVICE_AGREEMENTS.SA_TELEMETRY_OBSERVATION t ON t.NORMALIZED_CIRCUIT_ID = m.CIRCUIT_ID
ORDER BY il.INVOICE_DATE DESC;
```

---

## 5. Multi-Factor Address & Confidence Matching

When a Service Order Form lacks a provisioned carrier `CIRCUIT_ID` at signature time, linking contracted lines to deployed inventory and billing relies on normalized site addresses plus multi-attribute confidence scoring ([ADR-004](../adr/ADR-004-hybrid-extraction-and-confidence-review-gates.md)):

1. **Address Normalization:** `NORMALIZE_STREET_ADDR()` and Snowpark address component parsers (`_parse_address_components` in `sp_detect_anomalies.py`) normalize directional prefixes, street suffixes (`BLVD -> BOULEVARD`, `AVE -> AVENUE`, `RD -> ROAD`), zip anchors, and commaless addresses.
2. **Site Cardinality:** Multi-site hospital campuses frequently host 2–4 circuits (primary/secondary DIA and EVPL nodes) at one street address, so address matching alone yields `MEDIUM` or `LOW` candidate ambiguity.
3. **Weighted Match Confidence (`compute_match_confidence`):** `four_way_rules.py` scores matches across five weighted signals (`+0.40` circuit ID, `+0.20` provider, `+0.15` bandwidth, `+0.15` normalized location, `+0.10` amount tolerance) and persists the score to `SA_INVOICE_CHARGE.match_confidence` and `SA_SERVICE_INSTANCE.match_confidence`, requiring `>= 0.95` for automated closure.
