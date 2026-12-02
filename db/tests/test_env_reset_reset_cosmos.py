import pytest

from admin.env_reset import reset_cosmos


class FakeContainer:
    def __init__(self, pk_path, docs):
        self._pk_paths = [pk_path] if isinstance(pk_path, str) else list(pk_path)
        self._docs = list(docs)
        self.deleted = []

    def read(self):
        return {"partitionKey": {"paths": list(self._pk_paths)}}

    def query_items(self, query, enable_cross_partition_query=True):
        return list(self._docs)

    def delete_item(self, item, partition_key):
        self.deleted.append((item, partition_key))


def test_select_containers_filters_to_requested():
    selected = reset_cosmos.select_containers_to_reset(
        ["invoices", "inventory", "vendors"],
        requested=["invoices", "inventory"],
        protected=frozenset(),
    )
    assert selected == ["inventory", "invoices"]


def test_select_containers_rejects_protected_request():
    with pytest.raises(reset_cosmos.GuardrailError):
        reset_cosmos.select_containers_to_reset(
            ["invoices", "change_records"],
            requested=["change_records"],
            protected=frozenset({"change_records"}),
        )


def test_select_containers_rejects_unknown_request():
    with pytest.raises(reset_cosmos.GuardrailError):
        reset_cosmos.select_containers_to_reset(
            ["invoices"],
            requested=["does_not_exist"],
            protected=frozenset(),
        )


def test_select_containers_ignores_protected_not_requested():
    selected = reset_cosmos.select_containers_to_reset(
        ["invoices", "change_records"],
        requested=["invoices"],
        protected=frozenset({"change_records"}),
    )
    assert "change_records" not in selected
    assert selected == ["invoices"]


def test_extract_partition_key_value_simple_path():
    value = reset_cosmos.extract_partition_key_value(
        {"vendor_name": "apex-fiber"}, "/vendor_name"
    )
    assert value == "apex-fiber"


def test_extract_partition_key_value_nested_path():
    value = reset_cosmos.extract_partition_key_value(
        {"meta": {"tenant": "abc"}}, "/meta/tenant"
    )
    assert value == "abc"


def test_extract_partition_key_value_missing_returns_none():
    value = reset_cosmos.extract_partition_key_value({}, "/vendor_name")
    assert value is None


def test_plan_deletions_pairs_id_and_partition_value():
    docs = [
        {"id": "1", "vendor_name": "a"},
        {"id": "2", "vendor_name": "b"},
    ]
    plan = reset_cosmos.plan_deletions(docs, "/vendor_name")
    assert plan == [("1", "a"), ("2", "b")]


def test_execute_container_reset_dry_run_deletes_nothing():
    container = FakeContainer("/vendor_name", [{"id": "1", "vendor_name": "a"}])
    result = reset_cosmos.execute_container_reset(
        container, "invoices", dry_run=True
    )
    assert container.deleted == []
    assert result.planned_count == 1
    assert result.deleted_count == 0


def test_execute_container_reset_deletes_each_document():
    docs = [
        {"id": "1", "vendor_name": "a"},
        {"id": "2", "vendor_name": "b"},
    ]
    container = FakeContainer("/vendor_name", docs)
    result = reset_cosmos.execute_container_reset(
        container, "invoices", dry_run=False
    )
    assert container.deleted == [("1", "a"), ("2", "b")]
    assert result.deleted_count == 2


def test_build_partition_key_hierarchical_returns_list():
    document = {"id": "1", "vendor_name": "a", "period": "2026-01"}
    pk = reset_cosmos.build_partition_key(document, ["/vendor_name", "/period"])
    assert pk == ["a", "2026-01"]


def test_build_partition_key_single_path_returns_scalar():
    document = {"id": "1", "vendor_name": "a"}
    pk = reset_cosmos.build_partition_key(document, ["/vendor_name"])
    assert pk == "a"


def test_execute_container_reset_hierarchical_partition_key():
    docs = [{"id": "1", "vendor_name": "a", "period": "2026-01"}]
    container = FakeContainer(["/vendor_name", "/period"], docs)
    result = reset_cosmos.execute_container_reset(
        container, "invoices", dry_run=False
    )
    assert container.deleted == [("1", ["a", "2026-01"])]
    assert result.deleted_count == 1


class RaisingContainer(FakeContainer):
    def __init__(self, pk_path, docs, fail_ids):
        super().__init__(pk_path, docs)
        self._fail_ids = set(fail_ids)

    def delete_item(self, item, partition_key):
        if item in self._fail_ids:
            raise RuntimeError(f"delete failed for {item}")
        super().delete_item(item, partition_key)


def test_execute_container_reset_continues_after_failure():
    docs = [
        {"id": "1", "vendor_name": "a"},
        {"id": "2", "vendor_name": "b"},
        {"id": "3", "vendor_name": "c"},
    ]
    container = RaisingContainer("/vendor_name", docs, fail_ids={"2"})
    result = reset_cosmos.execute_container_reset(
        container, "invoices", dry_run=False
    )
    assert container.deleted == [("1", "a"), ("3", "c")]
    assert result.deleted_count == 2
    assert len(result.failures) == 1
    failed_id, failed_error = result.failures[0]
    assert failed_id == "2"
    assert "delete failed" in failed_error


def test_execute_container_reset_reports_progress():
    docs = [{"id": "1", "vendor_name": "a"}]
    container = FakeContainer("/vendor_name", docs)
    events = []
    reset_cosmos.execute_container_reset(
        container,
        "invoices",
        dry_run=False,
        progress=lambda status, index, total, name, item_id, exc: events.append(
            (status, index, total, name, item_id)
        ),
    )
    assert events == [("ok", 1, 1, "invoices", "1")]


class ScalarRejectingContainer(FakeContainer):
    def delete_item(self, item, partition_key):
        if not isinstance(partition_key, list):
            raise RuntimeError(
                "The partition key supplied in x-ms-partitionkey header has "
                "fewer components than defined in the collection."
            )
        super().delete_item(item, partition_key)


def test_execute_container_reset_falls_back_to_list_partition_key():
    docs = [{"id": "1", "vendor_name": "a"}]
    container = ScalarRejectingContainer("/vendor_name", docs)
    result = reset_cosmos.execute_container_reset(
        container, "service-orders", dry_run=False
    )
    assert container.deleted == [("1", ["a"])]
    assert result.deleted_count == 1
    assert result.failures == []
