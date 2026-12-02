import logging
from unittest.mock import patch

import pytest


def _fresh_telemetry():
    from src.shared import telemetry

    telemetry._CONFIGURED_CONN = None
    telemetry._LAST_FAILED_CONN = None
    return telemetry


@pytest.fixture(scope="module", autouse=True)
def _install_tracer_provider():
    """Install a real SDK TracerProvider so spans have valid trace_ids in tests."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider

    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        try:
            trace.set_tracer_provider(TracerProvider())
        except Exception:
            pass
    yield


def test_configure_is_idempotent(monkeypatch):
    monkeypatch.setenv(
        "APPLICATIONINSIGHTS_CONNECTION_STRING",
        "InstrumentationKey=00000000-0000-0000-0000-000000000000",
    )
    telemetry = _fresh_telemetry()
    with patch("azure.monitor.opentelemetry.configure_azure_monitor") as mock_cfg:
        telemetry.configure()
        telemetry.configure()
    assert mock_cfg.call_count == 1
    assert telemetry._CONFIGURED_CONN == "InstrumentationKey=00000000-0000-0000-0000-000000000000"


def test_configure_retries_when_connection_string_appears_after_first_call(monkeypatch):
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    telemetry = _fresh_telemetry()
    with patch("azure.monitor.opentelemetry.configure_azure_monitor") as mock_cfg:
        telemetry.configure()
        assert mock_cfg.call_count == 0
        monkeypatch.setenv(
            "APPLICATIONINSIGHTS_CONNECTION_STRING",
            "InstrumentationKey=11111111-1111-1111-1111-111111111111",
        )
        telemetry.configure()
    assert mock_cfg.call_count == 1
    assert telemetry._CONFIGURED_CONN == "InstrumentationKey=11111111-1111-1111-1111-111111111111"


def test_configure_no_connection_string_skips_azure_monitor(monkeypatch):
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    telemetry = _fresh_telemetry()
    with patch("azure.monitor.opentelemetry.configure_azure_monitor") as mock_cfg:
        telemetry.configure()
    mock_cfg.assert_not_called()


def test_configure_with_connection_string_calls_azure_monitor(monkeypatch):
    monkeypatch.setenv(
        "APPLICATIONINSIGHTS_CONNECTION_STRING",
        "InstrumentationKey=00000000-0000-0000-0000-000000000000",
    )
    telemetry = _fresh_telemetry()
    with patch("azure.monitor.opentelemetry.configure_azure_monitor") as mock_cfg:
        telemetry.configure()
    mock_cfg.assert_called_once()
    kwargs = mock_cfg.call_args.kwargs
    assert kwargs["logger_name"] == "sa"
    assert "service.namespace" in kwargs["resource_attributes"]


def test_configure_swallows_azure_monitor_failure(monkeypatch):
    monkeypatch.setenv(
        "APPLICATIONINSIGHTS_CONNECTION_STRING",
        "InstrumentationKey=00000000-0000-0000-0000-000000000000",
    )
    telemetry = _fresh_telemetry()
    with patch(
        "azure.monitor.opentelemetry.configure_azure_monitor",
        side_effect=RuntimeError("export failed"),
    ) as mock_cfg:
        telemetry.configure()
        telemetry.configure()
    assert mock_cfg.call_count == 1
    assert telemetry._CONFIGURED_CONN is None
    assert telemetry._LAST_FAILED_CONN == "InstrumentationKey=00000000-0000-0000-0000-000000000000"


def test_log_info_without_run_id(monkeypatch):
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    telemetry = _fresh_telemetry()
    with patch.object(telemetry._logger, "info") as mock_info:
        telemetry.log_info("msg", foo="bar")
    mock_info.assert_called_once_with(
        "msg", extra={"custom_dimensions": {"foo": "bar"}}
    )


def test_log_info_with_run_id(monkeypatch):
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    telemetry = _fresh_telemetry()
    with patch.object(telemetry._logger, "info") as mock_info:
        telemetry.log_info("msg", run_id="abc", foo="bar")
    mock_info.assert_called_once_with(
        "msg | run_id=abc",
        extra={"custom_dimensions": {"run_id": "abc", "foo": "bar"}},
    )


def test_log_error_without_exc(monkeypatch):
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    telemetry = _fresh_telemetry()
    with patch.object(telemetry._logger, "error") as mock_error:
        telemetry.log_error("bad", run_id="abc", foo="bar")
    mock_error.assert_called_once_with(
        "bad | run_id=abc",
        exc_info=None,
        extra={"custom_dimensions": {"run_id": "abc", "foo": "bar"}},
    )


def test_log_error_with_exc_attaches_exc_info(monkeypatch, caplog):
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    telemetry = _fresh_telemetry()
    try:
        raise ValueError("boom")
    except ValueError as exc:
        with caplog.at_level(logging.ERROR, logger="sa"):
            telemetry.log_error("test_event", exc=exc, key="value")
    rec = next(r for r in caplog.records if "test_event" in r.message)
    assert rec.exc_info is not None
    assert rec.exc_info[0] is ValueError
    assert rec.custom_dimensions == {"key": "value"}


def test_shared_reexports_telemetry_helpers():
    from src import shared
    from src.shared import telemetry

    assert shared.log_info is telemetry.log_info
    assert shared.log_error is telemetry.log_error
    assert shared.configure is telemetry.configure
    assert shared.tracer is telemetry.tracer
    assert shared.current_run_id is telemetry.current_run_id
    assert shared.inject_trace_context is telemetry.inject_trace_context
    assert shared.resume_trace_context is telemetry.resume_trace_context
    assert shared.start_consumer_span is telemetry.start_consumer_span
    assert shared.start_producer_span is telemetry.start_producer_span


def test_current_run_id_returns_none_when_no_active_span():
    telemetry = _fresh_telemetry()
    assert telemetry.current_run_id() is None


def test_current_run_id_returns_32_char_hex_inside_active_span():
    telemetry = _fresh_telemetry()
    with telemetry.start_consumer_span("test.span"):
        run_id = telemetry.current_run_id()
    assert run_id is not None
    assert len(run_id) == 32
    int(run_id, 16)


def test_inject_trace_context_adds_trace_carrier_inside_span():
    telemetry = _fresh_telemetry()
    payload = {"document_id": "doc-1"}
    with telemetry.start_producer_span("test.producer"):
        telemetry.inject_trace_context(payload)
    assert "_trace" in payload
    assert "traceparent" in payload["_trace"]
    assert payload["document_id"] == "doc-1"


def test_inject_trace_context_omits_carrier_when_no_active_span():
    telemetry = _fresh_telemetry()
    payload = {"document_id": "doc-2"}
    telemetry.inject_trace_context(payload)
    assert "_trace" not in payload


def test_resume_trace_context_continues_trace_id_across_consumer_span():
    telemetry = _fresh_telemetry()
    carrier_payload: dict = {}
    with telemetry.start_producer_span("test.producer"):
        producer_trace_id = telemetry.current_run_id()
        telemetry.inject_trace_context(carrier_payload)

    token = telemetry.resume_trace_context(carrier_payload)
    try:
        with telemetry.start_consumer_span("test.consumer"):
            consumer_trace_id = telemetry.current_run_id()
    finally:
        telemetry.detach_trace_context(token)

    assert producer_trace_id is not None
    assert producer_trace_id == consumer_trace_id


def test_resume_trace_context_without_carrier_is_safe():
    telemetry = _fresh_telemetry()
    token = telemetry.resume_trace_context({"document_id": "no-trace"})
    try:
        with telemetry.start_consumer_span("test.consumer"):
            run_id = telemetry.current_run_id()
    finally:
        telemetry.detach_trace_context(token)
    assert run_id is not None
    assert len(run_id) == 32


def test_log_info_auto_derives_run_id_from_active_span(monkeypatch):
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    telemetry = _fresh_telemetry()
    with patch.object(telemetry._logger, "info") as mock_info:
        with telemetry.start_consumer_span("test.span"):
            expected_run_id = telemetry.current_run_id()
            telemetry.log_info("msg", foo="bar")
    mock_info.assert_called_once_with(
        f"msg | run_id={expected_run_id}",
        extra={"custom_dimensions": {"run_id": expected_run_id, "foo": "bar"}},
    )


def test_log_error_marks_active_span_as_error_when_exc_given():
    telemetry = _fresh_telemetry()
    from opentelemetry.trace import StatusCode

    with telemetry.start_consumer_span("test.span") as span:
        try:
            raise ValueError("boom")
        except ValueError as exc:
            telemetry.log_error("test_event", exc=exc)
        status = span.status

    assert status.status_code == StatusCode.ERROR


def test_log_error_without_exc_does_not_mark_span(monkeypatch):
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    telemetry = _fresh_telemetry()
    from opentelemetry.trace import StatusCode

    with telemetry.start_consumer_span("test.span") as span:
        telemetry.log_error("test_event", key="value")
        status = span.status

    assert status.status_code != StatusCode.ERROR


def test_send_event_with_tags_injects_trace_carrier(monkeypatch):
    """`send_event_with_tags` must call inject_trace_context before producing."""
    from src import shared

    telemetry = _fresh_telemetry()
    captured = {}

    class _FakeBatch:
        def add(self, event_data):
            captured["body"] = event_data.body_as_str()

    class _FakeProducer:
        def create_batch(self):
            return _FakeBatch()

        def send_batch(self, batch):
            captured["sent"] = True

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr(shared, "get_event_hub_producer", lambda c, n: _FakeProducer())

    payload = {"document_id": "doc-trace"}
    with telemetry.start_producer_span("test.send"):
        expected_run_id = telemetry.current_run_id()
        shared.send_event_with_tags("Endpoint=sb://x/", "eh", payload)

    import json as _json

    sent_payload = _json.loads(captured["body"])
    assert "_trace" in sent_payload
    assert "traceparent" in sent_payload["_trace"]
    assert expected_run_id is not None
    assert expected_run_id in sent_payload["_trace"]["traceparent"]
