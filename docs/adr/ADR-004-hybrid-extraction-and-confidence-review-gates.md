# ADR-004: Hybrid Extraction Architecture, Confidence Gates & Prompt Auditing

- **Status:** Accepted
- **Date:** 2026-07-15

---

## Context

Extracting healthcare carrier Service Order Forms (SOFs) and multi-page telecom invoices reliably requires balancing cloud-region availability, scanned-PDF layout fidelity, structured JSON enforcement, match explainability, and deterministic audit replay:
- **Extraction Lock-In Risk:** Relying solely on Snowflake Cortex Document AI binds ingestion to regions where Document AI is generally available and introduces multi-hop stage orchestration for Azure-hosted VNet blobs.
- **Unchecked Match & Extraction Confidence:** Earlier v1 handlers persisted binary `match_status` (`matched` / `unmatched` / `partial`) and lacked row-level `extraction_confidence` gates or weighted match scoring, preventing automated quarantine of low-confidence extracts or confidence-gated closure of anomalies.
- **Prompt Reproducibility:** Legal and finance dispute workflows require deterministic traceability from every LLM-generated anomaly back to the exact prompt version, prompt hash, and model identifier.

---

## Decision

We adopt a **hybrid Azure + Snowflake extraction architecture with quantitative confidence gates and immutable prompt provenance**:

1. **Hybrid Extraction & Reasoning Split:**
   - **Structured PDF Extraction (Azure):** `sa_sub_sof_analysis` (`sof_analysis.py`) extracts SOFs using **Azure Document Intelligence (`prebuilt-layout`)** with automatic **`pdfplumber` + 144 DPI vision-page fallback** (`prepare_pdf`), passing text/images to **Azure OpenAI** under `strict: true` JSON Schema (`sof_llm_schema.json`). Carrier invoice PDFs land in `INVOICE_EXTRACT_SCHEMA` via the parallel LLM invoice extraction pipeline.
   - **Contract Term Review & NL-to-SQL (Snowflake Cortex):** `sp_detect_anomalies` (`mistral-large2`) and `sp_extract_service_order` (`snowflake-arctic`) use `SNOWFLAKE.CORTEX.COMPLETE` inside Snowflake for narrative variance review and fallback extraction, while **Cortex Analyst** (`db/cortex/semantic_model.yaml`) powers natural-language exploration directly against Snowflake tables.

2. **Extraction Confidence Gate (`evaluate_extraction_gate`):**
   - Implemented in `db/snowpark/procedures/four_way_rules.py` and backed by `SA_DOCUMENT.(document_hash, extraction_confidence)` and `SA_ORDER_SERVICE.extraction_confidence` (`V1.0.61`).
   - Extractions scoring below `SA_RULE_CONFIG.extraction_review_threshold` (`0.95` — financial-grade gating for multi-million-dollar telecom billing) are flagged as `extraction_status = 'needs_review'` and automatically emit a `DATA_QUALITY_EXCEPTION` governance record rather than entering automated pricing truth unreviewed.
   - `SA_DOCUMENT.document_hash` enforces duplicate-PDF detection prior to re-extraction.

3. **Weighted Match-Confidence Scoring (`compute_match_confidence`):**
   - Implemented in `db/snowpark/procedures/four_way_rules.py` and persisted to `SA_INVOICE_CHARGE.match_confidence` and `SA_SERVICE_INSTANCE.match_confidence`:
     - `+0.40` normalized `circuit_id` match
     - `+0.20` `provider` match
     - `+0.15` `bandwidth` match
     - `+0.15` normalized `location` match
     - `+0.10` `amount` tolerance match
   - Matches scoring `>= 0.95` (`SA_RULE_CONFIG.match_auto_approve_threshold`) qualify for automated anomaly resolution/closure; any lower score (including partial-attribute matches) remains flagged for operator review.

4. **Deterministic Prompt Versioning & Provenance:**
   - `sp_detect_anomalies.py` pins `_PROMPT_VERSION = "v2.0.0"` and computes `_PROMPT_HASH` (`hashlib.sha256(_LLM_PROMPT.encode("utf-8")).hexdigest()[:16]`), embedding `(prompt_version, prompt_hash, model_id)` into every `cortex_reasoning` payload via `_with_prompt_metadata`.
   - `V1.0.61__adr_governance_confidence_and_four_way_rules.sql` and `003_tables.sql` provision top-level `prompt_version`, `prompt_hash`, `model_id`, and `billing_direction` columns on `ANOMALIES` (exposed in `semantic_model.yaml`) for indexed SQL audit and dispute replay.

---

## Alternatives Considered

### Alternative A: Snowflake Cortex Document AI for All PDF Parsing
- **Rejected.** Eliminates flexibility across Azure regions where Cortex Document AI is unavailable, duplicates private-endpoint blob staging complexity, and discards Azure Document Intelligence's table-structure preservation and multimodal scanned-PDF fallback already hardened in `sof_analysis.py`.

### Alternative B: Categorical Match Status Only (`matched` / `unmatched`)
- **Rejected.** Binary flags cannot distinguish an exact circuit-ID + rate + site match (`1.00`) from an address-only twin-circuit heuristic (`0.55`), creating risk of silent false closures on multi-circuit hospital campuses.

---

## Consequences

- **Positive:** Region-resilient extraction inside Azure VNets; quantitative guardrails prevent low-confidence OCR/LLM output from polluting financial disputes; full cryptographic prompt lineage on every LLM anomaly row.
- **Artifacts Updated:** `db/migrations/V1.0.61__adr_governance_confidence_and_four_way_rules.sql`, `db/schema/003_tables.sql`, `db/snowpark/procedures/sp_detect_anomalies.py`, `db/snowpark/procedures/four_way_rules.py`, `db/snowpark/tests/test_four_way_rules.py`.
