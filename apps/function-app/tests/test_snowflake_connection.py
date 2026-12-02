import os
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from src import shared


def _make_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem.decode("utf-8")


def test_private_key_to_der_from_pem():
    der = shared._private_key_to_der(_make_pem(), None)
    assert isinstance(der, bytes)


def test_private_key_to_der_handles_escaped_newlines():
    pem_escaped = _make_pem().replace("\n", "\\n")
    der = shared._private_key_to_der(pem_escaped, None)
    assert isinstance(der, bytes)


def test_private_key_to_der_handles_raw_base64_body():
    pem = _make_pem()
    lines = pem.strip().splitlines()
    body = "".join(lines[1:-1])
    der = shared._private_key_to_der(body, None)
    assert isinstance(der, bytes)


def test_private_key_to_der_handles_base64_with_spaces():
    pem = _make_pem()
    lines = pem.strip().splitlines()
    body_with_spaces = " ".join(lines[1:-1])
    der = shared._private_key_to_der(body_with_spaces, None)
    assert isinstance(der, bytes)
    assert len(der) > 0


def test_private_key_to_der_handles_single_line_pem():
    pem = _make_pem()
    single_line = pem.replace("\n", "")
    der = shared._private_key_to_der(single_line, None)
    assert isinstance(der, bytes)
    assert len(der) > 0


@patch("snowflake.connector.connect")
def test_get_snowflake_connection_uses_keypair(mock_connect):
    env = {
        "SNOWFLAKE_USER": "svc_user",
        "SNOWFLAKE_PRIVATE_KEY": _make_pem(),
        "SNOWFLAKE_ACCOUNT": "example_account",
        "SNOWFLAKE_DATABASE": "DB",
        "SNOWFLAKE_SCHEMA": "SCH",
        "SNOWFLAKE_WAREHOUSE": "WH",
        "SNOWFLAKE_ROLE": "ROLE",
        "SNOWFLAKE_HOST": "example_account.west-us-2.azure.snowflakecomputing.com",
    }
    with patch.dict(os.environ, env, clear=False):
        shared.get_snowflake_connection()

    kwargs = mock_connect.call_args.kwargs
    assert kwargs["user"] == "svc_user"
    assert isinstance(kwargs["private_key"], bytes)
    assert kwargs["account"] == "example_account"
    assert kwargs["host"] == "example_account.west-us-2.azure.snowflakecomputing.com"
    assert "authenticator" not in kwargs
    assert "token" not in kwargs
    assert "session_parameters" not in kwargs


@patch("snowflake.connector.connect")
def test_get_snowflake_connection_passes_optional_session_parameters(mock_connect):
    env = {
        "SNOWFLAKE_USER": "svc_user",
        "SNOWFLAKE_PRIVATE_KEY": _make_pem(),
        "SNOWFLAKE_ACCOUNT": "example_account",
        "SNOWFLAKE_DATABASE": "DB",
        "SNOWFLAKE_SCHEMA": "SCH",
        "SNOWFLAKE_WAREHOUSE": "WH",
        "SNOWFLAKE_ROLE": "ROLE",
        "SNOWFLAKE_HOST": "example_account.west-us-2.azure.snowflakecomputing.com",
    }
    with patch.dict(os.environ, env, clear=False):
        shared.get_snowflake_connection(
            session_parameters={"STATEMENT_TIMEOUT_IN_SECONDS": 120}
        )

    assert mock_connect.call_args.kwargs["session_parameters"] == {
        "STATEMENT_TIMEOUT_IN_SECONDS": 120
    }


@patch("snowflake.connector.connect")
def test_get_snowflake_connection_requires_host(mock_connect):
    env = {
        "SNOWFLAKE_USER": "svc_user",
        "SNOWFLAKE_PRIVATE_KEY": _make_pem(),
        "SNOWFLAKE_ACCOUNT": "example_account",
        "SNOWFLAKE_DATABASE": "DB",
        "SNOWFLAKE_SCHEMA": "SCH",
        "SNOWFLAKE_WAREHOUSE": "WH",
        "SNOWFLAKE_ROLE": "ROLE",
        "SNOWFLAKE_HOST": "",
    }
    with patch.dict(os.environ, env, clear=False):
        with pytest.raises(shared.ConfigError, match="SNOWFLAKE_HOST"):
            shared.get_snowflake_connection()


def test_resolve_user_requires_config():
    env = {"SNOWFLAKE_USER": "", "SNOWFLAKE_USER_SECRET_NAME": ""}
    with patch.dict(os.environ, env, clear=False):
        try:
            shared._resolve_snowflake_user()
            assert False, "expected ConfigError"
        except shared.ConfigError:
            pass


@patch.dict(os.environ, {"KEYVAULT_URL": "https://kv.vault.azure.net/"})
@patch("src.shared.get_azure_credential")
def test_get_keyvault_secret_returns_value_and_closes(mock_cred):
    mock_secret = MagicMock()
    mock_secret.value = "the-secret-value"

    from azure.keyvault.secrets import SecretClient
    with patch.object(SecretClient, "__init__", return_value=None), \
         patch.object(SecretClient, "get_secret", return_value=mock_secret), \
         patch.object(SecretClient, "close") as mock_close:
        result = shared._get_keyvault_secret("my-secret")

    assert result == "the-secret-value"
    mock_close.assert_called_once()


@patch.dict(os.environ, {"KEYVAULT_URL": "https://kv.vault.azure.net/"})
def test_get_keyvault_secret_raises_on_empty_value():
    from azure.keyvault.secrets import SecretClient

    mock_secret = MagicMock()
    mock_secret.value = None

    with patch.object(SecretClient, "__init__", return_value=None), \
         patch.object(SecretClient, "get_secret", return_value=mock_secret), \
         patch.object(SecretClient, "close"):
        with pytest.raises(shared.ConfigError, match="empty or disabled"):
            shared._get_keyvault_secret("disabled-secret")
