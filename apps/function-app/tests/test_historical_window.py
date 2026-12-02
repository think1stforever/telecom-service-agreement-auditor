from datetime import date

from src.functions import historical_line_items


def _period(year: int, month: int) -> dict:
    return {
        "period_start": date(year, month, 1),
        "period_end": date(year, month, 28),
        "lines": [],
    }


def test_build_trailing_window_pairs_selects_eleven_consecutive_comparisons():
    periods = [_period(2025, month) for month in range(1, 13)]
    inventory_months = [date(2025, month, 1) for month in range(2, 13)]

    pairs = historical_line_items.build_trailing_window_pairs(
        periods,
        inventory_months,
        anchor_month=date(2025, 12, 1),
    )

    assert len(pairs) == 11
    assert [pair.state for pair in pairs] == ["READY"] * 11
    assert [pair.prior_month for pair in pairs] == [date(2025, month, 1) for month in range(1, 12)]
    assert [pair.current_month for pair in pairs] == [date(2025, month, 1) for month in range(2, 13)]


def test_build_trailing_window_pairs_marks_only_missing_inventory_month_data_pending():
    periods = [_period(2025, month) for month in range(1, 13)]
    inventory_months = [
        date(2025, month, 1)
        for month in range(2, 13)
        if month != 7
    ]

    pairs = historical_line_items.build_trailing_window_pairs(
        periods,
        inventory_months,
        anchor_month=date(2025, 12, 1),
    )

    states_by_current_month = {pair.current_month: pair.state for pair in pairs}

    assert states_by_current_month[date(2025, 7, 1)] == "DATA_PENDING"
    assert all(
        state == "READY"
        for month, state in states_by_current_month.items()
        if month != date(2025, 7, 1)
    )


def test_build_trailing_window_pairs_rejects_an_ambiguous_inventory_snapshot():
    periods = [_period(2025, month) for month in range(1, 13)]
    inventory_months = [
        {"snapshot_date": date(2025, month, 1), "valid": month != 7}
        for month in range(2, 13)
    ]

    pairs = historical_line_items.build_trailing_window_pairs(
        periods,
        inventory_months,
        anchor_month=date(2025, 12, 1),
    )

    states_by_current_month = {pair.current_month: pair.state for pair in pairs}

    assert states_by_current_month[date(2025, 7, 1)] == "DATA_PENDING"


def test_build_trailing_window_pairs_never_compares_across_a_missing_invoice_month():
    periods = [_period(2025, month) for month in range(1, 13) if month != 7]
    inventory_months = [date(2025, month, 1) for month in range(2, 13)]

    pairs = historical_line_items.build_trailing_window_pairs(
        periods,
        inventory_months,
        anchor_month=date(2025, 12, 1),
    )

    states_by_current_month = {pair.current_month: pair.state for pair in pairs}

    assert states_by_current_month[date(2025, 7, 1)] == "INSUFFICIENT_HISTORY"
    assert states_by_current_month[date(2025, 8, 1)] == "INSUFFICIENT_HISTORY"
    assert all(
        state == "READY"
        for month, state in states_by_current_month.items()
        if month not in {date(2025, 7, 1), date(2025, 8, 1)}
    )


def test_build_trailing_window_pairs_marks_duplicate_inventory_evidence_data_pending():
    periods = [_period(2025, month) for month in range(1, 13)]
    inventory_months = [date(2025, month, 1) for month in range(2, 13)]
    inventory_months.append(date(2025, 7, 1))

    pairs = historical_line_items.build_trailing_window_pairs(
        periods,
        inventory_months,
        anchor_month=date(2025, 12, 1),
    )

    states_by_current_month = {pair.current_month: pair.state for pair in pairs}

    assert states_by_current_month[date(2025, 7, 1)] == "DATA_PENDING"
    assert all(
        state == "READY"
        for month, state in states_by_current_month.items()
        if month != date(2025, 7, 1)
    )


def test_build_trailing_window_pairs_is_independent_of_source_order():
    periods = [_period(2025, month) for month in range(1, 13)]
    inventory_months = [date(2025, month, 1) for month in range(2, 13)]

    expected = historical_line_items.build_trailing_window_pairs(
        periods,
        inventory_months,
        anchor_month=date(2025, 12, 1),
    )
    actual = historical_line_items.build_trailing_window_pairs(
        list(reversed(periods)),
        list(reversed(inventory_months)),
        anchor_month=date(2025, 12, 1),
    )

    assert actual == expected
