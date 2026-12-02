from unittest.mock import patch

import pytest


class FakeContainer:
    def __init__(self):
        self.upserted_document = None
        self.upsert_error = None
        self.read_error = None

    def upsert_item(self, document):
        if self.upsert_error:
            raise self.upsert_error
        self.upserted_document = document

    def read_item(self, item, partition_key):
        if self.read_error:
            raise self.read_error
        return {"id": item, "partition_key": partition_key}


class FakeDatabase:
    def __init__(self, container):
        self.container = container
        self.container_error = None

    def get_container_client(self, container_name):
        if self.container_error:
            raise self.container_error
        self.container_name = container_name
        return self.container


class FakeCosmosClientWithoutClose:
    def __init__(self, url, credential):
        self.url = url
        self.credential = credential
        self.container = FakeContainer()
        self.database = FakeDatabase(self.container)

    def get_database_client(self, database_name):
        self.database_name = database_name
        return self.database


class FakeCosmosClientWithClose(FakeCosmosClientWithoutClose):
    def __init__(self, url, credential):
        super().__init__(url, credential)
        self.close_called = False

    def close(self):
        self.close_called = True


class FakeCosmosClientWithNonCallableClose(FakeCosmosClientWithoutClose):
    def __init__(self, url, credential):
        super().__init__(url, credential)
        self.close = "not callable"


class FakeCosmosClientWithFailingClose(FakeCosmosClientWithoutClose):
    def close(self):
        raise RuntimeError("close failed")


def _set_cosmos_env(monkeypatch):
    monkeypatch.setenv("COSMOS_URL", "https://cosmos.example.com")
    monkeypatch.setenv("COSMOS_KEY", "cosmos-key")
    monkeypatch.setenv("COSMOS_DATABASE_NAME", "telecom_audit")


def test_upsert_cosmos_document_succeeds_when_client_has_no_close(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithoutClose("https://cosmos.example.com", "cosmos-key")
    document = {"id": "SVC-1007", "vendor_name": "Apex Fiber Networks LLC"}

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import upsert_cosmos_document

        upsert_cosmos_document("service-orders", document)

    assert client.container.upserted_document == document


def test_upsert_cosmos_document_closes_client_when_available(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithClose("https://cosmos.example.com", "cosmos-key")
    document = {"id": "SVC-1007", "vendor_name": "Apex Fiber Networks LLC"}

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import upsert_cosmos_document

        upsert_cosmos_document("service-orders", document)

    assert client.container.upserted_document == document
    assert client.close_called is True


def test_upsert_cosmos_document_succeeds_when_client_close_is_not_callable(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithNonCallableClose("https://cosmos.example.com", "cosmos-key")
    document = {"id": "SVC-1007", "vendor_name": "Apex Fiber Networks LLC"}

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import upsert_cosmos_document

        upsert_cosmos_document("service-orders", document)

    assert client.container.upserted_document == document


def test_upsert_cosmos_document_preserves_write_error_when_close_fails(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithFailingClose("https://cosmos.example.com", "cosmos-key")
    client.container.upsert_error = RuntimeError("write failed")

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import upsert_cosmos_document

        with pytest.raises(RuntimeError, match="write failed"):
            upsert_cosmos_document("service-orders", {"id": "SVC-1007"})


def test_upsert_cosmos_document_surfaces_close_error_after_success(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithFailingClose("https://cosmos.example.com", "cosmos-key")
    document = {"id": "SVC-1007", "vendor_name": "Apex Fiber Networks LLC"}

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import upsert_cosmos_document

        with pytest.raises(RuntimeError, match="close failed"):
            upsert_cosmos_document("service-orders", document)

    assert client.container.upserted_document == document


def test_upsert_cosmos_document_surfaces_close_error_after_success_inside_outer_except(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithFailingClose("https://cosmos.example.com", "cosmos-key")
    document = {"id": "SVC-1007", "vendor_name": "Apex Fiber Networks LLC"}

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import upsert_cosmos_document

        try:
            raise ValueError("unrelated outer error")
        except ValueError:
            with pytest.raises(RuntimeError, match="close failed"):
                upsert_cosmos_document("service-orders", document)

    assert client.container.upserted_document == document


def test_cosmos_container_read_succeeds_when_client_has_no_close(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithoutClose("https://cosmos.example.com", "cosmos-key")

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import cosmos_container

        with cosmos_container("service-orders") as container:
            item = container.read_item(item="SVC-1007", partition_key="Apex Fiber Networks LLC")

    assert item == {"id": "SVC-1007", "partition_key": "Apex Fiber Networks LLC"}


def test_cosmos_container_closes_client_when_available(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithClose("https://cosmos.example.com", "cosmos-key")

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import cosmos_container

        with cosmos_container("service-orders") as container:
            item = container.read_item(item="SVC-1007", partition_key="Apex Fiber Networks LLC")

    assert item == {"id": "SVC-1007", "partition_key": "Apex Fiber Networks LLC"}
    assert client.close_called is True


def test_cosmos_container_read_succeeds_when_client_close_is_not_callable(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithNonCallableClose("https://cosmos.example.com", "cosmos-key")

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import cosmos_container

        with cosmos_container("service-orders") as container:
            item = container.read_item(item="SVC-1007", partition_key="Apex Fiber Networks LLC")

    assert item == {"id": "SVC-1007", "partition_key": "Apex Fiber Networks LLC"}


def test_cosmos_container_preserves_read_error_when_close_fails(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithFailingClose("https://cosmos.example.com", "cosmos-key")
    client.container.read_error = RuntimeError("read failed")

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import cosmos_container

        with pytest.raises(RuntimeError, match="read failed"):
            with cosmos_container("service-orders") as container:
                container.read_item(item="SVC-1007", partition_key="Apex Fiber Networks LLC")


def test_cosmos_container_preserves_container_acquisition_error_when_close_fails(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithFailingClose("https://cosmos.example.com", "cosmos-key")
    client.database.container_error = RuntimeError("container acquisition failed")

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import cosmos_container

        with pytest.raises(RuntimeError, match="container acquisition failed"):
            with cosmos_container("service-orders"):
                pass


def test_cosmos_container_surfaces_close_error_after_success(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithFailingClose("https://cosmos.example.com", "cosmos-key")
    item = None

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import cosmos_container

        with pytest.raises(RuntimeError, match="close failed"):
            with cosmos_container("service-orders") as container:
                item = container.read_item(item="SVC-1007", partition_key="Apex Fiber Networks LLC")

    assert item == {"id": "SVC-1007", "partition_key": "Apex Fiber Networks LLC"}


def test_cosmos_container_surfaces_close_error_after_success_inside_outer_except(monkeypatch):
    _set_cosmos_env(monkeypatch)
    client = FakeCosmosClientWithFailingClose("https://cosmos.example.com", "cosmos-key")
    item = None

    with patch("azure.cosmos.CosmosClient", return_value=client):
        from src.shared import cosmos_container

        try:
            raise ValueError("unrelated outer error")
        except ValueError:
            with pytest.raises(RuntimeError, match="close failed"):
                with cosmos_container("service-orders") as container:
                    item = container.read_item(
                        item="SVC-1007",
                        partition_key="Apex Fiber Networks LLC",
                    )

    assert item == {"id": "SVC-1007", "partition_key": "Apex Fiber Networks LLC"}
