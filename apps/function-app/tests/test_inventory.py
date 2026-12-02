import io
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from src.functions import inventory
from src.functions.inventory import (
    build_merge_statement,
    derive_snapshot_date,
    inventory_snapshot_matches_invoice_lines,
    merge_params,
    normalize_record,
    normalize_rows,
    parse_currency_to_number,
    parse_inventory_rows,
    parse_speed_to_mbps,
    reconcile_inventory_snapshot,
)


CSV_HEADER = (
    "Service Number,Status,Service Summary,Circuit ID,Service Type,"
    "Service Category,Service Speed,MRC,LOC A,Handoff A,Handoff Z,IP Block,"
    "A-B Number,MSA Number,Contract"
)
CSV_ROW = (
    'SVC-1002,Active,"100Mbps DIA: 17315 Meadowbrook Rd, Clearwater, CA 90799",'
    "900768-INET-AFN,Dedicated Internet Access,Internet,100Mbps,"
    '"$1,100","17315 Meadowbrook Rd, Clearwater, CA 90799",1000T (Copper),,'
    "/30,A1000-B2000,MSA-1001,Master Telecom Agreement"
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("100Mbps", 100.0),
        ("1Gbps", 1000.0),
        ("10 Gbps", 10000.0),
        ("1.5Mbps", 1.5),
        ("500000Kbps", 500.0),
        ("100", 100.0),
        ("", None),
        (None, None),
        ("garbage", None),
        ("N/A", None),
    ],
)
def test_parse_speed_to_mbps(raw, expected):
    assert parse_speed_to_mbps(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("$1,100", 1100.0),
        ("$1,234.56", 1234.56),
        ("$800", 800.0),
        ("1100", 1100.0),
        ("", None),
        (None, None),
        ("N/A", None),
    ],
)
def test_parse_currency_to_number(raw, expected):
    parsed = parse_currency_to_number(raw)
    assert parsed == (Decimal(str(expected)) if expected is not None else None)


def test_derive_snapshot_date_prefers_metadata_month():
    result = derive_snapshot_date({"reporting_month": "2025-09"}, "anything.csv", None)
    assert result == date(2025, 9, 1)


def test_derive_snapshot_date_metadata_full_date():
    result = derive_snapshot_date({"reporting_month": "2025-09-15"}, "x.csv", None)
    assert result == date(2025, 9, 15)


def test_derive_snapshot_date_parses_month_name_filename():
    result = derive_snapshot_date(
        None, "MeridianHealth_List_of_Services_September_2025.csv", None
    )
    assert result == date(2025, 9, 1)


def test_derive_snapshot_date_parses_numeric_filename():
    result = derive_snapshot_date(None, "inventory_2025_09.xlsx", None)
    assert result == date(2025, 9, 1)


def test_derive_snapshot_date_parses_dotted_day_month_year_filename():
    result = derive_snapshot_date(
        None, "Meridian Health - List of Services - 02.02.2026.csv", None
    )
    assert result == date(2026, 2, 2)


def test_derive_snapshot_date_falls_back_to_last_modified():
    last_modified = datetime(2024, 3, 4, 12, 0, tzinfo=timezone.utc)
    result = derive_snapshot_date(None, "no_date_here.csv", last_modified)
    assert result == date(2024, 3, 4)


def test_derive_snapshot_date_final_fallback_is_today():
    before = datetime.now(timezone.utc).date()
    result = derive_snapshot_date(None, "no_date_here.csv", None)
    after = datetime.now(timezone.utc).date()
    assert before <= result <= after


def test_parse_inventory_rows_csv_returns_raw_dicts():
    data = (CSV_HEADER + "\n" + CSV_ROW + "\n").encode("utf-8")
    rows = parse_inventory_rows(data, "csv")
    assert len(rows) == 1
    assert rows[0]["Circuit ID"] == "900768-INET-AFN"
    assert rows[0]["Service Speed"] == "100Mbps"


def test_parse_inventory_rows_preserves_duplicate_headers_by_position():
    data = (
        "Service Number,Circuit ID,Account Number,Account Number,MRC\n"
        "S1,CKT-1,A1000-B2000,second-value,$1.23\n"
    ).encode("utf-8")

    rows = parse_inventory_rows(data, "csv")

    assert rows == [
        {
            "Service Number": "S1",
            "Circuit ID": "CKT-1",
            "Account Number": "A1000-B2000",
            "Account Number__2": "second-value",
            "MRC": "$1.23",
        }
    ]


def test_parse_inventory_rows_xlsx_returns_raw_dicts():
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(CSV_HEADER.split(","))
    ws.append(
        [
            "SVC-1002", "Active", "100Mbps DIA", "900768-INET-AFN",
            "Dedicated Internet Access", "Internet", "100Mbps", "$1,100",
            "17315 Meadowbrook Rd", "1000T (Copper)", "", "/30",
            "A1000-B2000", "MSA-1001", "Master Telecom Agreement",
        ]
    )
    buffer = io.BytesIO()
    wb.save(buffer)

    rows = parse_inventory_rows(buffer.getvalue(), "xlsx")
    assert len(rows) == 1
    assert rows[0]["Circuit ID"] == "900768-INET-AFN"


def test_normalize_record_maps_and_parses():
    raw = dict(zip(CSV_HEADER.split(","), [
        "SVC-1002", "Active", "100Mbps DIA: 17315 Meadowbrook Rd",
        "900768-INET-AFN", "Dedicated Internet Access", "Internet", "100Mbps",
        "$1,100", "17315 Meadowbrook Rd, Clearwater, CA 90799", "1000T (Copper)",
        "", "/30", "A1000-B2000", "MSA-1001", "Master Telecom Agreement",
    ]))
    record = normalize_record(raw, date(2025, 9, 1), "ACME")

    assert record["circuit_id"] == "900768-INET-AFN"
    assert record["snapshot_date"] == "2025-09-01"
    assert record["service_number"] == "SVC-1002"
    assert record["status"] == "Active"
    assert record["service_type"] == "Dedicated Internet Access"
    assert record["service_category"] == "Internet"
    assert record["service_speed"] == "100Mbps"
    assert record["service_speed_mbps"] == 100.0
    assert record["mrc"] == Decimal("1100")
    assert record["a_location_address"] == "17315 Meadowbrook Rd, Clearwater, CA 90799"
    assert record["handoff_a"] == "1000T (Copper)"
    assert record["handoff_z"] is None
    assert record["ip_block"] == "/30"
    assert record["ab_number"] == "A1000-B2000"
    assert record["account_scope_key"] == "b2000"
    assert record["msa_number"] == "MSA-1001"
    assert record["contract"] == "Master Telecom Agreement"
    assert record["install_date"] is None
    assert record["vendor"] == "ACME"


def test_normalize_record_supports_real_crown_castle_aliases():
    raw = {
        "Service Number": "SVC-1002",
        "Status": "Active",
        "Circuit ID": "900768-INET-AFN",
        "Service Type": "Dedicated Internet Access",
        "Service Category": "Internet",
        "Service Speed": "1Gbps",
        "MRC": "$1,100.25",
        "Account Number": "A1000-B2000",
        "Order Number": "ORD-123",
    }

    record = normalize_record(raw, date(2026, 7, 1), "Apex Fiber")

    assert record["account_scope_key"] == "b2000"
    assert record["ab_number"] == "A1000-B2000"
    assert record["order_number"] == "ORD-123"
    assert record["mrc"] == Decimal("1100.25")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("A1000-B2000", "b2000"),
        ("B2000", "b2000"),
        ("billing-record: B2000", "b2000"),
        ("123456", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_account_scope_key_uses_billing_reference_only(raw, expected):
    assert inventory.extract_account_scope_key(raw) == expected


def test_normalize_record_captures_z_location_address():
    raw = {
        "Service Number": "SVC-1002",
        "Status": "Active",
        "Service Summary": "100Mbps DIA",
        "Circuit ID": "900768-INET-AFN",
        "Service Type": "Dedicated Internet Access",
        "Service Category": "Internet",
        "Service Speed": "100Mbps",
        "MRC": "$1,100",
        "LOC A": "17315 Meadowbrook Rd, Clearwater, CA",
        "LOC Z": "456 Oak Ave, Portland, OR",
        "Handoff A": "1000T (Copper)",
        "Handoff Z": "",
        "IP Block": "/30",
        "A-B Number": "A1000-B2000",
        "MSA Number": "MSA-1001",
        "Contract": "Master Telecom Agreement",
    }
    record = normalize_record(raw, date(2025, 9, 1), "ApexFiber")

    assert record["a_location_address"] == "17315 Meadowbrook Rd, Clearwater, CA"
    assert record["z_location_address"] == "456 Oak Ave, Portland, OR"


def test_normalize_record_z_location_address_none_when_absent():
    raw = {
        "Service Number": "SVC-1002",
        "Status": "Active",
        "Service Summary": "summary",
        "Circuit ID": "900768-INET-AFN",
        "Service Type": "DIA",
        "Service Category": "Internet",
        "Service Speed": "100Mbps",
        "MRC": "$1,100",
        "LOC A": "17315 Meadowbrook Rd",
        "Handoff A": "1000T",
        "Handoff Z": "",
        "IP Block": "/30",
        "A-B Number": "A1",
        "MSA Number": "MSA1",
        "Contract": "Agreement",
    }
    record = normalize_record(raw, date(2025, 9, 1), "ApexFiber")

    assert record["z_location_address"] is None


def test_normalize_record_skips_blank_circuit_id():
    raw = dict(zip(CSV_HEADER.split(","), [
        "SVC-1002", "Active", "summary", "", "type", "cat", "100Mbps",
        "$1,100", "addr", "h-a", "h-z", "/30", "ab", "msa", "contract",
    ]))
    assert normalize_record(raw, date(2025, 9, 1), "ACME") is None


def test_normalize_rows_filters_invalid():
    rows = parse_inventory_rows((CSV_HEADER + "\n" + CSV_ROW + "\n").encode("utf-8"), "csv")
    records = normalize_rows(rows, date(2025, 9, 1), "ACME")
    assert len(records) == 1
    assert records[0]["circuit_id"] == "900768-INET-AFN"


def test_build_merge_statement_targets_table_and_keys():
    sql = build_merge_statement()
    assert "MERGE INTO VENDOR_INVENTORY.SERVICE_INVENTORY" in sql
    assert "t.circuit_id = s.circuit_id" in sql
    assert "t.snapshot_date = s.snapshot_date" in sql


def test_merge_params_shape():
    record = normalize_record(
        dict(zip(CSV_HEADER.split(","), [
            "SVC-1002", "Active", "summary", "900768-INET-AFN", "type", "cat",
            "100Mbps", "$1,100", "addr", "h-a", "", "/30", "A1000-B2000", "msa", "contract",
        ])),
        date(2025, 9, 1),
        "ACME",
    )
    params = merge_params(record, record_source="file.csv")
    assert len(params) == 42
    assert params[0] == "900768-INET-AFN"
    assert params[1] == "2025-09-01"
    assert params[10] == "b2000"


def test_inventory_snapshot_matches_each_invoice_circuit_or_service():
    invoice_lines = [
        {"circuit_id": "Circuit-1", "service_id": "service-1"},
        {"service_id": "service-2"},
    ]
    inventory_rows = [
        {
            "SNAPSHOT_DATE": date(2026, 2, 1),
            "CIRCUIT_ID": "circuit-1",
            "SERVICE_NUMBER": "ignored-service",
        },
        {
            "SNAPSHOT_DATE": date(2026, 2, 1),
            "CIRCUIT_ID": "circuit-2",
            "SERVICE_NUMBER": "service-2",
        },
    ]

    assert inventory_snapshot_matches_invoice_lines(invoice_lines, inventory_rows) is True


def test_inventory_snapshot_rejects_multiple_dates_or_unmatched_invoice_lines():
    invoice_lines = [{"circuit_id": "Circuit-1", "service_id": "service-1"}]
    duplicate_dates = [
        {"SNAPSHOT_DATE": date(2026, 2, 1), "CIRCUIT_ID": "Circuit-1"},
        {"SNAPSHOT_DATE": date(2026, 2, 15), "CIRCUIT_ID": "Circuit-1"},
    ]
    unmatched_line = [{"SNAPSHOT_DATE": date(2026, 2, 1), "CIRCUIT_ID": "Circuit-2"}]

    assert inventory_snapshot_matches_invoice_lines(invoice_lines, duplicate_dates) is False
    assert inventory_snapshot_matches_invoice_lines(invoice_lines, unmatched_line) is False


def test_reconcile_inventory_snapshot_returns_clean_finance_summary_for_matches():
    invoice_lines = [
        {
            "line_ref": "2025-12-01:S1",
            "service_id": "S1",
            "circuit_id": "CKT-1",
            "unit_cost": "100.00",
            "amount": "100.00",
        }
    ]
    inventory_rows = [
        {
            "service_number": "S1",
            "circuit_id": "CKT-1",
            "status": "Active",
            "mrc": Decimal("100.00"),
        }
    ]

    result = reconcile_inventory_snapshot(invoice_lines, inventory_rows)

    assert result["anomalies"] == []
    assert result["finance_summary"] == {
        "currency": "USD",
        "invoice_total": "100.00",
        "line_items_analyzed": 1,
        "anomalies_detected": 0,
        "potential_financial_impact": "0.00",
        "potential_underbilling": "0.00",
        "review_population_before": 1,
        "review_population_after": 0,
        "review_population_reduction_count": 1,
        "review_population_reduction_percent": "100.00",
        "review_population_reduction_statement": (
            "Instead of asking Finance to review 1 charge, "
            "we've reduced the review population to 0 exceptions "
            "that actually require attention."
        ),
    }


def test_reconcile_inventory_snapshot_flags_missing_unsupported_and_rate_mismatch():
    invoice_lines = [
        {
            "line_ref": "2025-12-01:S1",
            "service_id": "S1",
            "circuit_id": "CKT-1",
            "unit_cost": "110.00",
            "amount": "110.00",
        },
        {
            "line_ref": "2025-12-01:S3",
            "service_id": "S3",
            "circuit_id": "CKT-3",
            "unit_cost": "50.00",
            "amount": "50.00",
        },
    ]
    inventory_rows = [
        {
            "service_number": "S1",
            "circuit_id": "CKT-1",
            "status": "Active",
            "mrc": Decimal("100.00"),
        },
        {
            "service_number": "S2",
            "circuit_id": "CKT-2",
            "status": "Active",
            "mrc": Decimal("70.00"),
        },
        {
            "service_number": "S4",
            "circuit_id": "CKT-4",
            "status": "Pending",
            "mrc": Decimal("999.00"),
        },
    ]

    result = reconcile_inventory_snapshot(invoice_lines, inventory_rows)

    assert [item["rule_id"] for item in result["anomalies"]] == ["C1", "C2", "C3"]
    assert [item["financial_impact"] for item in result["anomalies"]] == ["70.00", "50.00", "10.00"]
    assert result["finance_summary"]["anomalies_detected"] == 3
    assert result["finance_summary"]["potential_financial_impact"] == "60.00"
    assert result["finance_summary"]["potential_underbilling"] == "70.00"


def test_reconcile_inventory_snapshot_deduplicates_service_month_exposure():
    invoice_lines = [
        {
            "line_ref": "2025-12-01:S1",
            "service_id": "S1",
            "circuit_id": "CKT-1",
            "unit_cost": "100.00",
        }
    ]
    inventory_rows = [
        {
            "service_number": "S1",
            "circuit_id": "CKT-1",
            "status": "Active",
            "mrc": "100.00",
            "snapshot_date": "2025-12-01",
        },
        {
            "service_number": "S1",
            "circuit_id": "CKT-1",
            "status": "Active",
            "mrc": "100.00",
            "snapshot_date": "2026-01-01",
        },
    ]

    result = reconcile_inventory_snapshot(invoice_lines, inventory_rows)

    assert result["anomalies"] == []


def test_reconcile_inventory_snapshot_ignores_negative_adjustment_as_active_mrc():
    invoice_lines = [
        {
            "line_ref": "2025-12-01:S1-credit",
            "service_id": "S1",
            "circuit_id": "CKT-1",
            "line_class": "ADJUSTMENT",
            "unit_cost": "-100.00",
        }
    ]
    inventory_rows = [
        {
            "service_number": "S1",
            "circuit_id": "CKT-1",
            "status": "Active",
            "mrc": "100.00",
            "snapshot_date": "2025-12-01",
        }
    ]

    result = reconcile_inventory_snapshot(invoice_lines, inventory_rows)

    assert [item["anomaly_type"] for item in result["anomalies"]] == [
        "ACTIVE_INVENTORY_NOT_BILLED"
    ]
    assert result["finance_summary"]["line_items_analyzed"] == 0
    assert result["finance_summary"]["potential_financial_impact"] == "0.00"
    assert result["finance_summary"]["potential_underbilling"] == "100.00"


def test_reconcile_inventory_snapshot_ignores_nrc_charge_type_as_active_mrc():
    invoice_lines = [
        {
            "line_ref": "2025-12-01:S1-nrc",
            "service_id": "S1",
            "circuit_id": "CKT-1",
            "line_class": "SERVICE",
            "charge_type": "NRC",
            "unit_cost": "250.00",
            "amount": "250.00",
        }
    ]

    result = reconcile_inventory_snapshot(invoice_lines, [])

    assert result["anomalies"] == []
    assert result["finance_summary"]["line_items_analyzed"] == 0
    assert result["finance_summary"]["potential_financial_impact"] == "0.00"


def test_reconcile_inventory_snapshot_uses_latest_status_before_active_filter():
    invoice_lines = [
        {
            "line_ref": "2025-12-01:S1",
            "service_id": "S1",
            "circuit_id": "CKT-1",
            "unit_cost": "100.00",
        }
    ]
    inventory_rows = [
        {
            "service_number": "S1",
            "circuit_id": "CKT-1",
            "status": "Active",
            "mrc": "100.00",
            "snapshot_date": "2025-12-01",
        },
        {
            "service_number": "S1",
            "circuit_id": "CKT-1",
            "status": "Disconnected",
            "mrc": "100.00",
            "snapshot_date": "2026-01-01",
        },
    ]

    result = reconcile_inventory_snapshot(invoice_lines, inventory_rows)

    assert [item["rule_id"] for item in result["anomalies"]] == ["C2"]
