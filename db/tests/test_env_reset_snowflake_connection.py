from admin.env_reset import snowflake_connection as sc


def test_pat_used_when_present():
    auth = sc.resolve_snowflake_auth({"SNOWFLAKE_PAT": "eyJ-token"})
    assert auth.mode == sc.MODE_PAT
    assert auth.token == "eyJ-token"


def test_pat_takes_priority_over_key_pair():
    auth = sc.resolve_snowflake_auth(
        {"SNOWFLAKE_PAT": "tok", "SNOWFLAKE_PRIVATE_KEY_PATH": "/x/key.pem"}
    )
    assert auth.mode == sc.MODE_PAT


def test_defaults_to_key_pair_when_no_pat():
    auth = sc.resolve_snowflake_auth({"SNOWFLAKE_PRIVATE_KEY_PATH": "/x/key.pem"})
    assert auth.mode == sc.MODE_KEY_PAIR
    assert auth.token is None


def test_blank_pat_falls_through_to_key_pair():
    auth = sc.resolve_snowflake_auth({"SNOWFLAKE_PAT": "   "})
    assert auth.mode == sc.MODE_KEY_PAIR


def test_pat_is_stripped():
    auth = sc.resolve_snowflake_auth({"SNOWFLAKE_PAT": "  tok  "})
    assert auth.token == "tok"


def test_env_var_suffix_maps_stage():
    assert sc.env_var_suffix("stage") == "_STAGE"
    assert sc.env_var_suffix("STAGE") == "_STAGE"
    assert sc.env_var_suffix("dev") == ""
    assert sc.env_var_suffix("") == ""


def test_env_setting_prefers_suffixed_when_stage():
    value = sc.env_setting(
        {"SNOWFLAKE_ROLE": "DEV_ROLE", "SNOWFLAKE_ROLE_STAGE": "STAGE_ROLE"},
        "SNOWFLAKE_ROLE",
        "_STAGE",
    )
    assert value == "STAGE_ROLE"


def test_env_setting_falls_back_to_base_when_suffixed_absent():
    value = sc.env_setting(
        {"SNOWFLAKE_ACCOUNT": "shared-account"},
        "SNOWFLAKE_ACCOUNT",
        "_STAGE",
    )
    assert value == "shared-account"


def test_env_setting_ignores_blank_suffixed_value():
    value = sc.env_setting(
        {"SNOWFLAKE_ROLE": "DEV_ROLE", "SNOWFLAKE_ROLE_STAGE": "   "},
        "SNOWFLAKE_ROLE",
        "_STAGE",
    )
    assert value == "DEV_ROLE"


def test_env_setting_uses_base_when_no_suffix():
    value = sc.env_setting(
        {"SNOWFLAKE_ROLE": "DEV_ROLE", "SNOWFLAKE_ROLE_STAGE": "STAGE_ROLE"},
        "SNOWFLAKE_ROLE",
        "",
    )
    assert value == "DEV_ROLE"


def test_env_setting_strips_base_value():
    value = sc.env_setting(
        {"SNOWFLAKE_ACCOUNT": "  shared-account  "},
        "SNOWFLAKE_ACCOUNT",
        "_STAGE",
    )
    assert value == "shared-account"


def test_resolve_snowflake_auth_stage_prefers_stage_pat():
    auth = sc.resolve_snowflake_auth(
        {"SNOWFLAKE_PAT": "dev-tok", "SNOWFLAKE_PAT_STAGE": "stage-tok"},
        env="stage",
    )
    assert auth.mode == sc.MODE_PAT
    assert auth.token == "stage-tok"
