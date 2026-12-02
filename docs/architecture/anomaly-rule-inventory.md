# Anomaly Detection Rule Inventory — Telecom Audit Portal

**Audience:** Telecom Audit Portal dev team, finance & vendor-management stakeholders
**Status:** Baseline inventory of what is implemented today
**Last verified against Snowflake Stage:** `TELECOM_AUDIT_DB_STAGE.SERVICE_AGREEMENTS`

> This document is the **rule-by-rule inventory** of the anomaly detection logic
> that is *currently implemented in Snowflake*. It complements the broader
> [Anomaly Detection Architecture](./anomaly-detection-architecture.md) (ecosystem
> and data model) and the trigger decision in
> [Task vs. Procedure](./anomaly_detection_task_vs_procedure.md). Every rule below
> lists its business purpose, the data sources it reads, the fields it evaluates,
> its detection methodology, and the exact technical artifact that implements it.
>
> The inventory was cross-checked two ways: (1) reading the deployed Snowpark
> source in this repo, and (2) querying the live `ANOMALIES` table in **Stage**
> for the rule types that have actually fired. Both are reflected below, including
> where they diverge.
>
> A stakeholder-facing canonical summary of this inventory lives in this repository
> at `docs/architecture/anomaly-rule-inventory.md`.

---

## 1. Executive summary

Anomaly detection reconciles **three live views of the same network circuit** — what
was **ordered** (Service Order Form / `SA_ORDER_SERVICE`), what is **deployed**
(carrier inventory / `VENDOR_INVENTORY.SERVICE_INVENTORY`), and what is **charged**
(invoice / `SA_INVOICE_CHARGE`) — and records every divergence in the `ANOMALIES`
table. A fourth view, **observed** (telemetry), is schema-ready but not yet fed.

There are **two detection engines** in the codebase:

| Engine | Artifact | `detection_method` | Status in Stage |
|---|---|---|---|
| **Primary Snowpark engine** | `SP_DETECT_ANOMALIES(VARCHAR)` (+ `SP_COMPARE_INVOICE_TO_CONTRACT`) | `rule`, `llm` | **Active** — sole source of live Stage anomalies |
| **Interim SQL detector** | `db/schema/031_interim_anomaly_detector.sql` | `SQL_RULE_LLM_v1` | Not deployed to Stage (script targets `_DEV`) |

The **primary engine implements 11 deterministic rules plus 1 LLM-assisted review**.
The interim SQL detector implements 3 overlapping rules against the canonical circuit
views and is used for exploratory DEV runs. This inventory documents both, but the
primary engine is the authoritative production path.

### Implemented Rule & Severity Matrix

| `anomaly_type` | `detection_method` | Severity | Implementation Notes |
|---|---|---|---|
| `MISSING_CONTRACTED_CHARGE` | rule | medium | Contracted / order service missing on invoice |
| `PHANTOM_BILLING` | rule | high | Unmatched invoice line item |
| `UNCONTRACTED_SERVICE` | rule | medium | Active service without governing agreement |
| `MISSING_BILLING` | rule | medium | Expected active service missing billing line |
| `duplicate_circuit_on_invoice` | rule | critical | Same circuit billed multiple times on one invoice |
| `PRICE_VARIANCE` | rule | critical / high | Invoice charge exceeds contracted / order rate |
| `PRICE_VARIANCE` | llm | critical / high | Cortex-reviewed ambiguous price variance |
| `PRICE_VARIANCE_SOF` | rule | low → critical (severity from `_severity_for_price_variance`) | Rule 12 comparison against extracted SOF rate |
| `BANDWIDTH_MISMATCH` | rule | medium | Billed bandwidth disagrees with ordered speed |
| `UNKNOWN_CREDIT` | rule | low | USAC / carrier credit with unrecognized circuit |
| `ORPHAN_CIRCUIT` | rule | high | Legacy historical rule (no longer emitted) |
| `DISCONNECTED_BILLING` | rule | high | Billed past recorded service disconnect date |

**Reconciliation notes:**
- `INCORRECT_MAPPING` is implemented in the primary engine and fires when billing maps to a mismatched service record.
- `ORPHAN_CIRCUIT` is a **legacy type** emitted by an earlier version of
  `SP_DETECT_ANOMALIES`; the current source no longer produces it. Treat it as
  historical.
- The interim types (`UNORDERED_BILLED_SERVICE`, `ORPHAN_INVOICE_LINE`,
  `PRICE_MISMATCH`, method `SQL_RULE_LLM_v1`) do **not** appear in Stage,
  consistent with that script targeting DEV.

---

## 2. End-to-end process flow

```mermaid
flowchart TB
    START(["New invoice available<br/>INVOICES_REF / LLM_INVOICE_EXTRACT"])

    subgraph TRIGGER["Invocation (see Task-vs-Procedure ADR)"]
        direction LR
        T1["Snowflake Task + Stream<br/>INVOICES_REF_ANOMALY_TASK<br/>(design default)"]
        T2["Direct app / manual CALL<br/>(Stage today — no task/stream)"]
    end

    START --> TRIGGER --> CMP

    CMP["SP_COMPARE_INVOICE_TO_CONTRACT(invoice_id)<br/>match each line to carrier inventory<br/>-> writes SA_INVOICE_CHARGE:<br/>match_status, contracted_amount, delta_pct,<br/>bandwidths, inventory status/category"]

    CMP --> DET["SP_DETECT_ANOMALIES(invoice_id)"]

    subgraph RULES["Deterministic rules (detection_method = rule)"]
        direction TB
        R1["1 PRICE_VARIANCE"]
        R2["2 PHANTOM_BILLING"]
        R3["3 DISCONNECTED_BILLING"]
        R4["4 MISSING_BILLING"]
        R5["5 BANDWIDTH_MISMATCH"]
        R6["6 duplicate_circuit_on_invoice"]
        R7["7 INCORRECT_MAPPING"]
        R8["8 UNKNOWN_CREDIT"]
        R9["9 UNCONTRACTED_SERVICE"]
        R10["10 MISSING_CONTRACTED_CHARGE"]
        R12["12 PRICE_VARIANCE_SOF<br/>(runs right after Rule 1)"]
    end

    DET --> RULES
    RULES --> LLM["11 LLM review of top-10 PRICE_VARIANCE<br/>SNOWFLAKE.CORTEX.COMPLETE (mistral-large2)<br/>detection_method = llm"]

    LLM --> WRITE["MERGE INTO ANOMALIES<br/>(delete-and-reinsert rule/llm rows,<br/>preserve duplicate-circuit identity)"]

    WRITE --> STATUS{"Invoice status"}
    STATUS -->|"0 anomalies"| PASS["PASS"]
    STATUS -->|"any critical<br/>OR total > $25,000"| FAIL["FAIL"]
    STATUS -->|"otherwise"| WARN["WARNING"]

    PASS --> UPD["UPDATE LLM_INVOICE_EXTRACT.anomaly_status"]
    FAIL --> UPD
    WARN --> UPD

    classDef have fill:#0b6e4f,stroke:#073b29,color:#fff
    classDef future fill:#6b7280,stroke:#374151,color:#fff
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class R1,R2,R3,R4,R5,R6,R7,R8,R9,R10,R12,LLM,CMP,DET have
    class PASS,FAIL,WARN,STATUS anom
```

### 2.1 Rule evaluation model (per invoice charge line)

**The rules are not a short-circuit decision tree.** `handler()` runs each rule as an
**independent pass over all charge lines** (`rule_anomalies.extend(_check_*(...))`) and
concatenates the results, so **a single charge line can raise several anomaly types at
once**. For example, a matched line that is both non-`Active` and mis-priced yields
*both* `DISCONNECTED_BILLING` and `PRICE_VARIANCE`; a line with both an amount delta and
a speed delta yields *both* `PRICE_VARIANCE` and `BANDWIDTH_MISMATCH`. A "no" on any
check simply means that one rule does not fire — it does not stop the other rules.

The only mutual exclusivity is two narrow guards, both tied to unmatched (phantom) lines:

- `_check_disconnected_billing` skips `unmatched` lines (`# Already flagged as PHANTOM_BILLING`).
- `_check_price_variance` skips lines whose `contracted_amount` is null/zero — which is
  exactly the unmatched (phantom) case — so `PHANTOM_BILLING` and `PRICE_VARIANCE` never
  co-occur on the same line.

Each per-line rule is an independent filter (evaluated for every line):

```mermaid
flowchart LR
    LINE(["Invoice charge line<br/>SA_INVOICE_CHARGE"])

    LINE --> Q1{"contracted_amount present<br/>AND invoiced != contracted ?"}
    Q1 -->|yes| A_PRICE["PRICE_VARIANCE<br/>(sev by delta%)"]

    LINE --> Q1B{"billable line at a ship-to AND invoiced<br/>amount not in SOF MRC set for that<br/>location / family / speed ?"}
    Q1B -->|yes| A_SOF["PRICE_VARIANCE_SOF<br/>(sev by delta%)"]

    LINE --> Q2{"match_status = unmatched ?"}
    Q2 -->|yes| A_PHANTOM["PHANTOM_BILLING (high)"]

    LINE --> Q3{"matched AND<br/>inventory STATUS != 'Active' ?"}
    Q3 -->|yes| A_DISC["DISCONNECTED_BILLING (high)"]

    LINE --> Q5{"invoiced_mbps != contracted_mbps ?"}
    Q5 -->|yes| A_BW["BANDWIDTH_MISMATCH (medium)"]

    LINE --> Q7{"description category !=<br/>inventory category ?"}
    Q7 -->|yes| A_MAP["INCORRECT_MAPPING (medium)"]

    LINE --> Q8{"invoiced_amount &lt; 0 AND<br/>no known credit keyword?*"}
    Q8 -->|yes| A_UNK["UNKNOWN_CREDIT (low)"]

    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class A_PRICE,A_SOF,A_PHANTOM,A_DISC,A_BW,A_MAP,A_UNK anom
```

The four **cross-line / cross-source** checks each run once per invoice against the
inventory and Service Order sets (also independent of the per-line rules):

```mermaid
flowchart TB
    INV(["Invoice + inventory + SOF sets"])
    INV --> A_DUP["duplicate_circuit_on_invoice (critical)<br/>same normalized circuit &gt; 1x on invoice"]
    INV --> A_MISSB["MISSING_BILLING (medium)<br/>Active inventory circuit not billed"]
    INV --> A_UNCON["UNCONTRACTED_SERVICE (medium)<br/>Active inventory circuit w/ no SOF match"]
    INV --> A_MISSC["MISSING_CONTRACTED_CHARGE (medium)<br/>SOF MRC&gt;0 not billed"]
    classDef anom fill:#b45309,stroke:#7c3f08,color:#fff
    class A_DUP,A_MISSB,A_UNCON,A_MISSC anom
```

`*` Known credit keywords: `usac`, `e-rate`, `rhc`, `discount`, `promo`,
`promotional`, `adjustment`, `rebate`, `refund`, `credit`.

---

## 3. Shared data sources

Every rule reads from a small set of tables. `SP_COMPARE_INVOICE_TO_CONTRACT`
runs first and **enriches** `SA_INVOICE_CHARGE` so the detection rules can operate
on pre-computed match fields.

| Source | Schema | Role in detection |
|---|---|---|
| `SA_INVOICE_CHARGE` | `SERVICE_AGREEMENTS` | Invoice **charge lines**, enriched by the compare proc with `match_status`, `contracted_amount`, `delta_pct`, `invoiced_bandwidth_mbps`, `contracted_bandwidth_mbps` |
| `SERVICE_INVENTORY` | `VENDOR_INVENTORY` | Carrier **deployed** circuits: `STATUS`, `MRC`, `SERVICE_CATEGORY`, `SERVICE_SPEED_MBPS`, `A_LOCATION_ADDRESS`, `VENDOR`, `SNAPSHOT_DATE` (latest snapshot per circuit) |
| `SA_ORDER_SERVICE` + `SA_SERVICE_ORDER` + `SA_LOCATION` | `SERVICE_AGREEMENTS` | Contracted **ordered** services (pricing authority): `MRC`, `PROVIDER`, `STATUS`, `PRODUCT_TYPE`, `BANDWIDTH_MBPS`, `RAW_ADDRESS`, `LOCATION_A_ID` |
| `LLM_INVOICE_EXTRACT` | `INVOICE_EXTRACT_SCHEMA` | Invoice **header**: `vendor_name`, `total_amount`, `invoice_date`, `billing_period_*`; also receives `anomaly_status` write-back |
| `SNOWFLAKE.CORTEX.COMPLETE` | (Cortex) | `mistral-large2` model used only by the LLM price-variance review |

Inventory reads are snapshot-scoped: the engine derives a `target_snapshot` =
`DATE_TRUNC('MONTH', invoice_date)` and filters `SERVICE_INVENTORY` to that month,
taking the latest snapshot per circuit. When `invoice_date` is absent, all
snapshot-scoped rules are skipped for that invoice (matching the quarantine
behavior of `sp_compare_invoice_to_contract`) — the engine never falls back to
`billing_period_start` or any other proxy month.

---

## 4. Rule inventory

Rules 1–10 and rule 12 are deterministic (`detection_method = rule`); rule 11 is the
LLM-assisted review (`detection_method = llm`). All are implemented in
[`db/snowpark/procedures/sp_detect_anomalies.py`](../../db/snowpark/procedures/sp_detect_anomalies.py)
and invoked in the order below from `handler()`.

### Rule 1 — `PRICE_VARIANCE`

- **Business purpose:** Detect when the amount billed for a circuit differs from the
  carrier's stated monthly recurring charge (MRC) — over-billing or under-billing.
- **Data sources / tables:** `SA_INVOICE_CHARGE` (pre-enriched by the compare proc).
- **Fields evaluated:** `invoiced_amount`, `contracted_amount`, `delta_pct`,
  `circuit_id`, `so_id`.
- **Detection methodology:** **Exact-match comparison** of `invoiced_amount` vs
  `contracted_amount`; skips lines with null/zero contracted amount. Severity is
  **threshold-based** on `|delta_pct|`: `>50%` critical, `>20%` high, `>10%` medium,
  else low. `delta_pct` is recomputed if the compare proc did not supply it.
- **Technical reference:** `_check_price_variance`, `_severity_for_price_variance`.

### Rule 2 — `PHANTOM_BILLING`

- **Business purpose:** Flag charges for a circuit that does **not exist** in the
  carrier's own inventory (billing for something never deployed).
- **Data sources / tables:** `SA_INVOICE_CHARGE`.
- **Fields evaluated:** `match_status` (`= "unmatched"`), `circuit_id`,
  `invoiced_amount`.
- **Detection methodology:** **Existence check** — the compare proc sets
  `match_status = unmatched` when a line cannot be matched to inventory. Fixed
  severity **high**.
- **Technical reference:** `_check_phantom_billing`.

### Rule 3 — `DISCONNECTED_BILLING`

- **Business purpose:** Flag charges for a circuit that exists in inventory but is
  **not in `Active` status** (billing continues after disconnect).
- **Data sources / tables:** `SA_INVOICE_CHARGE`, `VENDOR_INVENTORY.SERVICE_INVENTORY`.
- **Fields evaluated:** inventory `STATUS` (latest snapshot per circuit),
  `circuit_id`, `invoiced_amount`; skips lines already flagged `unmatched`.
- **Detection methodology:** **Status lookup** — batch-fetches the latest
  `STATUS` per circuit (`QUALIFY ROW_NUMBER() ... ORDER BY SNAPSHOT_DATE DESC`) and
  flags any status other than `Active`. Fixed severity **high**.
- **Technical reference:** `_check_disconnected_billing`.

### Rule 4 — `MISSING_BILLING`

- **Business purpose:** Detect circuits that are **Active in inventory but not billed**
  on the invoice (service delivered but not charged — potential under-billing / true-up).
- **Data sources / tables:** `VENDOR_INVENTORY.SERVICE_INVENTORY` (vendor-scoped),
  `SA_INVOICE_CHARGE` (billed set).
- **Fields evaluated:** inventory `STATUS = 'Active'`, `VENDOR`, `CIRCUIT_ID`, `MRC`,
  `SERVICE_SUMMARY`, `SNAPSHOT_DATE`.
- **Detection methodology:** **Set difference** — active inventory circuits for the
  vendor minus the set of billed `circuit_id`s. Fixed severity **medium**;
  `expected_amount` = inventory MRC.
- **Technical reference:** `_check_missing_billing`, `_latest_inventory_rows_by_circuit`.

### Rule 5 — `BANDWIDTH_MISMATCH`

- **Business purpose:** Detect when the bandwidth on the invoice differs from the
  bandwidth on record (wrong speed billed, or a silent up/downgrade).
- **Data sources / tables:** `SA_INVOICE_CHARGE`.
- **Fields evaluated:** `invoiced_bandwidth_mbps`, `contracted_bandwidth_mbps`,
  `circuit_id`.
- **Detection methodology:** **Exact numeric comparison** of the two Mbps values
  (both must be present). Fixed severity **medium**.
- **Technical reference:** `_check_bandwidth_mismatch`.

### Rule 6 — `duplicate_circuit_on_invoice`

- **Business purpose:** Detect the same circuit billed **more than once on one
  invoice** (duplicate charge).
- **Data sources / tables:** `SA_INVOICE_CHARGE`.
- **Fields evaluated:** normalized `circuit_id` (alphanumeric, uppercased),
  `invoiced_amount`, `billing_period_start/end`, `charge_id`.
- **Detection methodology:** **Grouping / duplicate detection** — buckets lines by
  normalized circuit; every occurrence after the first is flagged with occurrence
  index and the list of charge amounts. Fixed severity **critical**. This type uses
  a **deterministic UUIDv5 identity** (`invoice_id` + type + method + `charge_id`)
  so re-runs upsert rather than duplicate.
- **Technical reference:** `_check_duplicate_circuit_on_invoice`,
  `_normalize_circuit_id`, `_stable_anomaly_id`.

### Rule 7 — `INCORRECT_MAPPING`

- **Business purpose:** Detect when the invoice describes a service as a different
  **category** than the carrier inventory records (e.g. billed as Internet, inventoried
  as Ethernet). *(Implemented; 0 occurrences in Stage to date.)*
- **Data sources / tables:** `SA_INVOICE_CHARGE`, `VENDOR_INVENTORY.SERVICE_INVENTORY`.
- **Fields evaluated:** charge `description` (category inferred by keyword),
  inventory `SERVICE_CATEGORY`, `circuit_id`.
- **Detection methodology:** **Keyword/fuzzy classification** of the description into
  a category (Internet / Ethernet / Dark Fiber / Voice) compared case-insensitively
  against the inventory category. Fixed severity **medium**.
- **Technical reference:** `_check_incorrect_mapping`,
  `_extract_category_from_description`.

### Rule 8 — `UNKNOWN_CREDIT`

- **Business purpose:** Surface credit lines (negative amounts) that lack a
  recognizable credit source, so unexplained credits get reviewed.
- **Data sources / tables:** `SA_INVOICE_CHARGE`.
- **Fields evaluated:** `invoiced_amount < 0`, `description`, `circuit_id`.
- **Detection methodology:** **Keyword allow-list** — negative lines whose description
  contains none of the known credit keywords are flagged. Fixed severity **low**.
- **Technical reference:** `_check_unknown_credit`, `_CREDIT_KEYWORDS`.

### Rule 9 — `UNCONTRACTED_SERVICE`

- **Business purpose:** Detect circuits that are **deployed (Active in inventory) but
  have no matching Service Order** — service running without a contract of record.
- **Data sources / tables:** `SA_ORDER_SERVICE` + `SA_SERVICE_ORDER` + `SA_LOCATION`
  (active, vendor-scoped), `VENDOR_INVENTORY.SERVICE_INVENTORY`.
- **Fields evaluated:** SOF `RAW_ADDRESS` + `MRC` signature; inventory
  `A_LOCATION_ADDRESS` + `MRC` + `CIRCUIT_ID`.
- **Detection methodology:** **Signature match** — builds a set of
  `(location_prefix[:30], MRC)` tuples from active service orders and flags active
  inventory circuits whose `(address_prefix, MRC)` signature is absent. Fixed severity
  **medium**.
- **Technical reference:** `_check_uncontracted_service`.

### Rule 10 — `MISSING_CONTRACTED_CHARGE`

- **Business purpose:** Detect contracted services (Service Order lines with `MRC > 0`)
  that are **not billed** on this invoice (paying-nothing / coverage gap review).
- **Data sources / tables:** `SA_ORDER_SERVICE` + `SA_SERVICE_ORDER` + `SA_LOCATION`
  (active, `MRC > 0`, vendor-scoped), `VENDOR_INVENTORY.SERVICE_INVENTORY`,
  `SA_INVOICE_CHARGE` (billed set).
- **Fields evaluated:** SOF `SERVICE_SEQUENCE`, `SO_ID`, `PRODUCT_TYPE`, `MRC`,
  `RAW_ADDRESS`, `BANDWIDTH_MBPS`; inventory address→circuit map; billed `circuit_id`s.
- **Detection methodology:** **Location-prefix bridge + set difference** — matches each
  contracted service to inventory circuits by address prefix (`[:20]`, symmetric
  substring), then flags contracted services with no billed circuit. Fixed severity
  **medium**.
- **Technical reference:** `_check_missing_contracted_charge`.

### Rule 11 — `PRICE_VARIANCE` (LLM review)

- **Business purpose:** For the largest price variances, use an LLM to judge whether a
  legitimate rate amendment or special pricing explains the difference, reducing false
  positives before human review.
- **Data sources / tables:** the rule-1 `PRICE_VARIANCE` findings, `SA_INVOICE_CHARGE`,
  `VENDOR_INVENTORY.SERVICE_INVENTORY` (inventory excerpt), `SNOWFLAKE.CORTEX.COMPLETE`.
- **Fields evaluated:** inventory excerpt (`MRC`, `SERVICE_SPEED_MBPS`, `SERVICE_TYPE`,
  `STATUS`, `AB_NUMBER`), invoice excerpt (`circuit_id`, `description`,
  `invoiced_amount`, `contracted_amount`, `delta_pct`).
- **Detection methodology:** **LLM classification** — the **top 10** variances by
  `|delta_pct|` are sent to `mistral-large2`, which returns
  `{legitimate, reasoning, severity}` JSON. Results are written as separate
  `detection_method = llm` anomalies; severity is Cortex-assigned (validated against the
  allowed set, defaulting to medium).
- **Technical reference:** `_llm_review_price_variances`, `_call_cortex_for_variance`,
  `_LLM_PROMPT`, `_CORTEX_MODEL`.

### Rule 12 — `PRICE_VARIANCE_SOF`

- **Business purpose:** Detect when a circuit's invoiced amount does **not match any
  contracted rate on the governing Service Order Form (SOF)** for that ship-to location.
  Where Rule 1 compares the invoice to the carrier **inventory** MRC, Rule 12 compares it
  to the **pricing authority** — the set of SOF MRCs at the location — catching prices
  that inventory alone would not flag. This is the SOF-authoritative price check.
- **Data sources / tables:** `SA_INVOICE_CHARGE` (billable lines carrying a ship-to
  location), `SA_ORDER_SERVICE` + `SA_SERVICE_ORDER` + `SA_LOCATION` (active SOF rows for
  the vendor — `RAW_ADDRESS`, `MRC`, `PRODUCT_TYPE`, `BANDWIDTH_MBPS`), and vendor
  inventory MRC-by-circuit/month (via `_load_vendor_mrcs_by_circuit_month`), used only to
  disambiguate the *expected* MRC when several SOF rates apply.
- **Fields evaluated:** charge `ship_to_location`, `description` (→ product family),
  `invoiced_bandwidth_mbps`, `invoiced_amount`, `circuit_id`, `so_id`, `charge_id`; SOF
  `RAW_ADDRESS`, `MRC`, `PRODUCT_TYPE` (→ family), `BANDWIDTH_MBPS`.
- **Detection methodology:** **Set-membership check against location-scoped SOF MRCs.**
  Only billable lines that carry a ship-to location **and** either a recognized product
  family (`_infer_product_family`) or a non-null bandwidth are compared — fees, taxes, and
  surcharges are skipped. For each line, candidate SOF MRCs are gathered at the same
  ship-to address (exact match or `_addresses_match_fallback`), filtered by product family
  when the line's family is known. When the line has a bandwidth, candidates are narrowed
  to the matching SOF bandwidth, **falling back** to the full candidate set if narrowing
  would empty it (so a mis-parsed bandwidth cannot cause a false flag). If
  `invoiced_amount` is a member of the candidate MRC set, the line passes; otherwise it is
  flagged. **Expected** is the nearest candidate MRC by absolute distance, unless there are
  multiple candidates *and* the vendor-inventory MRC for that circuit **in the invoice month**
  is itself one of them (then the vendor MRC is used as expected). This vendor-MRC lookup keys
  on the invoice month (`target_snapshot`) for every line regardless of the line's own billing
  period, and never falls back to another month's snapshot — matching the inventory anchor used
  by `sp_compare_invoice_to_contract`. `delta_pct` is
  `(invoiced − expected) / expected × 100`. Severity is **threshold-based on `|delta_pct|`**
  via the shared `_severity_for_price_variance` (`>50%` critical, `>20%` high, `>10%`
  medium, else low); `detection_method = rule`.
- **Technical reference:** `_check_price_variance_sof`, `_severity_for_price_variance`,
  `_infer_product_family`, `_PRODUCT_FAMILY_KEYWORDS`, `_addresses_match_fallback`,
  `_load_vendor_mrcs_by_circuit_month`, `_is_billable_charge`.

> **Execution order:** although numbered Rule 12 (added after the original 1–11), it is
> invoked **immediately after Rule 1** in `handler()` — both belong to the price-variance
> family — not after the LLM review. `circuit_id` is populated on these findings so the
> Telecom Audit Portal UI can key them to invoice lines.

---

## 5. Invoice-level outcome & persistence

After all rules run, the engine computes an **invoice status** and writes it back to
`LLM_INVOICE_EXTRACT.anomaly_status`:

| Condition | Status |
|---|---|
| 0 anomalies | `PASS` |
| any `critical` anomaly **OR** invoice total `> $25,000` (invoice approval threshold) | `FAIL` |
| otherwise (only non-critical anomalies) | `WARNING` |

Anomalies are written with `MERGE INTO ANOMALIES` inside a transaction. Prior
`rule`/`llm` rows for the invoice are deleted and re-inserted each run, **except**
duplicate-circuit findings, which are matched on a natural key so their identity is
stable across runs.

- **Technical reference:** `_compute_invoice_status`, `_update_invoice_anomaly_status`,
  `_insert_anomaly`, `_stable_anomaly_id`, `handler`.

### `ANOMALIES` table columns

`anomaly_id` (PK, UUID), `invoice_id`, `so_id`, `contract_id`, `charge_id`,
`circuit_id` (nullable, normalized alphanumeric-upper), `service_instance_id`,
`anomaly_type`, `severity`, `description`, `invoice_amount`, `expected_amount`,
`delta_pct`, `detection_method`, `cortex_reasoning` (VARIANT),
`status` (default `open`), `event_hub_sequence_number`, `detected_at`, `updated_at`.

> Note: `service_instance_id` and `event_hub_sequence_number` exist on the table but
> are not populated by the current primary-engine `MERGE`.
>
> Note: `circuit_id` was added by `V1.0.56` so downstream consumers
> (e.g. the Telecom Audit Portal invoice-detail UI) can match anomalies to invoice lines by
> circuit id directly. **Populated for the price-variance family**
> (`PRICE_VARIANCE`, `PRICE_VARIANCE_SOF`, LLM-reviewed `PRICE_VARIANCE`); other
> rules leave it NULL by design in that migration. Threading `circuit_id`
> through the remaining rule constructors is deferred until a consumer needs it.

---

## 6. Interim SQL detector (DEV-only, exploratory)

[`db/schema/031_interim_anomaly_detector.sql`](../../db/schema/031_interim_anomaly_detector.sql)
is a SQL `INSERT ... SELECT` detector (`detection_method = SQL_RULE_LLM_v1`) that runs
against the **canonical circuit views** rather than `SA_INVOICE_CHARGE`. It targets
`TELECOM_AUDIT_DB_DEV` and is **not deployed to Stage**.

| Type | Purpose | Methodology | Data sources |
|---|---|---|---|
| `UNORDERED_BILLED_SERVICE` | Circuit in inventory + invoiced but no SOF match | Left-join `V_CIRCUIT_ORDER_XREF` is null | `V_INVOICE_LINE`, `V_CIRCUIT_INVENTORY`, `V_CIRCUIT_ORDER_XREF` |
| `ORPHAN_INVOICE_LINE` | Invoice service id not in inventory | Left-join `V_CIRCUIT_INVENTORY` is null | `V_INVOICE_LINE`, `V_CIRCUIT_INVENTORY` |
| `PRICE_MISMATCH` | Invoiced amount differs from inventory MRC | `ABS(amount - MRC) > 0.01`, severity high | `V_INVOICE_LINE`, `V_CIRCUIT_INVENTORY` |

Idempotency: skips `CHARGE_ID`s already present in `ANOMALIES`.

Canonical views used above are defined in
[`db/schema/030_canonical_circuit_views.sql`](../../db/schema/030_canonical_circuit_views.sql):
`V_CIRCUIT_INVENTORY`, `V_INVOICE_LINE`, `V_CIRCUIT_ORDER_XREF`, `V_CIRCUIT_MASTER`,
`V_CIRCUIT_UNMATCHED`, `V_CIRCUIT_COVERAGE`, plus the UDFs `NORMALIZE_CIRCUIT_ID` and
`NORMALIZE_STREET_ADDR`.

---

## 7. Technical reference index

| Artifact | Path | Contains |
|---|---|---|
| Primary detection engine | `db/snowpark/procedures/sp_detect_anomalies.py` | Rules 1–12, status, persistence |
| Invoice↔contract matcher | `db/snowpark/procedures/sp_compare_invoice_to_contract.py` | Populates `SA_INVOICE_CHARGE` match fields |
| Service-order extractor | `db/snowpark/procedures/sp_extract_service_order.py` | `SP_EXTRACT_SERVICE_ORDER` |
| Stream drainer | `SP_PROCESS_STREAM_ANOMALIES()` (deployed proc) | Batches new `INVOICES_REF` rows to detection |
| Interim SQL detector | `db/schema/031_interim_anomaly_detector.sql` | `SQL_RULE_LLM_v1` rules |
| Canonical circuit views | `db/schema/030_canonical_circuit_views.sql` | `V_CIRCUIT_*`, `V_INVOICE_LINE`, UDFs |
| `ANOMALIES` / core tables | `db/schema/003_tables.sql` | Table DDL |
| Inventory table | `db/schema/040_service_inventory.sql` | `VENDOR_INVENTORY.SERVICE_INVENTORY` |
| Invoice-extract tables | `db/schema/020_invoice_extract_schema.sql` | `LLM_INVOICE_EXTRACT`, `LLM_INVOICE_LINE` |
| Trigger decision | `docs/architecture/anomaly_detection_task_vs_procedure.md` | Task vs. app-invoked |
| Ecosystem architecture | `docs/architecture/anomaly-detection-architecture.md` | Data model, four-state model |

**Deployed procedures in `TELECOM_AUDIT_DB_STAGE.SERVICE_AGREEMENTS`:**
`SP_COMPARE_INVOICE_TO_CONTRACT(VARCHAR)`, `SP_DETECT_ANOMALIES(VARCHAR)`,
`SP_EXTRACT_SERVICE_ORDER(VARCHAR)`, `SP_PROCESS_STREAM_ANOMALIES()`.

**Deployed views:** `V_CIRCUIT_COVERAGE`, `V_CIRCUIT_INVENTORY`, `V_CIRCUIT_MASTER`,
`V_CIRCUIT_ORDER_XREF`, `V_CIRCUIT_UNMATCHED`, `V_INVOICE_LINE`.

---

## 8. Gaps & enhancement opportunities

This inventory is the baseline for future enhancement work. Observed gaps:

1. **Trigger not deployed in Stage.** The design default is a Stream + Task
   (`INVOICES_REF_STREAM` / `INVOICES_REF_ANOMALY_TASK`), but Stage currently has
   **no streams and no tasks**, so detection runs only via direct/manual invocation
   there. Confirm intended trigger per environment.
2. **`INCORRECT_MAPPING` never fires** on current data — validate the category
   keyword classifier against real descriptions, or confirm it is genuinely rare.
3. **Legacy `ORPHAN_CIRCUIT` rows** remain in `ANOMALIES` from a prior engine version
   with no current producer — decide whether to backfill/retire.
4. **Two engines, overlapping semantics.** `PHANTOM_BILLING`/`ORPHAN_INVOICE_LINE` and
   `UNCONTRACTED_SERVICE`/`UNORDERED_BILLED_SERVICE` and
   `PRICE_VARIANCE`/`PRICE_MISMATCH` overlap. Decide whether the interim SQL detector
   is retired or promoted.
5. **`service_instance_id` / `event_hub_sequence_number` unpopulated** by the primary
   MERGE — wire through if downstream consumers need them.
6. **Observed (telemetry) view not fed** — the fourth reconciliation view remains
   schema-ready only.
7. **Planned USAC/RHC anomaly types** (`REIMBURSEMENT_GAP`, `DOUBLE_REIMBURSEMENT`,
   `CREDIT_VS_INVOICE_MISMATCH`, `DISCONNECTED_BILLED`, `ORPHAN_CREDIT`) are
   schema-ready but not implemented in `SP_DETECT_ANOMALIES` — tracked separately.

---

*Verified with Cortex Code CLI against `TELECOM_AUDIT_DB_STAGE` and reconciled with
the deployed Snowpark source in this repository.*
