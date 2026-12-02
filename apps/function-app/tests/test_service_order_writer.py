from unittest.mock import MagicMock

import pytest

from src.shared.service_order_writer import write_service_order, _upsert_location


VALID_PAYLOAD = {
    "so_id": "SO-001",
    "provider": "Test Provider",
    "customer": "Test Customer",
    "ethernet_mrc": 100,
    "internet_mrc": 50,
    "total_mrc": 150,
    "ethernet_nrc": 0,
    "internet_nrc": 0,
    "total_nrc": 0,
    "services": [
        {
            "service_family": "Ethernet",
            "product_type": "EPL",
            "bandwidth_mbps": 1000,
            "mrc": 100,
            "nrc": 0,
            "location_a": {"raw_address": "123 Main St, Portland, OR 97201"},
            "location_z": {"raw_address": "456 Oak Ave, Seattle, WA 98101"},
        }
    ],
}


def _cursor_with_location():
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    return cursor


def test_write_service_order_returns_services_created():
    cursor = _cursor_with_location()
    result = write_service_order(cursor, VALID_PAYLOAD)
    assert result == 1


def test_write_service_order_raises_on_missing_so_id():
    cursor = MagicMock()
    with pytest.raises(ValueError, match="missing so_id"):
        write_service_order(cursor, {"provider": "x", "customer": "y"})


def test_write_service_order_raises_on_missing_provider():
    cursor = MagicMock()
    with pytest.raises(ValueError, match="provider"):
        write_service_order(cursor, {"so_id": "1", "customer": "y"})


def test_write_service_order_raises_on_missing_customer():
    cursor = MagicMock()
    with pytest.raises(ValueError, match="customer"):
        write_service_order(cursor, {"so_id": "1", "provider": "x"})


def test_write_service_order_tolerates_null_numerics():
    cursor = _cursor_with_location()
    payload = {**VALID_PAYLOAD, "ethernet_mrc": None, "ethernet_nrc": None}
    payload["total_mrc"] = 50
    result = write_service_order(cursor, payload)
    assert result == 1


def test_write_service_order_uses_insert_select_for_services():
    cursor = _cursor_with_location()
    write_service_order(cursor, VALID_PAYLOAD)
    service_insert = next(
        c for c in cursor.execute.call_args_list
        if "INSERT INTO SA_ORDER_SERVICE" in str(c)
    )
    sql = service_insert.args[0]
    assert "SELECT" in sql
    assert "VALUES" not in sql
    assert "PARSE_JSON" in sql


def test_write_service_order_empty_services_returns_zero():
    cursor = MagicMock()
    payload = {**VALID_PAYLOAD, "services": []}
    result = write_service_order(cursor, payload)
    assert result == 0


def test_write_service_order_null_services_returns_zero():
    cursor = MagicMock()
    payload = {**VALID_PAYLOAD, "services": None}
    result = write_service_order(cursor, payload)
    assert result == 0


def test_write_service_order_non_list_services_raises():
    cursor = MagicMock()
    payload = {**VALID_PAYLOAD, "services": {"mrc": 100}}
    with pytest.raises(ValueError, match="services must be a list"):
        write_service_order(cursor, payload)


def test_write_service_order_all_zero_no_services_marks_validation_false():
    cursor = MagicMock()
    payload = {
        **VALID_PAYLOAD,
        "ethernet_mrc": 0, "internet_mrc": 0, "total_mrc": 0,
        "ethernet_nrc": 0, "internet_nrc": 0, "total_nrc": 0,
        "services": [],
    }
    write_service_order(cursor, payload)
    merge_call = next(
        c for c in cursor.execute.call_args_list
        if "MERGE INTO SA_SERVICE_ORDER" in str(c)
    )
    params = merge_call.args[1]
    validation_idx = 17
    assert params[validation_idx] is False


def test_write_service_order_all_zero_with_services_marks_validation_true():
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    payload = {
        **VALID_PAYLOAD,
        "ethernet_mrc": 0, "internet_mrc": 0, "total_mrc": 0,
        "ethernet_nrc": 0, "internet_nrc": 0, "total_nrc": 0,
        "services": [
            {"mrc": 0, "nrc": 0, "location_a": {"raw_address": "123 Main"}},
        ],
    }
    write_service_order(cursor, payload)
    merge_call = next(
        c for c in cursor.execute.call_args_list
        if "MERGE INTO SA_SERVICE_ORDER" in str(c)
    )
    params = merge_call.args[1]
    validation_idx = 17
    assert params[validation_idx] is True


def test_write_service_order_zero_totals_nonzero_services_marks_validation_false():
    cursor = MagicMock()
    cursor.fetchone.return_value = ("loc-id-1",)
    payload = {
        **VALID_PAYLOAD,
        "ethernet_mrc": 0, "internet_mrc": 0, "total_mrc": 0,
        "ethernet_nrc": 0, "internet_nrc": 0, "total_nrc": 0,
        "services": [
            {"mrc": 500, "nrc": 0, "location_a": {"raw_address": "123 Main"}},
        ],
    }
    write_service_order(cursor, payload)
    merge_call = next(
        c for c in cursor.execute.call_args_list
        if "MERGE INTO SA_SERVICE_ORDER" in str(c)
    )
    params = merge_call.args[1]
    validation_idx = 17
    assert params[validation_idx] is False


def test_write_service_order_skips_service_without_location_a():
    cursor = MagicMock()
    cursor.fetchone.return_value = None
    payload = {
        **VALID_PAYLOAD,
        "services": [{"service_family": "Internet", "mrc": 50}],
    }
    result = write_service_order(cursor, payload)
    assert result == 0


def test_write_service_order_confidence_scores_absent_uses_empty_json():
    cursor = _cursor_with_location()
    payload = {**VALID_PAYLOAD}
    payload["services"][0].pop("confidence_scores", None)
    write_service_order(cursor, payload)
    service_insert = next(
        c for c in cursor.execute.call_args_list
        if "INSERT INTO SA_ORDER_SERVICE" in str(c)
    )
    params = service_insert.args[1]
    assert "{}" in params
    assert "null" not in params


def test_upsert_location_returns_none_for_empty():
    cursor = MagicMock()
    assert _upsert_location(cursor, None) is None
    assert _upsert_location(cursor, {}) is None
    assert _upsert_location(cursor, {"raw_address": ""}) is None


def test_upsert_location_returns_id():
    cursor = MagicMock()
    cursor.fetchone.return_value = ("existing-id",)
    result = _upsert_location(cursor, {"raw_address": "123 Main St"})
    assert result == "existing-id"
