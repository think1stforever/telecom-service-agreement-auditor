"""Snowflake connection helper for the env-reset tooling (db-side).

Auth resolution is layered:

1. ``SNOWFLAKE_PAT`` - programmatic access token (authenticator token flow)
2. key-pair - PEM referenced by ``SNOWFLAKE_PRIVATE_KEY_PATH`` (the default,
   matching schemachange for this repo)

A PAT is used in place of a password and respects the user's granted roles, so
it still needs ``SNOWFLAKE_USER``. Secrets are read from the environment at
runtime and never persisted.

The mode-selection logic is a pure function so it can be unit tested without the
Snowflake driver; the connection construction is kept thin and exercised live.
"""

import os
from dataclasses import dataclass

DEFAULT_ACCOUNT = "<orgname>-<account>.west-us-2.azure"
PAT_AUTHENTICATOR = "PROGRAMMATIC_ACCESS_TOKEN"

MODE_PAT = "pat"
MODE_KEY_PAIR = "key_pair"

ENV_VAR_SUFFIXES = {"dev": "", "stage": "_STAGE"}


def env_var_suffix(env: str) -> str:
    return ENV_VAR_SUFFIXES.get((env or "").strip().casefold(), "")


def env_setting(environ, base: str, suffix: str):
    """Return the ``base`` setting, preferring the suffixed variant when set.

    Both the suffixed override and the base value are stripped so trailing
    whitespace from ``.env`` files cannot corrupt auth/config values.
    """
    if suffix:
        override = (environ.get(f"{base}{suffix}") or "").strip()
        if override:
            return override
    base_value = environ.get(base)
    return base_value.strip() if base_value is not None else base_value


@dataclass(frozen=True)
class SnowflakeAuth:
    mode: str
    token: str | None = None


def resolve_snowflake_auth(environ, *, env: str = "dev") -> SnowflakeAuth:
    suffix = env_var_suffix(env)
    token = (env_setting(environ, "SNOWFLAKE_PAT", suffix) or "").strip()
    if token:
        return SnowflakeAuth(mode=MODE_PAT, token=token)
    return SnowflakeAuth(mode=MODE_KEY_PAIR)


def _load_private_key(passphrase: bytes | None, *, suffix: str = ""):
    from cryptography.hazmat.primitives import serialization

    key_path = env_setting(os.environ, "SNOWFLAKE_PRIVATE_KEY_PATH", suffix)
    if not key_path:
        raise RuntimeError("SNOWFLAKE_PRIVATE_KEY_PATH is not set")
    with open(key_path, "rb") as handle:
        key = serialization.load_pem_private_key(handle.read(), password=passphrase)
    return key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def connect(*, database: str, env: str = "dev"):
    import snowflake.connector

    suffix = env_var_suffix(env)

    user = env_setting(os.environ, "SNOWFLAKE_USER", suffix)
    if not user:
        raise RuntimeError("SNOWFLAKE_USER is not set")

    common = dict(
        account=env_setting(os.environ, "SNOWFLAKE_ACCOUNT", suffix) or DEFAULT_ACCOUNT,
        user=user,
        role=env_setting(os.environ, "SNOWFLAKE_ROLE", suffix),
        warehouse=env_setting(os.environ, "SNOWFLAKE_WAREHOUSE", suffix),
        database=database,
        schema=env_setting(os.environ, "SNOWFLAKE_SCHEMA", suffix),
    )

    auth = resolve_snowflake_auth(os.environ, env=env)
    if auth.mode == MODE_PAT:
        return snowflake.connector.connect(
            authenticator=PAT_AUTHENTICATOR,
            token=auth.token,
            **common,
        )

    passphrase_raw = env_setting(os.environ, "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", suffix)
    passphrase = passphrase_raw.encode("utf-8") if passphrase_raw else None
    return snowflake.connector.connect(
        private_key=_load_private_key(passphrase, suffix=suffix),
        **common,
    )
