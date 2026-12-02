import json
import os

import snowflake.connector
from azure.eventhub import EventHubProducerClient
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient

from .telemetry import (  # noqa: F401
    configure,
    current_run_id,
    detach_trace_context,
    inject_trace_context,
    log_error,
    log_info,
    resume_trace_context,
    start_consumer_span,
    start_producer_span,
    tracer,
)


class ConfigError(Exception):
    pass


def require_env(name: str) -> str:
    value = (os.environ.get(name) or "").strip()
    if not value:
        raise ConfigError(f"Required environment variable '{name}' is not set")
    return value


def require_resolved_env(name: str) -> str:
    value = require_env(name)
    if value.casefold().startswith("@microsoft.keyvault("):
        raise ConfigError(f"Required environment variable '{name}' contains an unresolved Key Vault reference")
    return value


from .aad_auth import AadTokenValidationError, validate_aad_access_token  # noqa: E402,F401


def get_azure_credential() -> DefaultAzureCredential:
    client_id = os.environ.get("AZURE_CLIENT_ID")
    if client_id:
        return DefaultAzureCredential(managed_identity_client_id=client_id)
    return DefaultAzureCredential()


def _get_keyvault_secret(secret_name: str) -> str:
    from azure.keyvault.secrets import SecretClient

    kv_url = require_env("KEYVAULT_URL")
    client = SecretClient(vault_url=kv_url, credential=get_azure_credential())
    try:
        value = client.get_secret(secret_name).value
    finally:
        client.close()
    if not value:
        raise ConfigError(f"Key Vault secret '{secret_name}' is empty or disabled")
    return value


def _resolve_snowflake_user() -> str:
    direct = (os.environ.get("SNOWFLAKE_USER") or "").strip()
    if direct:
        return direct
    secret_name = (os.environ.get("SNOWFLAKE_USER_SECRET_NAME") or "").strip()
    if not secret_name:
        raise ConfigError("SNOWFLAKE_USER or SNOWFLAKE_USER_SECRET_NAME is required")
    return _get_keyvault_secret(secret_name)


def _normalize_pem(raw_key: str) -> str:
    import re

    raw_key = raw_key.strip()
    if "\\n" in raw_key:
        raw_key = raw_key.replace("\\n", "\n")

    if "\n" in raw_key:
        return raw_key

    match = re.match(
        r"(-----BEGIN [A-Z ]+-----)(.+?)(-----END [A-Z ]+-----)",
        raw_key,
    )
    if not match:
        return raw_key

    header, body, footer = match.group(1), match.group(2), match.group(3)
    body_clean = body.replace(" ", "")
    wrapped = "\n".join(body_clean[i:i + 64] for i in range(0, len(body_clean), 64))
    return f"{header}\n{wrapped}\n{footer}\n"


def _private_key_to_der(raw_key: str, passphrase: bytes | None) -> bytes:
    import base64
    import binascii

    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization

    raw_key = _normalize_pem(raw_key)

    if "BEGIN" in raw_key:
        try:
            key = serialization.load_pem_private_key(
                raw_key.encode("utf-8"), password=passphrase
            )
        except (ValueError, UnsupportedAlgorithm):
            if passphrase is None:
                key = serialization.load_pem_private_key(
                    raw_key.encode("utf-8"), password=b""
                )
            else:
                raise
    else:
        cleaned = raw_key.replace(" ", "").replace("\n", "").replace("\r", "")
        try:
            der_bytes = base64.b64decode(cleaned, validate=True)
        except binascii.Error as exc:
            raise ConfigError(f"Private key is not valid base64: {exc}") from exc
        try:
            key = serialization.load_der_private_key(der_bytes, password=passphrase)
        except (ValueError, UnsupportedAlgorithm):
            pem_wrapped = (
                "-----BEGIN PRIVATE KEY-----\n"
                + "\n".join(
                    cleaned[i:i + 64] for i in range(0, len(cleaned), 64)
                )
                + "\n-----END PRIVATE KEY-----\n"
            )
            try:
                key = serialization.load_pem_private_key(
                    pem_wrapped.encode("utf-8"), password=passphrase
                )
            except (ValueError, UnsupportedAlgorithm):
                pem_rsa = (
                    "-----BEGIN RSA PRIVATE KEY-----\n"
                    + "\n".join(
                        cleaned[i:i + 64] for i in range(0, len(cleaned), 64)
                    )
                    + "\n-----END RSA PRIVATE KEY-----\n"
                )
                key = serialization.load_pem_private_key(
                    pem_rsa.encode("utf-8"), password=passphrase
                )

    return key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _resolve_snowflake_private_key() -> bytes:
    raw = (os.environ.get("SNOWFLAKE_PRIVATE_KEY") or "").strip()
    if not raw:
        secret_name = (os.environ.get("SNOWFLAKE_PRIVATE_KEY_SECRET_NAME") or "").strip()
        if not secret_name:
            raise ConfigError("SNOWFLAKE_PRIVATE_KEY or SNOWFLAKE_PRIVATE_KEY_SECRET_NAME is required")
        raw = _get_keyvault_secret(secret_name)
    passphrase_raw = (os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE") or "").strip()
    passphrase = passphrase_raw.encode("utf-8") if passphrase_raw else None
    return _private_key_to_der(raw, passphrase)


def get_snowflake_connection(
    *,
    session_parameters: dict[str, int | str] | None = None,
) -> snowflake.connector.SnowflakeConnection:
    account = require_env("SNOWFLAKE_ACCOUNT")
    database = require_env("SNOWFLAKE_DATABASE")
    schema = require_env("SNOWFLAKE_SCHEMA")
    warehouse = require_env("SNOWFLAKE_WAREHOUSE")
    role = require_env("SNOWFLAKE_ROLE")
    host = require_env("SNOWFLAKE_HOST")

    connect_kwargs = {
        "account": account,
        "user": _resolve_snowflake_user(),
        "private_key": _resolve_snowflake_private_key(),
        "database": database,
        "schema": schema,
        "warehouse": warehouse,
        "role": role,
        "host": host,
    }
    if session_parameters:
        connect_kwargs["session_parameters"] = session_parameters

    return snowflake.connector.connect(**connect_kwargs)


def get_blob_service_client(account_name: str) -> BlobServiceClient:
    credential = get_azure_credential()
    account_url = f"https://{account_name}.blob.core.windows.net"
    return BlobServiceClient(account_url=account_url, credential=credential)


def get_event_hub_producer(connection_str: str, eventhub_name: str) -> EventHubProducerClient:
    return EventHubProducerClient.from_connection_string(
        connection_str, eventhub_name=eventhub_name
    )


def send_event_with_tags(connection_str: str, eventhub_name: str, payload: dict) -> None:
    from azure.eventhub import EventData

    inject_trace_context(payload)
    producer = get_event_hub_producer(connection_str, eventhub_name)
    try:
        batch = producer.create_batch()
        batch.add(EventData(json.dumps(payload)))
        producer.send_batch(batch)
    finally:
        producer.close()


def download_blob_bytes(blob_url: str) -> bytes:
    from urllib.parse import unquote, urlparse

    parsed = urlparse(blob_url)
    account_url = f"{parsed.scheme}://{parsed.netloc}"
    path_parts = parsed.path.lstrip("/").split("/", 1)
    if len(path_parts) < 2:
        raise ValueError(f"Cannot parse container/blob from URL: {blob_url.split('?')[0]}")

    container_name = path_parts[0]
    blob_name = unquote(path_parts[1])

    credential = get_azure_credential()
    blob_service = BlobServiceClient(account_url=account_url, credential=credential)
    blob_client = blob_service.get_container_client(container_name).get_blob_client(blob_name)
    return blob_client.download_blob().readall()


def send_to_dlq(
    original_payload,
    source_pipeline: str,
    original_hub: str,
    failure_reason: str,
    sequence_number,
) -> None:
    conn_str = os.environ.get("SA_DLQ_EH_SEND_CONNECTION", "").strip()
    hub_name = os.environ.get("SA_DLQ_EH_NAME", "").strip()
    if not conn_str or not hub_name:
        log_error(
            "dlq_not_configured",
            source_pipeline=source_pipeline,
            failure_reason=failure_reason,
        )
        return
    envelope = {
        "tags": ["sa_dlq"],
        "source_pipeline": source_pipeline,
        "original_hub": original_hub,
        "failure_reason": failure_reason,
        "sequence_number": sequence_number,
        "original_payload": original_payload,
    }
    try:
        send_event_with_tags(conn_str, hub_name, envelope)
    except Exception as exc:
        log_error(
            "dlq_send_failed",
            event="dlq_send_failed",
            source_pipeline=source_pipeline,
            original_hub=original_hub,
            failure_reason=failure_reason,
            sequence_number=sequence_number,
            dlq_hub=hub_name,
            exc=exc,
        )
        return
    log_info(
        "dlq_event_sent",
        event="dlq_event_sent",
        source_pipeline=source_pipeline,
        original_hub=original_hub,
        failure_reason=failure_reason,
        sequence_number=sequence_number,
        dlq_hub=hub_name,
    )


def move_blob(blob_url: str, dest_path: str) -> None:
    from urllib.parse import unquote, urlparse

    parsed = urlparse(blob_url)
    account_url = f"{parsed.scheme}://{parsed.netloc}"
    path_parts = parsed.path.lstrip("/").split("/", 1)
    if len(path_parts) < 2:
        raise ValueError(f"Cannot parse container/blob from URL: {blob_url.split('?')[0]}")

    container_name = path_parts[0]
    source_blob_name = unquote(path_parts[1])

    if source_blob_name == dest_path:
        return  # Already in the right place

    credential = get_azure_credential()
    blob_service = BlobServiceClient(account_url=account_url, credential=credential)
    container_client = blob_service.get_container_client(container_name)

    source_client = container_client.get_blob_client(source_blob_name)
    dest_client = container_client.get_blob_client(dest_path)

    # Authenticated download + upload (server-side copy from a private
    # container would require a SAS and is asynchronous). Only delete the
    # source after the upload has completed successfully.
    data = source_client.download_blob().readall()
    dest_client.upload_blob(data, overwrite=True)
    source_client.delete_blob()


def upsert_cosmos_document(container_name: str, document: dict) -> None:
    from azure.cosmos import CosmosClient

    cosmos_url = require_env("COSMOS_URL")
    cosmos_key = require_env("COSMOS_KEY")
    database_name = require_env("COSMOS_DATABASE_NAME")

    client = CosmosClient(cosmos_url, credential=cosmos_key)
    operation_failed = False
    try:
        container = (
            client.get_database_client(database_name)
            .get_container_client(container_name)
        )
        container.upsert_item(document)
    except Exception:
        operation_failed = True
        raise
    finally:
        _close_cosmos_client(client, suppress_exceptions=operation_failed)


def cosmos_container(container_name: str):
    from contextlib import contextmanager
    from azure.cosmos import CosmosClient

    @contextmanager
    def _ctx():
        cosmos_url = require_env("COSMOS_URL")
        cosmos_key = require_env("COSMOS_KEY")
        database_name = require_env("COSMOS_DATABASE_NAME")
        client = CosmosClient(cosmos_url, credential=cosmos_key)
        operation_failed = False
        try:
            yield (
                client.get_database_client(database_name)
                .get_container_client(container_name)
            )
        except Exception:
            operation_failed = True
            raise
        finally:
            _close_cosmos_client(client, suppress_exceptions=operation_failed)

    return _ctx()


def _close_cosmos_client(client, suppress_exceptions: bool = False) -> None:
    close = getattr(client, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:
        if suppress_exceptions:
            return
        raise
