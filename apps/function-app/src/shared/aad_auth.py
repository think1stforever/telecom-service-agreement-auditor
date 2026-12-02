"""Microsoft Entra access-token validation for protected HTTP functions."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Mapping

import jwt
from jwt.exceptions import PyJWKClientError, PyJWTError

from . import ConfigError, require_env


class AadTokenValidationError(ValueError):
    """Raised when a bearer token cannot be authenticated."""


def _bearer_token(authorization: str) -> str:
    parts = authorization.strip().split()
    if len(parts) != 2 or parts[0].casefold() != "bearer" or not parts[1]:
        raise AadTokenValidationError("A signed bearer token is required")
    return parts[1]


def _tenant_id() -> str:
    tenant_id = require_env("SA_HIST_AAD_TENANT_ID")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", tenant_id):
        raise ConfigError("SA_HIST_AAD_TENANT_ID contains invalid characters")
    return tenant_id


@lru_cache(maxsize=4)
def _jwks_client(tenant_id: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(
        f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys",
        cache_keys=True,
        lifespan=300,
    )


def validate_aad_access_token(authorization: str) -> Mapping[str, Any]:
    """Validate an Entra v2 access token and return its authenticated claims."""

    token = _bearer_token(authorization)
    tenant_id = _tenant_id()
    audience = require_env("SA_HIST_AAD_AUDIENCE")
    issuer = f"https://login.microsoftonline.com/{tenant_id}/v2.0"
    try:
        signing_key = _jwks_client(tenant_id).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            leeway=30,
            options={"require": ["exp", "iss", "aud"]},
        )
    except (PyJWKClientError, PyJWTError) as exc:
        raise AadTokenValidationError("Bearer token validation failed") from exc
    if not isinstance(claims, dict):
        raise AadTokenValidationError("Bearer token claims are invalid")
    return claims
