"""Cosmos DB client helper for the env-reset tooling (db-side).

Auth resolution is layered and defaults to the most secure option:

1. ``COSMOS_CONNECTION_STRING`` - full account connection string (key auth)
2. ``COSMOS_ACCOUNT_KEY`` - primary/secondary key paired with the endpoint
3. ``DefaultAzureCredential`` - AAD data-plane RBAC (the default)

Key-based options only work when the account still permits local auth
(``disableLocalAuth=false``); otherwise Cosmos rejects them and AAD RBAC is the
only path. Secrets are read from the environment at runtime and never persisted.

The selection logic is a pure function so it can be unit tested without the
Azure SDK; the client construction is kept thin and exercised live.
"""

import os
from dataclasses import dataclass

DEFAULT_ENDPOINT_TEMPLATE = "https://{account}.documents.azure.com:443/"

MODE_CONNECTION_STRING = "connection_string"
MODE_ACCOUNT_KEY = "account_key"
MODE_AAD = "aad"

ENV_VAR_SUFFIXES = {"dev": "", "stage": "_STAGE"}


def env_var_suffix(env: str) -> str:
    return ENV_VAR_SUFFIXES.get((env or "").strip().casefold(), "")


@dataclass(frozen=True)
class CosmosAuth:
    mode: str
    endpoint: str
    connection_string: str | None = None
    account_key: str | None = None


def resolve_endpoint(environ, *, account: str, env: str = "dev") -> str:
    suffix = env_var_suffix(env)
    override = (environ.get(f"COSMOS_ENDPOINT{suffix}") or "").strip()
    if override:
        return override
    return DEFAULT_ENDPOINT_TEMPLATE.format(account=account)


def resolve_cosmos_auth(environ, *, account: str, env: str = "dev") -> CosmosAuth:
    suffix = env_var_suffix(env)
    endpoint = resolve_endpoint(environ, account=account, env=env)

    connection_string = (
        environ.get(f"COSMOS_CONNECTION_STRING{suffix}") or ""
    ).strip()
    if connection_string:
        return CosmosAuth(
            mode=MODE_CONNECTION_STRING,
            endpoint=endpoint,
            connection_string=connection_string,
        )

    account_key = (environ.get(f"COSMOS_ACCOUNT_KEY{suffix}") or "").strip()
    if account_key:
        return CosmosAuth(
            mode=MODE_ACCOUNT_KEY,
            endpoint=endpoint,
            account_key=account_key,
        )

    return CosmosAuth(mode=MODE_AAD, endpoint=endpoint)


def _build_client(auth: CosmosAuth):
    from azure.cosmos import CosmosClient

    if auth.mode == MODE_CONNECTION_STRING:
        return CosmosClient.from_connection_string(auth.connection_string)
    if auth.mode == MODE_ACCOUNT_KEY:
        return CosmosClient(auth.endpoint, credential=auth.account_key)

    from azure.identity import DefaultAzureCredential

    return CosmosClient(auth.endpoint, credential=DefaultAzureCredential())


def get_database_client(account: str, database: str, *, env: str = "dev"):
    auth = resolve_cosmos_auth(os.environ, account=account, env=env)
    client = _build_client(auth)
    return client.get_database_client(database)
