# Circuit ID Connection Key

**Overview** — foundational cross-reference enabling line-item anomaly detection across Apex Fiber inventory, service orders, and invoices.

---

## What it is

The **connection key** is a canonical `CIRCUIT_ID` that links the same physical network circuit across three independently-ingested data sets:

| Data set | Snowflake source | Raw field |
|---|---|---|
| **Vendor inventory** | `VENDOR_INVENTORY.SERVICE_INVENTORY` | `CIRCUIT_ID` (raw vendor format — normalized at query time in `V_CIRCUIT_INVENTORY`) |
| **Invoices** | `INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE` | `SERVICE_ID` (normalized on read) |
| **Service Order Forms (SOF)** | `VENDOR_INVENTORY.SOF_CIRCUIT_INVENTORY_XREF` | `INVENTORY_SERVICE_ID` (normalized on read) |

---

## Normalization

Carrier IDs arrive in inconsistent formats — `12345-ENET-AFN`, `12345ENETAFN`, `12 345-enet-afn`. A Snowflake UDF strips all non-alphanumeric characters and uppercases the result:

```sql
NORMALIZE_CIRCUIT_ID('12345-ENET-AFN')  →  '12345ENETAFN'
```

Inventory `CIRCUIT_ID` values are stored in `SERVICE_INVENTORY` in raw vendor format (e.g., `12345-ENET-AFN`). All three sources are normalized at query time via `NORMALIZE_CIRCUIT_ID()` inside the canonical views (`V_CIRCUIT_INVENTORY`, `V_INVOICE_LINE`, `V_CIRCUIT_ORDER_XREF`).

---

## Snowflake objects (`030_canonical_circuit_views.sql`)

| Object | Type | Purpose |
|---|---|---|
| `NORMALIZE_CIRCUIT_ID` | UDF | Strips non-alphanumeric, uppercases |
| `NORMALIZE_STREET_ADDR` | UDF | Uppercases, strips after first comma, expands abbreviations — used for SOF ↔ inventory address matching |
| `V_CIRCUIT_INVENTORY` | View | Latest snapshot per circuit from `SERVICE_INVENTORY` |
| `V_INVOICE_LINE` | View | Invoice lines enriched with normalized `CIRCUIT_ID` |
| `V_CIRCUIT_ORDER_XREF` | View | SOF ↔ inventory match results with normalized `CIRCUIT_ID` |
| `V_CIRCUIT_MASTER` | View | One row per `CIRCUIT_ID`; boolean flags `IN_INVENTORY`, `IN_INVOICE`, `IN_SOF_XREF` |
| `V_CIRCUIT_UNMATCHED` | View | Circuits present in < 3 sources; `UNMATCHED_REASON` classifies the gap |
| `V_CIRCUIT_COVERAGE` | View | Single-row aggregate: counts + percentages of fully-matched vs orphaned circuits |

### V_CIRCUIT_MASTER columns

| Column | Description |
|---|---|
| `CIRCUIT_ID` | Normalized circuit identifier (canonical key) |
| `IN_INVENTORY` | `TRUE` if circuit appears in vendor inventory |
| `IN_INVOICE` | `TRUE` if circuit appears on at least one invoice line |
| `IN_SOF_XREF` | `TRUE` if circuit has a matched service order |
| `VENDOR_SERVICE_ID` | Raw service ID — coalesced across inventory, invoice, and SOF xref so non-inventory rows are actionable |
| `INVENTORY_STATUS` | Circuit status from latest inventory snapshot |
| `INVENTORY_MRC` | Monthly recurring charge from inventory |
| `A_LOCATION_ADDRESS` | A-end address from inventory |
| `SO_NUMBER` | Matched service order number (NULL if no SOF match) |
| `MATCH_CONFIDENCE` | Address-match quality: `HIGH`, `MEDIUM`, `LOW`, or `UNRESOLVED` |
| `MATCH_CANDIDATE_COUNT` | Number of inventory circuits at the matched address |
| `MATCH_METHOD` | How the SOF-to-inventory link was made (e.g. `ADDRESS_MATCH`) |

### V_CIRCUIT_UNMATCHED: gap classification

| `UNMATCHED_REASON` | Meaning |
|---|---|
| `INVENTORY_ONLY` | In inventory, not in invoices or SOF — likely not yet billed or ordered |
| `INVOICE_ONLY` | On invoices, not in inventory or SOF — unknown service being charged |
| `SOF_ONLY` | In SOF, not in inventory or invoices — ordered but not delivered or billed |
| `MISSING_FROM_INVENTORY` | On invoices and SOF but not in inventory feed — data gap |
| `MISSING_FROM_INVOICE` | In inventory and SOF but no invoice yet — not yet billing |
| `MISSING_FROM_SOF` | In inventory and invoiced but no service order — `UNORDERED_BILLED_SERVICE` candidate |

---

## Example queries

**Pull the coverage snapshot:**
```sql
SELECT * FROM V_CIRCUIT_COVERAGE;
```

**All unmatched circuits with reason:**
```sql
SELECT CIRCUIT_ID, VENDOR_SERVICE_ID, UNMATCHED_REASON, MISSING_FROM
FROM V_CIRCUIT_UNMATCHED
ORDER BY UNMATCHED_REASON, CIRCUIT_ID;
```

**Join inventory + invoice for a specific circuit:**
```sql
SELECT
    m.CIRCUIT_ID,
    m.INVENTORY_MRC        AS contracted_mrc,
    il.AMOUNT              AS invoiced_amount,
    il.AMOUNT - m.INVENTORY_MRC AS variance,
    il.INVOICE_NUMBER,
    il.INVOICE_DATE
FROM V_CIRCUIT_MASTER m
JOIN V_INVOICE_LINE il ON il.CIRCUIT_ID = m.CIRCUIT_ID
WHERE m.CIRCUIT_ID = 'YOUR_CIRCUIT_ID'
ORDER BY il.INVOICE_DATE DESC;
```

**Circuits that are billed but have no SOF (anomaly candidates):**
```sql
SELECT CIRCUIT_ID, VENDOR_SERVICE_ID, INVENTORY_MRC
FROM V_CIRCUIT_UNMATCHED
WHERE UNMATCHED_REASON = 'MISSING_FROM_SOF'
ORDER BY INVENTORY_MRC DESC NULLS LAST;
```

---

## SOF ↔ Inventory matching algorithm

The `SOF_CIRCUIT_INVENTORY_XREF` table (the source for `V_CIRCUIT_ORDER_XREF`) was built using a **normalized address matching** algorithm, not a deterministic key join. There is no shared identifier between the SOF and the Apex Fiber inventory — neither system carries the other's ID at the time of this writing.

### How the match works

**Step 1 — Normalize both sides** via `NORMALIZE_STREET_ADDR()` (JavaScript UDF — defined in `db/schema/030_canonical_circuit_views.sql` and `db/migrations/R__canonical_circuit_views.sql`):
- Uppercase everything
- Strip everything after the first comma (removes city/state/zip/suite)
- Expand abbreviations: `BLVD→BOULEVARD`, `AVE→AVENUE`, `DR→DRIVE`, `RD→ROAD`, `ST→STREET`, `HWY→HIGHWAY`, etc.
- Expand directionals: `E→EAST`, `W→WEST`, `N→NORTH`, `S→SOUTH`

Example: `"17315 Meadowbrook Rd, Ste 101"` → `"17315 MEADOWBROOK ROAD"`

**Step 2** — Build a location lookup from `VENDOR_INVENTORY.SERVICE_INVENTORY` grouping circuits by their normalized `A_LOCATION_ADDRESS`. Each location gets a candidate count (how many circuits serve that address). (Note: the original bootstrap used an offline `APEX_FIBER_LOCATION` extract; `SERVICE_INVENTORY.A_LOCATION_ADDRESS` is the in-repo equivalent.)

**Step 3** — For each SOF circuit's `LOC_A_ADDRESS`, normalize it and find all inventory service IDs at that address.

**Step 4 — Assign `MATCH_CONFIDENCE` based on candidate count:**

| Candidates at address | `MATCH_CONFIDENCE` | Count | Notes |
|---|---|---|---|
| 1 | `HIGH` | 0 rows currently | Unambiguous — no 1:1 matches exist in current data |
| 2 | `MEDIUM` | 70 rows | "Twin-circuit pair" — likely A+Z pair or redundant links; needs CC order ref to disambiguate |
| 3+ | `LOW` | 54 rows | High ambiguity — multiple circuits at same site |
| 0 | `UNRESOLVED` | 9 rows | NULL address on SOF, or no inventory at that city |

### Why it's fuzzy (not deterministic)

Most Meridian Health sites have **2–4 Apex Fiber circuits** (internet + ethernet pairs, redundant links). Address matching resolves to the building, not the specific circuit. The `MATCH_CANDIDATE_COUNT` column in `V_CIRCUIT_MASTER` surfaces this quality signal so anomaly detection can weight mismatches accordingly.

### What would make it deterministic

Apex Fiber's order reference number on their inventory export, or the Apex Fiber service ID on the SOF at provisioning time. Until that data is available, `MEDIUM` confidence matches require human review to confirm the specific circuit.

### Columns exposed by `V_CIRCUIT_MASTER`

`V_CIRCUIT_MASTER` now includes `MATCH_CONFIDENCE`, `MATCH_CANDIDATE_COUNT`, and `MATCH_METHOD` from the xref so downstream anomaly queries can filter or weight by match quality without re-joining to `V_CIRCUIT_ORDER_XREF`.

---

- ~150 Apex Fiber circuits total as of 2026-06
- Most circuits have clean alignment; watch for **dual circuits** (`-A` / `-B` suffix variants) that represent the same physical path — treat as a single circuit for anomaly purposes
- The `SOF_CIRCUIT_INVENTORY_XREF` table (`V_CIRCUIT_ORDER_XREF`) is populated by manual reconciliation during bootstrapping; in the future ordering process, `CIRCUIT_ID` will auto-populate from the SOF extraction pipeline
- `MATCH_METHOD` in `V_CIRCUIT_ORDER_XREF` records how each match was made (`EXACT`, `NORMALIZED`, `MANUAL`, etc.)

---

## Dependencies

```
VENDOR_INVENTORY.SERVICE_INVENTORY         ← bridge_inventory.py
INVOICE_EXTRACT_SCHEMA.LLM_INVOICE_LINE    ← LLM invoice extraction pipeline
VENDOR_INVENTORY.SOF_CIRCUIT_INVENTORY_XREF ← manual reconciliation / SOF bridge
```

All three source tables must be populated before `V_CIRCUIT_MASTER` and `V_CIRCUIT_COVERAGE` return meaningful results.

