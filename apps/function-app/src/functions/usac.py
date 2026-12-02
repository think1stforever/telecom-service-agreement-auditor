"""USAC RHC credit file parsing and Snowflake MERGE utilities.

Handles .csv and .xlsx files containing USAC Rural Health Care credit data.
Maps source columns to USAC_RHC_SCHEMA tables (USAC_FRN, USAC_HCP, USAC_CREDIT).
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any


# ---------------------------------------------------------------------------
# Column name mapping: CSV header -> normalized key (matching Snowflake columns)
# ---------------------------------------------------------------------------
_COLUMN_MAP: dict[str, str] = {
    "Credit Type": "credit_type",
    "Credit Amount": "credit_amount",
    "Check or Invoice Date": "check_or_invoice_date",
    "Credit Comment": "credit_comment",
    "Estimate": "estimate",
    "Related Circuit": "related_circuit",
    "Related FA": "related_fa",
    "FA Date": "fa_date",
    "FRN": "frn_number",
    "FRN ID": "frn_seq",
    "HCP NO.": "hcp_no",
    "HCP Name": "hcp_name",
    "HCP Address": "hcp_address_raw",
    "New Circuit Status": "new_circuit_status",
    "Carrier": "carrier_name",
    "Circuit - Carrier Name": "_carrier_name_dup",
    "Circuit - ACCOUNT NUMBER": "circuit_account_number",
    "Circuit - OLD ACCOUNT NUMBER": "circuit_old_account_number",
    "Circuit - SUB-ACCOUNT": "circuit_sub_account",
    "Circuit - New Expense Type": "circuit_new_expense_type",
    "Expense Type": "_expense_type_dup",
    "CIRCUIT DESCRIPTION": "circuit_description",
    "CIRCUIT NUMBER": "circuit_number",
    "Upload Speed": "upload_speed",
    "Upload Unit": "upload_unit",
    "Download Speed": "download_speed",
    "Download Unit": "download_unit",
    "Filing CO INV #": "filing_co_inv_number",
    "SC INV #": "sc_inv_number",
}

# Keys that are redundant duplicates -- skipped during normalization
_SKIP_KEYS = {"_carrier_name_dup", "_expense_type_dup"}


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

_CURRENCY_RE = re.compile(r"[^\d.\-]")


def parse_currency(value: str | None) -> Decimal:
    """Parse a US currency string like '$1,330.41' into Decimal.

    Returns Decimal('0') for empty, None, or unparseable values to satisfy
    Snowflake NOT NULL constraints on CREDIT_AMOUNT.
    """
    if not value:
        return Decimal("0")
    cleaned = _CURRENCY_RE.sub("", value.strip().strip('"'))
    if not cleaned:
        return Decimal("0")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return Decimal("0")


def parse_date(value: str | None) -> str | None:
    """Parse US date format (M/D/YYYY) to ISO (YYYY-MM-DD)."""
    if not value:
        return None
    value = value.strip()
    if not value:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_numeric(value: str | None) -> Decimal | None:
    """Parse a numeric string (speed values like '1', '10', '100')."""
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def parse_integer(value: str | None) -> int | None:
    """Parse an integer string."""
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except (ValueError, TypeError):
        return None


def derive_source_fy(source_file_name: str) -> int | None:
    """Extract filing year from filename like '2024 Apex Fiber.csv' -> 2024."""
    match = re.match(r"(\d{4})\s", source_file_name)
    if match:
        return int(match.group(1))
    return None


def compute_row_hash(row: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash for a normalized credit row.

    Uses a fixed set of columns in sorted order so the hash is stable
    across re-ingestion of the same source file.
    """
    hash_cols = sorted(
        k for k in row.keys()
        if k not in ("source_row_hash", "source_file", "source_fy", "credit_id")
    )
    canonical = "|".join(str(row.get(c) or "") for c in hash_cols)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# File parsing
# ---------------------------------------------------------------------------


def parse_usac_file(blob_bytes: bytes, file_type: str) -> list[dict[str, str]]:
    """Parse a USAC credit file (csv or xlsx) into a list of raw row dicts."""
    if file_type in ("xlsx", "xlsm"):
        return _parse_xlsx(blob_bytes)
    return _parse_csv(blob_bytes)


def _parse_csv(blob_bytes: bytes) -> list[dict[str, str]]:
    text = blob_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    return [dict(row) for row in reader]


def _parse_xlsx(blob_bytes: bytes) -> list[dict[str, str]]:
    from openpyxl import load_workbook

    wb = load_workbook(filename=io.BytesIO(blob_bytes), read_only=True, data_only=True)
    try:
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        headers = [str(h).strip() if h else "" for h in rows[0]]
        result = []
        for row in rows[1:]:
            if all(cell is None for cell in row):
                continue
            result.append({
                headers[i]: _xlsx_cell_to_str(cell)
                for i, cell in enumerate(row)
                if i < len(headers)
            })
        return result
    finally:
        wb.close()


def _xlsx_cell_to_str(cell: object) -> str:
    """Convert an openpyxl cell value to string, handling date/datetime."""
    if cell is None:
        return ""
    if isinstance(cell, datetime):
        return cell.date().isoformat()
    if isinstance(cell, date):
        return cell.isoformat()
    return str(cell).strip()


# ---------------------------------------------------------------------------
# Row normalization
# ---------------------------------------------------------------------------


def normalize_usac_rows(
    raw_rows: list[dict[str, str]],
    source_file: str,
) -> list[dict[str, Any]]:
    """Normalize raw CSV/XLSX rows to match USAC_CREDIT schema columns."""
    source_fy = derive_source_fy(source_file)
    normalized = []

    for raw in raw_rows:
        record: dict[str, Any] = {}
        for csv_col, db_col in _COLUMN_MAP.items():
            if db_col in _SKIP_KEYS:
                continue
            record[db_col] = (raw.get(csv_col) or "").strip()

        # Type conversions
        record["credit_amount"] = parse_currency(record.get("credit_amount"))
        record["estimate"] = record.get("estimate", "").strip()
        record["check_or_invoice_date"] = parse_date(record.get("check_or_invoice_date"))
        record["fa_date"] = parse_date(record.get("fa_date"))
        record["frn_seq"] = parse_integer(record.get("frn_seq"))
        record["upload_speed"] = parse_numeric(record.get("upload_speed"))
        record["download_speed"] = parse_numeric(record.get("download_speed"))
        record["related_circuit"] = record.get("related_circuit", "").strip() or None
        record["related_fa"] = record.get("related_fa", "").strip() or None

        # Derived fields
        record["source_file"] = source_file
        record["source_fy"] = source_fy

        # Compute hash for idempotency
        record["source_row_hash"] = compute_row_hash(record)

        normalized.append(record)

    return normalized


# ---------------------------------------------------------------------------
# Dimension extraction
# ---------------------------------------------------------------------------


def extract_frn_records(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract unique FRN (Funding Request Number) records for USAC_FRN."""
    seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        frn = (row.get("frn_number") or "").strip()
        if not frn:
            continue
        if frn not in seen:
            seen[frn] = {
                "frn_number": frn,
                "filing_co_inv_number": row.get("filing_co_inv_number"),
                "sc_inv_number": row.get("sc_inv_number"),
                "source_file": row.get("source_file"),
            }
    return list(seen.values())


def extract_hcp_records(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract unique HCP (Health Care Provider) records for USAC_HCP."""
    seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        hcp_no = (row.get("hcp_no") or "").strip()
        if not hcp_no:
            continue
        if hcp_no not in seen:
            seen[hcp_no] = {
                "hcp_no": hcp_no,
                "hcp_name": row.get("hcp_name"),
                "hcp_address_raw": row.get("hcp_address_raw"),
            }
    return list(seen.values())


# ---------------------------------------------------------------------------
# Snowflake MERGE SQL builders
# ---------------------------------------------------------------------------


def build_frn_merge() -> str:
    """MERGE statement for USAC_FRN (upsert by frn_number)."""
    return """
        MERGE INTO USAC_RHC_SCHEMA.USAC_FRN t
        USING (SELECT %s AS frn_number) s ON t.frn_number = s.frn_number
        WHEN MATCHED THEN UPDATE SET
            filing_co_inv_number = %s,
            sc_inv_number = %s,
            source_file = %s,
            updated_at = CURRENT_TIMESTAMP()
        WHEN NOT MATCHED THEN INSERT (
            frn_number, filing_co_inv_number, sc_inv_number, source_file
        ) VALUES (%s, %s, %s, %s)
    """


def frn_merge_params(record: dict[str, Any]) -> tuple:
    """Build parameter tuple for the FRN MERGE statement."""
    frn = record["frn_number"]
    filing = record.get("filing_co_inv_number")
    sc = record.get("sc_inv_number")
    sf = record.get("source_file")
    return (frn, filing, sc, sf, frn, filing, sc, sf)


def build_hcp_merge() -> str:
    """MERGE statement for USAC_HCP (upsert by hcp_no)."""
    return """
        MERGE INTO USAC_RHC_SCHEMA.USAC_HCP t
        USING (SELECT %s AS hcp_no) s ON t.hcp_no = s.hcp_no
        WHEN MATCHED THEN UPDATE SET
            hcp_name = %s,
            hcp_address_raw = %s,
            updated_at = CURRENT_TIMESTAMP()
        WHEN NOT MATCHED THEN INSERT (
            hcp_no, hcp_name, hcp_address_raw
        ) VALUES (%s, %s, %s)
    """


def hcp_merge_params(record: dict[str, Any]) -> tuple:
    """Build parameter tuple for the HCP MERGE statement."""
    hcp_no = record["hcp_no"]
    name = record.get("hcp_name")
    addr = record.get("hcp_address_raw")
    return (hcp_no, name, addr, hcp_no, name, addr)


def build_credit_merge() -> str:
    """MERGE statement for USAC_CREDIT (upsert by source_row_hash)."""
    return """
        MERGE INTO USAC_RHC_SCHEMA.USAC_CREDIT t
        USING (SELECT %s AS source_row_hash) s ON t.source_row_hash = s.source_row_hash
        WHEN NOT MATCHED THEN INSERT (
            frn_number, frn_seq, hcp_no,
            credit_type, credit_amount, check_or_invoice_date,
            credit_comment, estimate,
            related_circuit, related_fa, fa_date,
            new_circuit_status, carrier_name,
            circuit_account_number, circuit_old_account_number,
            circuit_sub_account, circuit_new_expense_type,
            circuit_description, circuit_number,
            upload_speed, upload_unit, download_speed, download_unit,
            filing_co_inv_number, sc_inv_number,
            source_row_hash, source_file, source_fy
        ) VALUES (
            %s, %s, %s,
            %s, %s, %s,
            %s, %s,
            %s, %s, %s,
            %s, %s,
            %s, %s,
            %s, %s,
            %s, %s,
            %s, %s, %s, %s,
            %s, %s,
            %s, %s, %s
        )
    """


def credit_merge_params(record: dict[str, Any]) -> tuple:
    """Build parameter tuple for the USAC_CREDIT MERGE statement."""
    return (
        record["source_row_hash"],  # match key
        record.get("frn_number"),
        record.get("frn_seq"),
        record.get("hcp_no"),
        record.get("credit_type"),
        record.get("credit_amount"),
        record.get("check_or_invoice_date"),
        record.get("credit_comment"),
        record.get("estimate"),
        record.get("related_circuit"),
        record.get("related_fa"),
        record.get("fa_date"),
        record.get("new_circuit_status"),
        record.get("carrier_name"),
        record.get("circuit_account_number"),
        record.get("circuit_old_account_number"),
        record.get("circuit_sub_account"),
        record.get("circuit_new_expense_type"),
        record.get("circuit_description"),
        record.get("circuit_number"),
        record.get("upload_speed"),
        record.get("upload_unit"),
        record.get("download_speed"),
        record.get("download_unit"),
        record.get("filing_co_inv_number"),
        record.get("sc_inv_number"),
        record["source_row_hash"],
        record.get("source_file"),
        record.get("source_fy"),
    )
