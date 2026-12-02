import azure.functions as func

import function_app

APIM_FRONTED_ANONYMOUS = {
    "sa_func_main",
    "sa_sub_ingest_service_order",
    "sa_sub_trigger_analysis",
}

NON_APIM_FUNCTION_KEY = {
    "sa_sub_publish_anomaly",
}


FUNCTIONS = function_app.app.get_functions()


def _http_auth_levels():
    levels = {}
    for fn in FUNCTIONS:
        trigger = fn.get_trigger()
        if trigger is not None and "Http" in type(trigger).__name__:
            levels[fn.get_function_name()] = trigger.auth_level
    return levels


HTTP_AUTH_LEVELS = _http_auth_levels()


def test_app_default_auth_level_is_function():
    assert function_app.app.auth_level == func.AuthLevel.FUNCTION


def test_apim_fronted_routes_are_anonymous():
    for name in APIM_FRONTED_ANONYMOUS:
        assert HTTP_AUTH_LEVELS[name] == func.AuthLevel.ANONYMOUS


def test_non_apim_http_routes_require_function_key():
    for name in NON_APIM_FUNCTION_KEY:
        assert HTTP_AUTH_LEVELS[name] == func.AuthLevel.FUNCTION


def test_historical_anomalies_has_only_the_wildcard_route_registration():
    assert not any(
        fn.get_function_name() == "sa_func_main_historical_anomalies"
        for fn in FUNCTIONS
    )
    main_function = next(fn for fn in FUNCTIONS if fn.get_function_name() == "sa_func_main")
    trigger = main_function.get_trigger()
    assert trigger.route == "sa_func_main/{*path}"
    assert any(method.value == "GET" for method in trigger.methods)
