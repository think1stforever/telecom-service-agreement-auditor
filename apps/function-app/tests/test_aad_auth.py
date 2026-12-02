from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from src.shared import AadTokenValidationError, validate_aad_access_token


def test_validate_aad_access_token_accepts_signed_expected_issuer_and_audience(monkeypatch):
    tenant_id = "00000000-0000-0000-0000-000000000001"
    audience = "api://service-agreements"
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    claims = {
        "sub": "reviewer-1",
        "iss": f"https://login.microsoftonline.com/{tenant_id}/v2.0",
        "aud": audience,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        "roles": ["service-agreements-finance-review-owner"],
        "sa_account_scope_key": "account-a",
        "sa_vendor_scope_key": "vendor-a",
    }
    token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test-key"})
    client = MagicMock()
    client.get_signing_key_from_jwt.return_value = SimpleNamespace(key=private_key.public_key())
    monkeypatch.setenv("SA_HIST_AAD_TENANT_ID", tenant_id)
    monkeypatch.setenv("SA_HIST_AAD_AUDIENCE", audience)
    monkeypatch.setattr("src.shared.aad_auth._jwks_client", lambda _: client)

    authenticated = validate_aad_access_token(f"Bearer {token}")

    assert authenticated["sub"] == "reviewer-1"
    assert authenticated["sa_account_scope_key"] == "account-a"


@pytest.mark.parametrize("authorization", ["", "Basic abc", "Bearer", "Bearer token extra"])
def test_validate_aad_access_token_rejects_missing_or_malformed_bearer_token(authorization):
    with pytest.raises(AadTokenValidationError, match="signed bearer token"):
        validate_aad_access_token(authorization)
