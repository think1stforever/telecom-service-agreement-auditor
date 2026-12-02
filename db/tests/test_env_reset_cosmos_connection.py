from admin.env_reset import cosmos_connection as cc


def test_resolve_endpoint_defaults_from_account():
    endpoint = cc.resolve_endpoint({}, account="cosmos-telecom-audit-dev")
    assert endpoint == "https://cosmos-telecom-audit-dev.documents.azure.com:443/"


def test_resolve_endpoint_honors_override():
    endpoint = cc.resolve_endpoint(
        {"COSMOS_ENDPOINT": "https://custom:443/"}, account="cosmos-telecom-audit-dev"
    )
    assert endpoint == "https://custom:443/"


def test_connection_string_takes_priority():
    auth = cc.resolve_cosmos_auth(
        {
            "COSMOS_CONNECTION_STRING": "AccountEndpoint=https://x/;AccountKey=abc==;",
            "COSMOS_ACCOUNT_KEY": "should-be-ignored",
        },
        account="cosmos-telecom-audit-dev",
    )
    assert auth.mode == cc.MODE_CONNECTION_STRING
    assert auth.connection_string.startswith("AccountEndpoint=")
    assert auth.account_key is None


def test_account_key_used_when_no_connection_string():
    auth = cc.resolve_cosmos_auth(
        {"COSMOS_ACCOUNT_KEY": "primary-key=="}, account="cosmos-telecom-audit-dev"
    )
    assert auth.mode == cc.MODE_ACCOUNT_KEY
    assert auth.account_key == "primary-key=="
    assert auth.endpoint == "https://cosmos-telecom-audit-dev.documents.azure.com:443/"


def test_defaults_to_aad_when_no_secrets():
    auth = cc.resolve_cosmos_auth({}, account="cosmos-telecom-audit-dev")
    assert auth.mode == cc.MODE_AAD
    assert auth.connection_string is None
    assert auth.account_key is None


def test_blank_secrets_fall_through_to_aad():
    auth = cc.resolve_cosmos_auth(
        {"COSMOS_CONNECTION_STRING": "   ", "COSMOS_ACCOUNT_KEY": ""},
        account="cosmos-telecom-audit-dev",
    )
    assert auth.mode == cc.MODE_AAD


def test_secrets_are_stripped():
    auth = cc.resolve_cosmos_auth(
        {"COSMOS_ACCOUNT_KEY": "  key-with-space==  "}, account="cosmos-telecom-audit-dev"
    )
    assert auth.account_key == "key-with-space=="


def test_stage_uses_stage_suffixed_connection_string():
    auth = cc.resolve_cosmos_auth(
        {
            "COSMOS_CONNECTION_STRING": "AccountEndpoint=https://dev/;AccountKey=dev==;",
            "COSMOS_CONNECTION_STRING_STAGE": "AccountEndpoint=https://stage/;AccountKey=stg==;",
        },
        account="cosmos-telecom-audit-stage",
        env="stage",
    )
    assert auth.mode == cc.MODE_CONNECTION_STRING
    assert "stage" in auth.connection_string
    assert "dev" not in auth.connection_string


def test_stage_uses_stage_suffixed_account_key():
    auth = cc.resolve_cosmos_auth(
        {
            "COSMOS_ACCOUNT_KEY": "dev-key==",
            "COSMOS_ACCOUNT_KEY_STAGE": "stage-key==",
        },
        account="cosmos-telecom-audit-stage",
        env="stage",
    )
    assert auth.mode == cc.MODE_ACCOUNT_KEY
    assert auth.account_key == "stage-key=="


def test_stage_does_not_fall_back_to_dev_secrets():
    auth = cc.resolve_cosmos_auth(
        {
            "COSMOS_CONNECTION_STRING": "AccountEndpoint=https://dev/;AccountKey=dev==;",
            "COSMOS_ACCOUNT_KEY": "dev-key==",
        },
        account="cosmos-telecom-audit-stage",
        env="stage",
    )
    assert auth.mode == cc.MODE_AAD


def test_dev_env_ignores_stage_suffixed_secrets():
    auth = cc.resolve_cosmos_auth(
        {"COSMOS_CONNECTION_STRING_STAGE": "AccountEndpoint=https://stage/;AccountKey=stg==;"},
        account="cosmos-telecom-audit-dev",
        env="dev",
    )
    assert auth.mode == cc.MODE_AAD


def test_stage_endpoint_override_uses_stage_suffix():
    endpoint = cc.resolve_endpoint(
        {"COSMOS_ENDPOINT_STAGE": "https://stage-custom:443/"},
        account="cosmos-telecom-audit-stage",
        env="stage",
    )
    assert endpoint == "https://stage-custom:443/"
