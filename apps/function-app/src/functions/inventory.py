from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Optional

_TARGET_TABLE = "VENDOR_INVENTORY.SERVICE_INVENTORY"

_HEADER_MAP = {
    "service number": "service_number",
    "status": "status",
    "service summary": "service_summary",
    "circuit id": "circuit_id",
    "service type": "service_type",
    "service category": "service_category",
    "service speed": "service_speed",
    "mrc": "mrc",
    "loc a": "a_location_address",
    "loc z": "z_location_address",
    "handoff a": "handoff_a",
    "handoff z": "handoff_z",
    "ip block": "ip_block",
    "account number": "ab_number",
    "a number": "ab_number",
    "a-b number": "ab_number",
    "billing record": "billing_reference",
    "billing number": "billing_reference",
    "msa number": "msa_number",
    "contract": "contract",
    "order number": "order_number",
}

_SPEED_UNIT_TO_MBPS = {
    "kbps": 0.001,
    "k": 0.001,
    "mbps": 1.0,
    "m": 1.0,
    "gbps": 1000.0,
    "g": 1000.0,
    "tbps": 1_000_000.0,
    "t": 1_000_000.0,
}

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_MERGE_COLUMNS = [
    "service_number", "status", "service_summary", "service_type",
    "service_category", "service_speed", "service_speed_mbps", "mrc",
    "account_scope_key",
    "a_location_address", "handoff_a", "handoff_z", "ip_block", "ab_number",
    "msa_number", "contract", "install_date", "vendor", "record_source",
]
_NON_MRC_CHARGE_TYPES = frozenset({"adjustment", "credit", "nrc", "reversal"})


def parse_speed_to_mbps(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text:
        return None
    match = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([a-z]+)?$", text)
    if not match:
        return None
    value = float(match.group(1))
    unit = (match.group(2) or "mbps").strip()
    factor = _SPEED_UNIT_TO_MBPS.get(unit)
    if factor is None:
        return None
    return value * factor


def parse_currency_to_number(raw) -> Optional[Decimal]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", text)
    if cleaned in ("", "-", ".", "-.", "."):
        return None
    try:
        return Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None


def _parse_iso_month(text: str) -> Optional[date]:
    match = re.match(r"^(\d{4})-(\d{2})(?:-(\d{2}))?$", text.strip())
    if not match:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    day = int(match.group(3) or 1)
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _parse_date_from_name(name: str) -> Optional[date]:
    base = name.replace("\\", "/").split("/")[-1].lower()
    dotted_date = re.search(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)", base)
    if dotted_date:
        day, month, year = map(int, dotted_date.groups())
        try:
            return date(year, month, day)
        except ValueError:
            return None
    month_names = "|".join(_MONTHS.keys())
    match = re.search(rf"({month_names})[ _\-]*(\d{{4}})", base)
    if match:
        return date(int(match.group(2)), _MONTHS[match.group(1)], 1)
    match = re.search(r"(\d{4})[ _\-](\d{1,2})(?![0-9])", base)
    if match:
        month = int(match.group(2))
        if 1 <= month <= 12:
            return date(int(match.group(1)), month, 1)
    return None


def _to_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.now(timezone.utc).date()


def derive_snapshot_date(metadata, blob_name, last_modified=None) -> date:
    if metadata:
        reporting = (
            metadata.get("reporting_month")
            or metadata.get("snapshot_date")
            or ""
        ).strip()
        parsed = _parse_iso_month(reporting)
        if parsed:
            return parsed
    parsed_name = _parse_date_from_name(blob_name or "")
    if parsed_name:
        return parsed_name
    if last_modified:
        return _to_date(last_modified)
    return datetime.now(timezone.utc).date()


def parse_csv_rows(data: bytes) -> list[dict]:
    text = data.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames:
        seen: dict[str, int] = {}
        fieldnames = []
        for raw_header in reader.fieldnames:
            header = raw_header or ""
            count = seen.get(header, 0)
            seen[header] = count + 1
            fieldnames.append(header if count == 0 else f"{header}__{count + 1}")
        reader.fieldnames = fieldnames
    return [dict(row) for row in reader]


def parse_xlsx_rows(data: bytes) -> list[dict]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        worksheet = workbook.active
        iterator = worksheet.iter_rows(values_only=True)
        try:
            header = next(iterator)
        except StopIteration:
            return []
        headers = [
            (str(cell).strip() if cell is not None else "") for cell in header
        ]
        rows = []
        for raw in iterator:
            if raw is None or all(cell is None for cell in raw):
                continue
            record = {}
            for index, value in enumerate(raw):
                if index < len(headers):
                    record[headers[index]] = value
            rows.append(record)
        return rows
    finally:
        workbook.close()


def parse_inventory_rows(data: bytes, file_type: str) -> list[dict]:
    normalized = (file_type or "").strip().lower().lstrip(".")
    if normalized in ("xlsx", "xlsm"):
        return parse_xlsx_rows(data)
    return parse_csv_rows(data)


def _clean_str(value) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def extract_account_scope_key(value) -> Optional[str]:
    text = _clean_str(value)
    if not text:
        return None
    matches = re.findall(r"\bB\d{3,}\b", text, flags=re.IGNORECASE)
    if len(matches) != 1:
        return None
    return matches[0].casefold()


def _evidence_value(record: Any, *keys: str) -> Any:
    if isinstance(record, Mapping):
        for key in keys:
            for candidate in (key, key.upper(), key.lower()):
                value = record.get(candidate)
                if value is not None:
                    return value
        return None
    for key in keys:
        value = getattr(record, key, None)
        if value is not None:
            return value
    return None


def _normalized_evidence_identifier(value: Any) -> Optional[str]:
    text = _clean_str(value)
    return re.sub(r"\s+", "", text).casefold() if text else None


def _snapshot_date_key(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def inventory_snapshot_matches_invoice_lines(
    invoice_lines: Iterable[Any],
    inventory_rows: Iterable[Any],
) -> bool:
    rows = tuple(inventory_rows)
    snapshot_dates = {
        _snapshot_date_key(_evidence_value(row, "snapshot_date"))
        for row in rows
    }
    if len(snapshot_dates) != 1 or None in snapshot_dates:
        return False

    circuit_ids = {
        value
        for row in rows
        if (value := _normalized_evidence_identifier(_evidence_value(row, "circuit_id")))
    }
    service_numbers = {
        value
        for row in rows
        if (value := _normalized_evidence_identifier(_evidence_value(row, "service_number")))
    }

    lines = tuple(invoice_lines)
    if not lines:
        return False
    for line in lines:
        circuit_id = _normalized_evidence_identifier(_evidence_value(line, "circuit_id"))
        service_id = _normalized_evidence_identifier(_evidence_value(line, "service_id", "service_number"))
        if circuit_id in circuit_ids or service_id in service_numbers:
            continue
        return False
    return True


def reconcile_inventory_snapshot(
    invoice_lines: Iterable[Mapping[str, Any]],
    inventory_rows: Iterable[Mapping[str, Any]],
    *,
    currency: str = "USD",
) -> dict[str, Any]:
    lines = list(invoice_lines)
    eligible_lines = [line for line in lines if _is_active_invoice_line(line)]
    latest_rows = _deduplicate_inventory_rows(inventory_rows)
    active_rows = [
        row for row in latest_rows
        if str(_evidence_value(row, "status") or "").strip().casefold() == "active"
    ]

    inventory_by_key: dict[str, Mapping[str, Any]] = {}
    for row in active_rows:
        for key in _inventory_match_keys(row):
            inventory_by_key.setdefault(key, row)

    anomalies: list[dict[str, Any]] = []
    matched_inventory_ids: set[int] = set()
    for line in eligible_lines:
        row = _match_inventory_row(line, inventory_by_key)
        line_amount = _decimal_money(_evidence_value(line, "unit_cost", "amount"))
        if row is None:
            anomalies.append(_inventory_anomaly(
                "C2",
                "UNSUPPORTED_BILLED_SERVICE",
                "overcharge",
                line,
                None,
                line_amount,
                currency,
            ))
            continue
        matched_inventory_ids.add(id(row))
        inventory_mrc = _decimal_money(_evidence_value(row, "mrc", "MRC"))
        if line_amount is None or inventory_mrc is None:
            continue
        delta = line_amount - inventory_mrc
        tolerance = max(Decimal("1.00"), abs(inventory_mrc) * Decimal("0.01"))
        if abs(delta) > tolerance:
            anomalies.append(_inventory_anomaly(
                "C3",
                "RATE_MISMATCH",
                "overcharge" if delta > 0 else "undercharge",
                line,
                row,
                abs(delta),
                currency,
            ))

    for row in active_rows:
        if id(row) in matched_inventory_ids:
            continue
        if not _inventory_match_keys(row):
            continue
        anomalies.append(_inventory_anomaly(
            "C1",
            "ACTIVE_INVENTORY_NOT_BILLED",
            "undercharge",
            None,
            row,
            _decimal_money(_evidence_value(row, "mrc", "MRC")),
            currency,
        ))

    anomalies.sort(key=lambda item: (item["rule_id"], item.get("service_number") or "", item.get("circuit_id") or ""))
    invoice_total = sum(
        (_decimal_money(_evidence_value(line, "amount", "unit_cost")) or Decimal("0") for line in lines),
        Decimal("0"),
    )
    impact = sum(
        (
            Decimal(item["financial_impact"])
            for item in anomalies
            if item["direction"] == "overcharge"
        ),
        Decimal("0"),
    )
    underbilling = sum(
        (
            Decimal(item["financial_impact"])
            for item in anomalies
            if item["direction"] == "undercharge"
        ),
        Decimal("0"),
    )
    return {
        "schema_version": "sa.inventory_reconciliation.v1",
        "finance_summary": _inventory_finance_summary(
            currency,
            invoice_total,
            len(eligible_lines),
            len(anomalies),
            impact,
            underbilling,
        ),
        "anomalies": anomalies,
    }


def _line_match_keys(line: Mapping[str, Any]) -> tuple[str, ...]:
    keys = []
    for field_name in ("service_id", "service_number", "circuit_id"):
        value = _normalized_evidence_identifier(_evidence_value(line, field_name))
        if value:
            keys.append(f"{field_name}:{value}")
    return tuple(keys)


def _is_active_invoice_line(line: Mapping[str, Any]) -> bool:
    line_class = str(_evidence_value(line, "line_class") or "").strip().casefold()
    if line_class in {"adjustment", "credit", "reversal"}:
        return False
    charge_type = str(_evidence_value(line, "charge_type") or "").strip().casefold()
    if charge_type in _NON_MRC_CHARGE_TYPES:
        return False
    amount = _decimal_money(_evidence_value(line, "unit_cost", "amount"))
    return amount is None or amount > 0


def _inventory_match_keys(row: Mapping[str, Any]) -> tuple[str, ...]:
    keys = []
    service_number = _normalized_evidence_identifier(_evidence_value(row, "service_number", "SERVICE_NUMBER"))
    circuit_id = _normalized_evidence_identifier(_evidence_value(row, "circuit_id", "CIRCUIT_ID"))
    if service_number:
        keys.append(f"service_id:{service_number}")
        keys.append(f"service_number:{service_number}")
    if circuit_id:
        keys.append(f"circuit_id:{circuit_id}")
    return tuple(keys)


def _deduplicate_inventory_rows(
    rows: Iterable[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Keep the latest inventory exposure per service or circuit."""
    latest: dict[str, tuple[date | None, int, Mapping[str, Any]]] = {}
    for position, row in enumerate(rows):
        service_number = _normalized_evidence_identifier(
            _evidence_value(row, "service_number", "SERVICE_NUMBER")
        )
        circuit_id = _normalized_evidence_identifier(
            _evidence_value(row, "circuit_id", "CIRCUIT_ID")
        )
        if service_number:
            identity = f"service:{service_number}"
        elif circuit_id:
            identity = f"circuit:{circuit_id}"
        else:
            continue
        snapshot_date = _snapshot_date_key(_evidence_value(row, "snapshot_date", "SNAPSHOT_DATE"))
        previous = latest.get(identity)
        if previous is None:
            latest[identity] = (snapshot_date, position, row)
            continue
        previous_date, previous_position, _ = previous
        is_newer = (
            snapshot_date is not None and previous_date is None
        ) or (
            snapshot_date is not None
            and previous_date is not None
            and snapshot_date >= previous_date
        ) or (
            snapshot_date is None
            and previous_date is None
            and position >= previous_position
        )
        if is_newer:
            latest[identity] = (snapshot_date, position, row)
    return [item[2] for item in sorted(latest.values(), key=lambda item: item[1])]


def _match_inventory_row(
    line: Mapping[str, Any],
    inventory_by_key: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    for key in _line_match_keys(line):
        if key in inventory_by_key:
            return inventory_by_key[key]
    return None


def _decimal_money(value: Any) -> Decimal | None:
    if isinstance(value, Decimal):
        return value
    parsed = parse_currency_to_number(value)
    return parsed


def _money_string(value: Decimal | None) -> str:
    amount = value if value is not None else Decimal("0")
    return format(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _inventory_anomaly(
    rule_id: str,
    anomaly_type: str,
    direction: str,
    invoice_line: Mapping[str, Any] | None,
    inventory_row: Mapping[str, Any] | None,
    impact: Decimal | None,
    currency: str,
) -> dict[str, Any]:
    service_number = _evidence_value(invoice_line or {}, "service_id", "service_number")
    if service_number is None:
        service_number = _evidence_value(inventory_row or {}, "service_number", "SERVICE_NUMBER")
    circuit_id = _evidence_value(invoice_line or {}, "circuit_id")
    if circuit_id is None:
        circuit_id = _evidence_value(inventory_row or {}, "circuit_id", "CIRCUIT_ID")
    return {
        "rule_id": rule_id,
        "anomaly_type": anomaly_type,
        "requires_human_review": True,
        "status": "PENDING_HUMAN_REVIEW",
        "direction": direction,
        "currency": currency,
        "financial_impact": _money_string(impact),
        "line_ref": _evidence_value(invoice_line or {}, "line_ref"),
        "service_number": service_number,
        "circuit_id": circuit_id,
        "invoice_amount": _money_string(_decimal_money(_evidence_value(invoice_line or {}, "unit_cost", "amount"))),
        "inventory_mrc": _money_string(_decimal_money(_evidence_value(inventory_row or {}, "mrc", "MRC"))),
    }


def _inventory_finance_summary(
    currency: str,
    invoice_total: Decimal,
    line_count: int,
    anomaly_count: int,
    impact: Decimal,
    underbilling: Decimal = Decimal("0"),
) -> dict[str, Any]:
    reduction_count = max(line_count - anomaly_count, 0)
    reduction_percent = (
        (Decimal(reduction_count) * Decimal("100") / Decimal(line_count)).quantize(Decimal("0.01"))
        if line_count
        else Decimal("0.00")
    )
    charge_word = "charge" if line_count == 1 else "charges"
    exception_word = "exception" if anomaly_count == 1 else "exceptions"
    attention_verb = "requires" if anomaly_count == 1 else "require"
    return {
        "currency": currency,
        "invoice_total": _money_string(invoice_total),
        "line_items_analyzed": line_count,
        "anomalies_detected": anomaly_count,
        "potential_financial_impact": _money_string(impact),
        "potential_underbilling": _money_string(underbilling),
        "review_population_before": line_count,
        "review_population_after": anomaly_count,
        "review_population_reduction_count": reduction_count,
        "review_population_reduction_percent": format(reduction_percent, "f"),
        "review_population_reduction_statement": (
            f"Instead of asking Finance to review {line_count} {charge_word}, "
            f"we've reduced the review population to {anomaly_count} {exception_word} "
            f"that actually {attention_verb} attention."
        ),
    }


def normalize_record(raw_row: dict, snapshot_date, vendor) -> Optional[dict]:
    mapped: dict = {}
    for key, value in raw_row.items():
        canon = _HEADER_MAP.get((key or "").strip().lower())
        if canon:
            mapped[canon] = value

    circuit_id = _clean_str(mapped.get("circuit_id"))
    if not circuit_id:
        return None

    snapshot = (
        snapshot_date.isoformat()
        if hasattr(snapshot_date, "isoformat")
        else str(snapshot_date)
    )

    return {
        "circuit_id": circuit_id,
        "snapshot_date": snapshot,
        "service_number": _clean_str(mapped.get("service_number")),
        "status": _clean_str(mapped.get("status")),
        "service_summary": _clean_str(mapped.get("service_summary")),
        "service_type": _clean_str(mapped.get("service_type")),
        "service_category": _clean_str(mapped.get("service_category")),
        "service_speed": _clean_str(mapped.get("service_speed")),
        "service_speed_mbps": parse_speed_to_mbps(mapped.get("service_speed")),
        "mrc": parse_currency_to_number(mapped.get("mrc")),
        "account_scope_key": extract_account_scope_key(
            mapped.get("billing_reference") or mapped.get("ab_number")
        ),
        "a_location_address": _clean_str(mapped.get("a_location_address")),
        "z_location_address": _clean_str(mapped.get("z_location_address")),
        "handoff_a": _clean_str(mapped.get("handoff_a")),
        "handoff_z": _clean_str(mapped.get("handoff_z")),
        "ip_block": _clean_str(mapped.get("ip_block")),
        "ab_number": _clean_str(mapped.get("ab_number")),
        "msa_number": _clean_str(mapped.get("msa_number")),
        "contract": _clean_str(mapped.get("contract")),
        "order_number": _clean_str(mapped.get("order_number")),
        "install_date": None,
        "vendor": vendor,
    }


def normalize_rows(raw_rows, snapshot_date, vendor) -> list[dict]:
    records = []
    for raw in raw_rows:
        record = normalize_record(raw, snapshot_date, vendor)
        if record is not None:
            records.append(record)
    return records


def build_merge_statement() -> str:
    set_clause = ",\n        ".join(f"{col} = %s" for col in _MERGE_COLUMNS)
    insert_cols = ", ".join(
        ["circuit_id", "snapshot_date"] + _MERGE_COLUMNS + ["load_timestamp"]
    )
    insert_vals = ", ".join(
        ["%s"] * (2 + len(_MERGE_COLUMNS)) + ["CURRENT_TIMESTAMP()"]
    )
    return (
        f"MERGE INTO {_TARGET_TABLE} t\n"
        "USING (SELECT %s AS circuit_id, %s AS snapshot_date) s\n"
        "    ON t.circuit_id = s.circuit_id "
        "AND t.snapshot_date = s.snapshot_date\n"
        "WHEN MATCHED THEN UPDATE SET\n"
        f"        {set_clause},\n"
        "        load_timestamp = CURRENT_TIMESTAMP()\n"
        f"WHEN NOT MATCHED THEN INSERT ({insert_cols})\n"
        f"VALUES ({insert_vals})"
    )


def merge_params(record: dict, record_source: Optional[str] = None) -> tuple:
    values = [
        record.get("service_number"),
        record.get("status"),
        record.get("service_summary"),
        record.get("service_type"),
        record.get("service_category"),
        record.get("service_speed"),
        record.get("service_speed_mbps"),
        record.get("mrc"),
        record.get("account_scope_key"),
        record.get("a_location_address"),
        record.get("handoff_a"),
        record.get("handoff_z"),
        record.get("ip_block"),
        record.get("ab_number"),
        record.get("msa_number"),
        record.get("contract"),
        record.get("install_date"),
        record.get("vendor"),
        record_source,
    ]
    keys = [record.get("circuit_id"), record.get("snapshot_date")]
    return tuple(keys + values + keys + values)
