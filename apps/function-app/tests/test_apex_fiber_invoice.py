from datetime import date
from decimal import Decimal

from src.functions.apex_fiber_invoice import (
    extract_apex_fiber_invoice,
    parse_apex_fiber_invoice_pages,
    service_month_bridge_line_items,
)


def test_parse_apex_fiber_invoice_preserves_repeated_service_periods():
    invoice = parse_apex_fiber_invoice_pages(
        [
            """
            Invoice Number: 1001001
            Invoice Date: 11/01/2025
            Due Date: 11/30/2025
            8 Service #: SVC-1004
            Ethernet . 1Gbps . Ethernet LAN (E-LAN)
            CircuitID: 900808-ENET-AFN
            A: 123 Main St
            Z: 456 Oak Ave
            MRC 10/28/2025 10/31/2025 $1,645.00 $212.26
            9 Service #: SVC-1004
            Ethernet . 1Gbps . Ethernet LAN (E-LAN)
            CircuitID: 900808-ENET-AFN
            A: 123 Main St
            Z: 456 Oak Ave
            MRC 11/01/2025 11/30/2025 $1,645.00 $1,645.00
            10 Service #: SVC-1004
            Ethernet . 1Gbps . Ethernet LAN (E-LAN)
            CircuitID: 900808-ENET-AFN
            A: 123 Main St
            Z: 456 Oak Ave
            MRC 12/01/2025 12/31/2025 $1,645.00 $1,645.00
            Total Service Charges $3,502.26
            Total Taxes and Fees $0.00
            Grand Total $3,502.26
            """
        ],
        source_file="2_1001001_Apex_Fiber_Networks_LLC_9000101_Nov25.pdf",
    )

    assert invoice.invoice_number == "1001001"
    assert invoice.invoice_date == date(2025, 11, 1)
    assert invoice.due_date == date(2025, 11, 30)
    assert len(invoice.lines) == 3
    assert [line.service_number for line in invoice.lines] == ["SVC-1004", "SVC-1004", "SVC-1004"]
    assert [line.billing_period_start for line in invoice.lines] == [
        date(2025, 10, 28),
        date(2025, 11, 1),
        date(2025, 12, 1),
    ]
    assert [line.billing_period_end for line in invoice.lines] == [
        date(2025, 10, 31),
        date(2025, 11, 30),
        date(2025, 12, 31),
    ]
    assert invoice.lines[0].base_amount == Decimal("1645.00")
    assert invoice.lines[0].extended_amount == Decimal("212.26")
    assert invoice.totals["service_charges"] == Decimal("3502.26")
    assert invoice.service_charge_total() == Decimal("3502.26")
    assert [line["line_ref"] for line in invoice.bridge_line_items()] == [
        "1001001:1",
        "1001001:2",
        "1001001:3",
    ]


def test_parse_apex_fiber_invoice_handles_nrc_and_wrapped_locations():
    invoice = parse_apex_fiber_invoice_pages(
        [
            """
            1 Service #: SVC-2001
            Ethernet . 100Gbps . Ethernet LAN (E-LAN)
            CustCircuitID: CUST-100G
            CircuitID: FL0273-DF0017
            A: 1800 Something Rd
            Building H
            NRC 06/01/2025 $382,533.33 $382,533.33
            Amount Due $592,084.01
            """
        ],
        source_file="2_1001003_Invoice.pdf",
    )

    assert len(invoice.lines) == 1
    line = invoice.lines[0]
    assert line.charge_type == "NRC"
    assert line.customer_circuit_id == "CUST-100G"
    assert line.circuit_id == "FL0273-DF0017"
    assert line.a_location == "1800 Something Rd Building H"
    assert line.z_location is None
    assert line.billing_period_start == date(2025, 6, 1)
    assert line.billing_period_end == date(2025, 6, 1)
    assert line.extended_amount == Decimal("382533.33")
    assert invoice.totals["amount_due"] == Decimal("592084.01")


def test_parse_apex_fiber_invoice_preserves_multiple_charges_in_one_service_block():
    invoice = parse_apex_fiber_invoice_pages(
        [
            """
            1 Service #: SVC-2001
            Ethernet . 100Gbps . Ethernet LAN (E-LAN)
            CircuitID: FL0273-DF0017
            MRC 06/01/2025 06/30/2025 $1,000.00 $1,000.00
            NRC 06/01/2025 $25.00 $25.00
            """
        ],
        source_file="2_1001003_Invoice.pdf",
    )

    assert len(invoice.lines) == 2
    assert [line.ordinal for line in invoice.lines] == [1, 2]
    assert [line.charge_type for line in invoice.lines] == ["MRC", "NRC"]
    assert [line.extended_amount for line in invoice.lines] == [
        Decimal("1000.00"),
        Decimal("25.00"),
    ]


def test_invoice_bridge_line_items_are_stable_and_money_is_serialized():
    invoice = parse_apex_fiber_invoice_pages(
        [
            """
            1 Service #: SVC-1001
            Internet . 100Mbps . Dedicated Internet Access
            CircuitID: 900352-INET-AFN
            MRC 12/01/2025 12/31/2025 $1,300.00 $1,300.00
            """
        ],
        source_file="2_1001002_Apex_Fiber_Networks_LLC_9000101_Dec25.pdf",
    )

    assert invoice.bridge_line_items() == [
        {
            "line_ref": "1001002:1",
            "service_id": "SVC-1001",
            "circuit_id": "900352-INET-AFN",
            "line_class": "SERVICE",
            "speed_mbps": "100.00",
            "unit_cost": "1300.00",
            "amount": "1300.00",
            "billing_period_start": "2025-12-01",
            "billing_period_end": "2025-12-31",
            "source_page": 1,
            "charge_type": "MRC",
        }
    ]


def test_negative_invoice_lines_bridge_as_adjustments():
    invoice = parse_apex_fiber_invoice_pages(
        [
            """
            1 Service #: SVC-1001
            Internet . 100Mbps . Dedicated Internet Access
            CircuitID: 900352-INET-AFN
            MRC 05/01/2025 05/31/2025 ($1,300.00) ($1,300.00)
            """
        ],
        source_file="2_1001004_credit.pdf",
    )

    assert invoice.bridge_line_items()[0]["line_class"] == "ADJUSTMENT"
    assert invoice.bridge_line_items()[0]["unit_cost"] == "-1300.00"


def test_service_month_bridge_line_items_allocate_and_group_by_service_month():
    invoice = parse_apex_fiber_invoice_pages(
        [
            """
            Invoice Number: 1001001
            1 Service #: SVC-1004 MRC 10/28/2025 10/31/2025 $1,645.00 $212.26
            Ethernet . 1Gbps . Ethernet LAN (E-LAN)
            CircuitID: 900808-ENET-AFN
            1 Service #: SVC-1004 MRC 12/01/2025 12/31/2025 $1,645.00 $1,645.00
            Ethernet . 1Gbps . Ethernet LAN (E-LAN)
            CircuitID: 900808-ENET-AFN
            1 Service #: SVC-1005 MRC 12/01/2025 12/31/2025 $1,645.00 $1,645.00
            Ethernet . 1Gbps . Ethernet LAN (E-LAN)
            CircuitID: 900809-ENET-AFN
            """
        ],
        source_file="2_1001001.pdf",
    )

    october = service_month_bridge_line_items([invoice], date(2025, 10, 1))
    december = service_month_bridge_line_items([invoice], date(2025, 12, 1))

    assert october == [
        {
            "line_ref": "2025-10-01:SVC-1004",
            "service_id": "SVC-1004",
            "circuit_id": "900808-ENET-AFN",
            "line_class": "SERVICE",
            "speed_mbps": "1000.00",
            "unit_cost": "1645.00",
            "amount": "212.26",
            "billing_period_start": "2025-10-01",
            "billing_period_end": "2025-10-31",
            "source_line_refs": ["1001001:1"],
            "charge_type": "MRC",
        }
    ]
    assert [line["line_ref"] for line in december] == [
        "2025-12-01:SVC-1004",
        "2025-12-01:SVC-1005",
    ]
    assert [line["unit_cost"] for line in december] == ["1645.00", "1645.00"]


def test_service_month_bridge_line_items_net_reversal_credits():
    invoice = parse_apex_fiber_invoice_pages(
        [
            """
            Invoice Number: 1001005
            1 Service #: SVC-1003 MRC 09/01/2025 09/30/2025 $1,350.00 $1,350.00
            Internet . 1Gbps . Dedicated Internet Access
            CircuitID: 900125-INET-AFN
            1 Service #: SVC-1003 MRC 08/01/2025 09/30/2025 $0.00 ($2,700.00)
            Internet . 1Gbps . Dedicated Internet Access
            CircuitID: 900125-INET-AFN
            1 Service #: SVC-2003 MRC 09/01/2025 09/30/2025 $2,300.00 $2,300.00
            Internet . 5Gbps . Dedicated Internet Access
            CircuitID: 900125-INET-AFN
            """
        ],
        source_file="2_1001005.pdf",
    )

    september = service_month_bridge_line_items([invoice], date(2025, 9, 1))

    assert [line["line_ref"] for line in september] == ["2025-09-01:SVC-2003"]
    assert september[0]["amount"] == "2300.00"
    assert september[0]["unit_cost"] == "2300.00"


def test_extract_apex_fiber_invoice_uses_pdfplumber_pages(monkeypatch):
    class FakePage:
        def __init__(self, text):
            self._text = text

        def extract_text(self, layout=False):
            assert layout is False
            return self._text

    class FakePdf:
        pages = [
            FakePage(
                "Invoice Number: 1001001\n"
                "1 Service #: S1\n"
                "Internet . 100Mbps . Dedicated Internet Access\n"
                "CircuitID: CKT-1\n"
                "MRC 12/01/2025 12/31/2025 $1.00 $1.00\n"
            )
        ]

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr("pdfplumber.open", lambda _: FakePdf())

    invoice = extract_apex_fiber_invoice(b"fake-pdf", source_file="invoice.pdf")

    assert invoice.invoice_number == "1001001"
    assert invoice.lines[0].circuit_id == "CKT-1"
