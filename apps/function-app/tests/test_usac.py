"""Unit tests for USAC RHC credit file parser (src/functions/usac.py)."""

from decimal import Decimal

import pytest

from src.functions.usac import (
    build_credit_merge,
    build_frn_merge,
    build_hcp_merge,
    compute_row_hash,
    credit_merge_params,
    derive_source_fy,
    extract_frn_records,
    extract_hcp_records,
    frn_merge_params,
    hcp_merge_params,
    normalize_usac_rows,
    parse_currency,
    parse_date,
    parse_integer,
    parse_numeric,
    parse_usac_file,
)


# ---------------------------------------------------------------------------
# parse_currency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("$585.27", Decimal("585.27")),
        ("$1,330.41", Decimal("1330.41")),
        ('"$1,330.41"', Decimal("1330.41")),
        ("$0.00", Decimal("0.00")),
        ("$-123.45", Decimal("-123.45")),
        ("1234.56", Decimal("1234.56")),
        ("", Decimal("0")),
        (None, Decimal("0")),
        ("   ", Decimal("0")),
        ("N/A", Decimal("0")),
    ],
)
def test_parse_currency(raw, expected):
    assert parse_currency(raw) == expected


# ---------------------------------------------------------------------------
# parse_date
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2/12/2026", "2026-02-12"),
        ("12/31/2024", "2024-12-31"),
        ("1/1/2025", "2025-01-01"),
        ("2025-03-15", "2025-03-15"),
        ("3/5/24", "2024-03-05"),
        ("", None),
        (None, None),
        ("   ", None),
        ("not-a-date", None),
    ],
)
def test_parse_date(raw, expected):
    assert parse_date(raw) == expected


# ---------------------------------------------------------------------------
# parse_numeric
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("100", Decimal("100")),
        ("1.5", Decimal("1.5")),
        ("  10  ", Decimal("10")),
        ("", None),
        (None, None),
        ("abc", None),
    ],
)
def test_parse_numeric(raw, expected):
    assert parse_numeric(raw) == expected


# ---------------------------------------------------------------------------
# parse_integer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("30", 30),
        ("  42  ", 42),
        ("0", 0),
        ("", None),
        (None, None),
        ("3.5", None),
        ("abc", None),
    ],
)
def test_parse_integer(raw, expected):
    assert parse_integer(raw) == expected


# ---------------------------------------------------------------------------
# derive_source_fy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("2024 Apex Fiber.csv", 2024),
        ("2025 MetroWave Telecom.xlsx", 2025),
        ("Apex Fiber.csv", None),
        ("report_2024.csv", None),
        ("", None),
    ],
)
def test_derive_source_fy(filename, expected):
    assert derive_source_fy(filename) == expected


# ---------------------------------------------------------------------------
# compute_row_hash -- deterministic and stable
# ---------------------------------------------------------------------------


def test_compute_row_hash_deterministic():
    row = {"credit_type": "Check", "credit_amount": Decimal("585.27"), "frn_number": "123"}
    h1 = compute_row_hash(row)
    h2 = compute_row_hash(row)
    assert h1 == h2
    assert len(h1) == 64  # SHA-256 hex


def test_compute_row_hash_excludes_metadata():
    row = {"credit_type": "Check", "credit_amount": Decimal("585.27")}
    h1 = compute_row_hash({**row, "source_file": "a.csv", "source_fy": 2024})
    h2 = compute_row_hash({**row, "source_file": "b.csv", "source_fy": 2025})
    assert h1 == h2


def test_compute_row_hash_differs_for_different_data():
    row1 = {"credit_type": "Check", "credit_amount": Decimal("585.27")}
    row2 = {"credit_type": "Check", "credit_amount": Decimal("100.00")}
    assert compute_row_hash(row1) != compute_row_hash(row2)


# ---------------------------------------------------------------------------
# parse_usac_file -- CSV
# ---------------------------------------------------------------------------

SAMPLE_CSV = (
    "Credit Type,Credit Amount,Check or Invoice Date,FRN,FRN ID,HCP NO.,HCP Name,"
    "Carrier,CIRCUIT NUMBER,New Circuit Status\r\n"
    'Check,"$585.27",2/12/2026,20259900001,30,90001,'
    '"Meridian Coastal Medical Center",'
    '"Apex Fiber Networks, LLC",900100-ENET-AFN,Active Urban\r\n'
)


def test_parse_usac_file_csv():
    rows = parse_usac_file(SAMPLE_CSV.encode("utf-8"), "csv")
    assert len(rows) == 1
    assert rows[0]["Credit Type"] == "Check"
    assert rows[0]["Credit Amount"] == "$585.27"
    assert rows[0]["FRN"] == "20259900001"
    assert rows[0]["Carrier"] == "Apex Fiber Networks, LLC"


def test_parse_usac_file_csv_utf8_bom():
    bom_csv = b"\xef\xbb\xbf" + SAMPLE_CSV.encode("utf-8")
    rows = parse_usac_file(bom_csv, "csv")
    assert len(rows) == 1
    assert "Credit Type" in rows[0]


# ---------------------------------------------------------------------------
# normalize_usac_rows
# ---------------------------------------------------------------------------


def test_normalize_usac_rows_basic():
    raw_rows = parse_usac_file(SAMPLE_CSV.encode("utf-8"), "csv")
    result = normalize_usac_rows(raw_rows, "2024 Apex Fiber.csv")

    assert len(result) == 1
    row = result[0]

    assert row["credit_type"] == "Check"
    assert row["credit_amount"] == Decimal("585.27")
    assert row["check_or_invoice_date"] == "2026-02-12"
    assert row["frn_number"] == "20259900001"
    assert row["frn_seq"] == 30
    assert row["hcp_no"] == "90001"
    assert row["carrier_name"] == "Apex Fiber Networks, LLC"
    assert row["circuit_number"] == "900100-ENET-AFN"
    assert row["new_circuit_status"] == "Active Urban"
    assert row["source_file"] == "2024 Apex Fiber.csv"
    assert row["source_fy"] == 2024
    assert row["source_row_hash"] is not None
    assert len(row["source_row_hash"]) == 64


def test_normalize_usac_rows_skips_duplicate_columns():
    """Ensure _carrier_name_dup and _expense_type_dup are not in output."""
    raw_rows = parse_usac_file(SAMPLE_CSV.encode("utf-8"), "csv")
    result = normalize_usac_rows(raw_rows, "2024 Apex Fiber.csv")
    row = result[0]
    assert "_carrier_name_dup" not in row
    assert "_expense_type_dup" not in row


def test_normalize_usac_rows_empty_optional_fields():
    csv_data = (
        "Credit Type,Credit Amount,Check or Invoice Date,FRN,FRN ID,HCP NO.,HCP Name,"
        "Carrier,CIRCUIT NUMBER,Related Circuit,Related FA\r\n"
        "Check,$100.00,1/1/2025,123,1,999,Test Hospital,Vendor,CKT-1,,\r\n"
    )
    raw_rows = parse_usac_file(csv_data.encode("utf-8"), "csv")
    result = normalize_usac_rows(raw_rows, "2025 Vendor.csv")
    row = result[0]
    assert row["related_circuit"] is None
    assert row["related_fa"] is None


# ---------------------------------------------------------------------------
# extract_frn_records
# ---------------------------------------------------------------------------


def test_extract_frn_records_deduplicates():
    rows = [
        {"frn_number": "123", "filing_co_inv_number": "F1", "sc_inv_number": "S1", "source_file": "a.csv"},
        {"frn_number": "123", "filing_co_inv_number": "F2", "sc_inv_number": "S2", "source_file": "a.csv"},
        {"frn_number": "456", "filing_co_inv_number": "F3", "sc_inv_number": "S3", "source_file": "a.csv"},
    ]
    result = extract_frn_records(rows)
    assert len(result) == 2
    frn_numbers = {r["frn_number"] for r in result}
    assert frn_numbers == {"123", "456"}


def test_extract_frn_records_skips_empty():
    rows = [
        {"frn_number": "", "filing_co_inv_number": "F1", "sc_inv_number": "S1", "source_file": "a.csv"},
        {"frn_number": "  ", "filing_co_inv_number": "F2", "sc_inv_number": "S2", "source_file": "a.csv"},
    ]
    result = extract_frn_records(rows)
    assert len(result) == 0


# ---------------------------------------------------------------------------
# extract_hcp_records
# ---------------------------------------------------------------------------


def test_extract_hcp_records_deduplicates():
    rows = [
        {"hcp_no": "90001", "hcp_name": "Hospital A", "hcp_address_raw": "123 Main St"},
        {"hcp_no": "90001", "hcp_name": "Hospital A", "hcp_address_raw": "123 Main St"},
        {"hcp_no": "60001", "hcp_name": "Hospital B", "hcp_address_raw": "456 Oak Ave"},
    ]
    result = extract_hcp_records(rows)
    assert len(result) == 2
    hcp_numbers = {r["hcp_no"] for r in result}
    assert hcp_numbers == {"90001", "60001"}


def test_extract_hcp_records_skips_empty():
    rows = [
        {"hcp_no": "", "hcp_name": "Hospital", "hcp_address_raw": "Addr"},
    ]
    result = extract_hcp_records(rows)
    assert len(result) == 0


# ---------------------------------------------------------------------------
# MERGE SQL builders -- structure validation
# ---------------------------------------------------------------------------


def test_build_frn_merge_contains_merge_keyword():
    sql = build_frn_merge()
    assert "MERGE INTO USAC_RHC_SCHEMA.USAC_FRN" in sql
    assert "WHEN MATCHED" in sql
    assert "WHEN NOT MATCHED" in sql


def test_build_hcp_merge_contains_merge_keyword():
    sql = build_hcp_merge()
    assert "MERGE INTO USAC_RHC_SCHEMA.USAC_HCP" in sql
    assert "WHEN MATCHED" in sql
    assert "WHEN NOT MATCHED" in sql


def test_build_credit_merge_insert_only():
    """USAC_CREDIT uses insert-only (no UPDATE on match) to preserve history."""
    sql = build_credit_merge()
    assert "MERGE INTO USAC_RHC_SCHEMA.USAC_CREDIT" in sql
    assert "WHEN NOT MATCHED" in sql
    assert "WHEN MATCHED" not in sql


# ---------------------------------------------------------------------------
# Merge param builders
# ---------------------------------------------------------------------------


def test_frn_merge_params_order():
    record = {
        "frn_number": "20259900001",
        "filing_co_inv_number": "INV001",
        "sc_inv_number": "SC001",
        "source_file": "2024 Apex Fiber.csv",
    }
    params = frn_merge_params(record)
    assert len(params) == 8
    # Match key first, then update cols, then insert cols
    assert params[0] == "20259900001"
    assert params[4] == "20259900001"


def test_hcp_merge_params_order():
    record = {
        "hcp_no": "90001",
        "hcp_name": "Hospital",
        "hcp_address_raw": "123 St",
    }
    params = hcp_merge_params(record)
    assert len(params) == 6
    assert params[0] == "90001"
    assert params[3] == "90001"


def test_credit_merge_params_length():
    record = {
        "source_row_hash": "abc123",
        "frn_number": "123",
        "frn_seq": 30,
        "hcp_no": "999",
        "credit_type": "Check",
        "credit_amount": Decimal("585.27"),
        "check_or_invoice_date": "2026-02-12",
        "credit_comment": "Comment",
        "estimate": "",
        "related_circuit": None,
        "related_fa": None,
        "fa_date": None,
        "new_circuit_status": "Active Urban",
        "carrier_name": "Apex Fiber",
        "circuit_account_number": "9000101",
        "circuit_old_account_number": None,
        "circuit_sub_account": None,
        "circuit_new_expense_type": "Ethernet",
        "circuit_description": "Ethernet #22",
        "circuit_number": "900100-ENET-AFN",
        "upload_speed": Decimal("100"),
        "upload_unit": "Mbps",
        "download_speed": Decimal("100"),
        "download_unit": "Mbps",
        "filing_co_inv_number": "INV1",
        "sc_inv_number": "SC1",
        "source_file": "2024 Apex Fiber.csv",
        "source_fy": 2024,
    }
    params = credit_merge_params(record)
    # 1 match key + 28 insert values = 29
    assert len(params) == 29
    assert params[0] == "abc123"  # match key


# ---------------------------------------------------------------------------
# Idempotency -- same input produces same hash
# ---------------------------------------------------------------------------


def test_idempotency_same_csv_same_hashes():
    """Re-parsing the same CSV produces identical source_row_hash values."""
    rows1 = normalize_usac_rows(
        parse_usac_file(SAMPLE_CSV.encode("utf-8"), "csv"),
        "2024 Apex Fiber.csv",
    )
    rows2 = normalize_usac_rows(
        parse_usac_file(SAMPLE_CSV.encode("utf-8"), "csv"),
        "2024 Apex Fiber.csv",
    )
    assert rows1[0]["source_row_hash"] == rows2[0]["source_row_hash"]
