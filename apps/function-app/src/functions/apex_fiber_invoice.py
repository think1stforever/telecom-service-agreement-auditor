from __future__ import annotations

import io
import re
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import PurePath
from typing import Any, Sequence


_SERVICE_RE = re.compile(
    r"^\s*(?P<ordinal>\d+)\s+Service\s*#:\s*(?P<service>\S+)(?P<rest>.*)$",
    re.IGNORECASE,
)
_MONEY_RE = r"-?\$?[\d,]+\.\d{2}|\(\$?[\d,]+\.\d{2}\)"
_CHARGE_RE = re.compile(
    rf"^\s*(?P<type>MRC|NRC)\s+"
    rf"(?P<start>\d{{2}}/\d{{2}}/\d{{4}})"
    rf"(?:\s+(?P<end>\d{{2}}/\d{{2}}/\d{{4}}))?"
    rf"\s+(?P<base>{_MONEY_RE})"
    rf"(?:\s+(?P<extended>{_MONEY_RE}))?",
    re.IGNORECASE,
)
_INVOICE_NUMBER_RE = re.compile(r"\bInvoice\s*(?:Number|#)\s*:?\s*(?P<value>\d+)\b", re.IGNORECASE)
_INVOICE_DATE_RE = re.compile(r"\bInvoice\s*Date\s*:?\s*(?P<value>\d{2}/\d{2}/\d{4})\b", re.IGNORECASE)
_DUE_DATE_RE = re.compile(r"\bDue\s*Date\s*:?\s*(?P<value>\d{2}/\d{2}/\d{4})\b", re.IGNORECASE)
_SPEED_RE = re.compile(r"\b(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>Gbps|Gig|G|Mbps|M)\b", re.IGNORECASE)

_TOTAL_LABELS = {
    "total service charges": "service_charges",
    "total taxes and fees": "taxes_and_fees",
    "regulatory fee": "regulatory_fee",
    "surcharge": "surcharge",
    "current charges": "current_charges",
    "grand total": "grand_total",
    "late charge": "late_charge",
    "late payment charge": "late_charge",
    "amount due": "amount_due",
}


@dataclass(frozen=True)
class ApexFiberInvoiceLine:
    ordinal: int
    source_page: int
    service_number: str
    charge_type: str
    description: str | None
    circuit_id: str | None
    customer_circuit_id: str | None
    a_location: str | None
    z_location: str | None
    billing_period_start: date
    billing_period_end: date
    base_amount: Decimal
    extended_amount: Decimal
    raw_text: str

    def speed_mbps(self) -> Decimal | None:
        if not self.description:
            return None
        match = _SPEED_RE.search(self.description)
        if not match:
            return None
        value = Decimal(match.group("value"))
        unit = match.group("unit").casefold()
        if unit in {"gbps", "gig", "g"}:
            return value * Decimal("1000")
        return value

    def bridge_dict(self, invoice_number: str | None) -> dict[str, Any]:
        line_ref = f"{invoice_number or 'unknown'}:{self.ordinal}"
        speed = self.speed_mbps()
        line_class = "ADJUSTMENT" if self.extended_amount < 0 else "SERVICE"
        return {
            "line_ref": line_ref,
            "service_id": self.service_number,
            "circuit_id": self.circuit_id,
            "line_class": line_class,
            "speed_mbps": _money_text(speed) if speed is not None else None,
            "unit_cost": _money_text(self.extended_amount),
            "amount": _money_text(self.extended_amount),
            "billing_period_start": self.billing_period_start.isoformat(),
            "billing_period_end": self.billing_period_end.isoformat(),
            "source_page": self.source_page,
            "charge_type": self.charge_type,
        }


@dataclass(frozen=True)
class ApexFiberInvoice:
    source_file: str | None
    invoice_number: str | None
    invoice_date: date | None
    due_date: date | None
    page_count: int
    lines: tuple[ApexFiberInvoiceLine, ...] = ()
    totals: dict[str, Decimal] = field(default_factory=dict)

    def service_charge_total(self) -> Decimal:
        return sum((line.extended_amount for line in self.lines), Decimal("0.00"))

    def bridge_line_items(self) -> list[dict[str, Any]]:
        return [line.bridge_dict(self.invoice_number) for line in self.lines]


def extract_apex_fiber_invoice(pdf_bytes: bytes, source_file: str | None = None) -> ApexFiberInvoice:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        pages = [page.extract_text(layout=False) or "" for page in pdf.pages]
    return parse_apex_fiber_invoice_pages(pages, source_file=source_file)


def parse_apex_fiber_invoice_pages(
    page_texts: Sequence[str],
    *,
    source_file: str | None = None,
) -> ApexFiberInvoice:
    full_text = "\n".join(page_texts)
    lines: list[ApexFiberInvoiceLine] = []
    totals: dict[str, Decimal] = {}
    current: dict[str, Any] | None = None
    last_location_key: str | None = None

    for page_number, page_text in enumerate(page_texts, start=1):
        for raw_line in page_text.splitlines():
            text = raw_line.strip()
            if not text:
                continue
            _capture_total(text, totals)
            service_match = _SERVICE_RE.match(text)
            if service_match:
                if current is not None:
                    _flush_pending_charge(current, lines)
                current = {
                    "ordinal": len(lines) + 1,
                    "service_number": service_match.group("service"),
                    "source_page": page_number,
                    "raw_lines": [text],
                    "description": None,
                    "circuit_id": None,
                    "customer_circuit_id": None,
                    "a_location": None,
                    "z_location": None,
                    "pending_charge": None,
                }
                rest = service_match.group("rest").strip()
                if rest:
                    current["pending_charge"] = _CHARGE_RE.match(rest)
                last_location_key = None
                continue
            if current is None:
                continue
            current["raw_lines"].append(text)
            charge_match = _CHARGE_RE.match(text)
            if charge_match:
                _flush_pending_charge(current, lines)
                current["ordinal"] = len(lines) + 1
                lines.append(_line_from_match(current, charge_match))
                current["pending_charge"] = None
                last_location_key = None
                continue
            lowered = text.casefold()
            if lowered.startswith("circuitid:"):
                current["circuit_id"] = _blank_to_none(text.split(":", 1)[1])
                last_location_key = None
            elif lowered.startswith("custcircuitid:"):
                current["customer_circuit_id"] = _blank_to_none(text.split(":", 1)[1])
                last_location_key = None
            elif re.match(r"^a\s*:", text, flags=re.IGNORECASE):
                current["a_location"] = _blank_to_none(text.split(":", 1)[1])
                last_location_key = "a_location"
            elif re.match(r"^z\s*:", text, flags=re.IGNORECASE):
                current["z_location"] = _blank_to_none(text.split(":", 1)[1])
                last_location_key = "z_location"
            elif last_location_key and not _looks_like_service_metadata(text):
                current[last_location_key] = _append_text(current.get(last_location_key), text)
            elif current.get("description") is None and not _looks_like_service_metadata(text):
                current["description"] = text
                last_location_key = None

    if current is not None:
        _flush_pending_charge(current, lines)

    return ApexFiberInvoice(
        source_file=source_file,
        invoice_number=_find_invoice_number(full_text, source_file),
        invoice_date=_find_date(_INVOICE_DATE_RE, full_text),
        due_date=_find_date(_DUE_DATE_RE, full_text),
        page_count=len(page_texts),
        lines=tuple(lines),
        totals=totals,
    )


def _flush_pending_charge(current: dict[str, Any], lines: list[ApexFiberInvoiceLine]) -> None:
    pending_charge = current.get("pending_charge")
    if pending_charge is None:
        return
    current["ordinal"] = len(lines) + 1
    lines.append(_line_from_match(current, pending_charge))
    current["pending_charge"] = None


def service_month_bridge_line_items(
    invoices: Sequence[ApexFiberInvoice],
    month_start: date,
) -> list[dict[str, Any]]:
    month = date(month_start.year, month_start.month, 1)
    month_end = date(month.year, month.month, monthrange(month.year, month.month)[1])
    groups: dict[str, dict[str, Any]] = {}
    for invoice in invoices:
        for line in invoice.lines:
            if line.charge_type != "MRC":
                continue
            days = _overlap_days(
                line.billing_period_start,
                line.billing_period_end,
                month,
                month_end,
            )
            if days <= 0:
                continue
            key = line.service_number or line.circuit_id
            amount = _allocated_month_amount(line, month, month_end, days)
            normalized_monthly_rate = line.base_amount if line.extended_amount > 0 else Decimal("0")
            source_ref = line.bridge_dict(invoice.invoice_number)["line_ref"]
            existing = groups.get(key)
            if existing is None:
                speed = line.speed_mbps()
                groups[key] = {
                    "line_ref": f"{month.isoformat()}:{key}",
                    "service_id": line.service_number,
                    "circuit_id": line.circuit_id,
                    "line_class": "SERVICE",
                    "speed_mbps": _money_text(speed) if speed is not None else None,
                    "unit_cost": normalized_monthly_rate,
                    "amount": amount,
                    "billing_period_start": month.isoformat(),
                    "billing_period_end": month_end.isoformat(),
                    "source_line_refs": [source_ref],
                    "charge_type": "MRC",
                }
                continue
            existing["unit_cost"] += normalized_monthly_rate
            existing["amount"] += amount
            existing["source_line_refs"].append(source_ref)

    out = []
    for key in sorted(groups):
        line = dict(groups[key])
        if line["amount"] <= Decimal("0"):
            continue
        line["unit_cost"] = _money_text(line["unit_cost"])
        line["amount"] = _money_text(line["amount"])
        out.append(line)
    return out


def _line_from_match(current: dict[str, Any], match: re.Match[str]) -> ApexFiberInvoiceLine:
    start = _parse_us_date(match.group("start"))
    end = _parse_us_date(match.group("end")) if match.group("end") else start
    return ApexFiberInvoiceLine(
        ordinal=current["ordinal"],
        source_page=current["source_page"],
        service_number=current["service_number"],
        charge_type=match.group("type").upper(),
        description=current.get("description"),
        circuit_id=current.get("circuit_id"),
        customer_circuit_id=current.get("customer_circuit_id"),
        a_location=current.get("a_location"),
        z_location=current.get("z_location"),
        billing_period_start=start,
        billing_period_end=end,
        base_amount=_parse_money(match.group("base")),
        extended_amount=_parse_money(match.group("extended") or match.group("base")),
        raw_text="\n".join(current["raw_lines"]),
    )


def _find_invoice_number(full_text: str, source_file: str | None) -> str | None:
    match = _INVOICE_NUMBER_RE.search(full_text)
    if match:
        return match.group("value")
    if not source_file:
        return None
    filename = PurePath(source_file).name
    file_match = re.search(r"(?<!\d)(\d{7})(?!\d)", filename)
    return file_match.group(1) if file_match else None


def _find_date(pattern: re.Pattern[str], full_text: str) -> date | None:
    match = pattern.search(full_text)
    return _parse_us_date(match.group("value")) if match else None


def _capture_total(text: str, totals: dict[str, Decimal]) -> None:
    normalized = re.sub(r"\s+", " ", text.casefold()).strip()
    for label, key in _TOTAL_LABELS.items():
        if label not in normalized:
            continue
        amounts = re.findall(_MONEY_RE, text)
        if amounts:
            totals[key] = _parse_money(amounts[-1])
        return


def _parse_us_date(value: str) -> date:
    return datetime.strptime(value, "%m/%d/%Y").date()


def _parse_money(value: str) -> Decimal:
    text = value.strip()
    negative = text.startswith("(") and text.endswith(")")
    cleaned = re.sub(r"[^0-9.\-]", "", text)
    try:
        amount = Decimal(cleaned)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid money value: {value}") from exc
    return -amount if negative else amount


def _money_text(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _overlap_days(left_start: date, left_end: date, right_start: date, right_end: date) -> int:
    start = max(left_start, right_start)
    end = min(left_end, right_end)
    if end < start:
        return 0
    return (end - start).days + 1


def _allocated_month_amount(
    line: ApexFiberInvoiceLine,
    month_start: date,
    month_end: date,
    overlap_days: int,
) -> Decimal:
    if line.billing_period_start >= month_start and line.billing_period_end <= month_end:
        return line.extended_amount
    total_weight = _calendar_month_weight(line.billing_period_start, line.billing_period_end)
    if total_weight <= 0:
        return Decimal("0.00")
    monthly_amount = line.extended_amount / total_weight
    month_days = Decimal(monthrange(month_start.year, month_start.month)[1])
    return (monthly_amount * Decimal(overlap_days) / month_days).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )


def _calendar_month_weight(start: date, end: date) -> Decimal:
    current = date(start.year, start.month, 1)
    total = Decimal("0")
    while current <= end:
        days_in_month = monthrange(current.year, current.month)[1]
        segment_start = max(start, current)
        segment_end = min(end, date(current.year, current.month, days_in_month))
        if segment_start <= segment_end:
            total += Decimal((segment_end - segment_start).days + 1) / Decimal(days_in_month)
        current = date(current.year + 1, 1, 1) if current.month == 12 else date(current.year, current.month + 1, 1)
    return total


def _blank_to_none(value: str) -> str | None:
    stripped = value.strip()
    return stripped or None


def _append_text(current: str | None, continuation: str) -> str:
    return f"{current} {continuation}".strip() if current else continuation.strip()


def _looks_like_service_metadata(text: str) -> bool:
    lowered = text.casefold()
    return lowered.startswith(("circuitid:", "custcircuitid:", "a:", "z:"))
