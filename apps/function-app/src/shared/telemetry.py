from __future__ import annotations

import logging
import os
from typing import Any, Mapping, Optional

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.propagate import extract, inject
from opentelemetry.trace import SpanKind, Status, StatusCode

_CONFIGURED_CONN: Optional[str] = None
_LAST_FAILED_CONN: Optional[str] = None
_logger = logging.getLogger("sa")
_TRACER_NAME = "sa.function-app"


def configure() -> None:
    global _CONFIGURED_CONN, _LAST_FAILED_CONN
    conn = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
    if not conn:
        return
    if conn == _CONFIGURED_CONN or conn == _LAST_FAILED_CONN:
        return
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor

        configure_azure_monitor(
            connection_string=conn,
            logger_name="sa",
            resource_attributes={"service.namespace": "telecom_audit.service_agreements"},
        )
        _CONFIGURED_CONN = conn
        _LAST_FAILED_CONN = None
    except Exception:
        _LAST_FAILED_CONN = conn
        logging.getLogger(__name__).exception("telemetry_configure_failed")


def tracer():
    configure()
    return trace.get_tracer(_TRACER_NAME)


def current_run_id() -> Optional[str]:
    span = trace.get_current_span()
    ctx = span.get_span_context()
    if not ctx.is_valid or ctx.trace_id == 0:
        return None
    return format(ctx.trace_id, "032x")


def inject_trace_context(payload: dict) -> dict:
    carrier: dict = {}
    inject(carrier)
    if carrier:
        payload["_trace"] = carrier
    return payload


def resume_trace_context(payload: Mapping[str, Any]):
    carrier: Mapping[str, Any] = {}
    if isinstance(payload, Mapping):
        raw = payload.get("_trace")
        if isinstance(raw, Mapping):
            carrier = raw
    return otel_context.attach(extract(carrier))


def detach_trace_context(token) -> None:
    otel_context.detach(token)


def start_consumer_span(name: str, *, attributes: Optional[Mapping[str, Any]] = None):
    return tracer().start_as_current_span(
        name, kind=SpanKind.CONSUMER, attributes=dict(attributes or {})
    )


def start_producer_span(name: str, *, attributes: Optional[Mapping[str, Any]] = None):
    return tracer().start_as_current_span(
        name, kind=SpanKind.PRODUCER, attributes=dict(attributes or {})
    )


def _custom_dimensions(run_id: Optional[str], kwargs: dict) -> dict:
    inferred = run_id if run_id is not None else current_run_id()
    if inferred is None:
        return dict(kwargs)
    return {"run_id": inferred, **kwargs}


_RENDERED_MESSAGE_FIELDS = ("run_id", "event", "document_id", "error")


def _render_log(message: str, fields: dict) -> str:
    rendered = [
        f"{key}={fields[key]}"
        for key in _RENDERED_MESSAGE_FIELDS
        if fields.get(key) is not None
    ]
    return f"{message} | {' '.join(rendered)}" if rendered else message


def _mark_active_span_error(exc: BaseException) -> None:
    span = trace.get_current_span()
    ctx = span.get_span_context()
    if ctx.is_valid:
        span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR))


def log_info(message: str, run_id: Optional[str] = None, **kwargs) -> None:
    configure()
    dimensions = _custom_dimensions(run_id, kwargs)
    _logger.info(_render_log(message, dimensions), extra={"custom_dimensions": dimensions})


def log_error(
    message: str,
    run_id: Optional[str] = None,
    exc: Optional[BaseException] = None,
    **kwargs,
) -> None:
    configure()
    if exc is not None:
        _mark_active_span_error(exc)
        exc_info: Any = (type(exc), exc, exc.__traceback__)
    else:
        exc_info = None
    dimensions = _custom_dimensions(run_id, kwargs)
    _logger.error(
        _render_log(message, dimensions),
        exc_info=exc_info,
        extra={"custom_dimensions": dimensions},
    )
