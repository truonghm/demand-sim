"""Configure separate operational and agent tracing pipelines at startup."""

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

from openinference.instrumentation.pydantic_ai import OpenInferenceSpanProcessor
from opentelemetry import context, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

_logger = logging.getLogger(__name__)
_agent_scope_key = context.create_key("demand_common.agent_trace")
_operational_lock = Lock()
_operational_provider: TracerProvider | None = None


def configure_operational_tracing(service_name: str, *, enabled: bool = True) -> TracerProvider | None:
    """Install the global Jaeger provider before starting service instrumentation.

    Args:
        service_name: Name to use for the service in Jaeger.
        enabled: Whether to configure this pipeline. False disables setup silently.

    Returns:
        The provider for this service, or None if disabled or the
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT setting is missing.

    Raises:
        RuntimeError: A different global provider or service name is already set.
    """
    global _operational_provider

    if not enabled:
        return None

    with _operational_lock:
        if _operational_provider is not None:
            if _operational_provider.resource.attributes["service.name"] != service_name:
                raise RuntimeError("Operational tracing is already configured for another service")
            return _operational_provider

        endpoint = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        if not endpoint:
            _logger.warning("Operational tracing is not configured: OTEL_EXPORTER_OTLP_TRACES_ENDPOINT is missing")
            return None

        if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            raise RuntimeError("A global tracer provider is already configured; configure Jaeger at service startup")

        provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        trace.set_tracer_provider(provider)
        if trace.get_tracer_provider() is not provider:
            provider.shutdown()
            raise RuntimeError("Could not install the Jaeger tracer provider")

        _operational_provider = provider
        return provider


def configure_agent_tracing(*, enabled: bool = True) -> TracerProvider | None:
    """Create the Phoenix provider without changing the global provider.

    Pass the returned provider to Pydantic AI's instrumentation. It translates
    spans to OpenInference before export. Create one provider per worker or runner.

    Args:
        enabled: Whether to configure this pipeline. False disables setup silently.

    Returns:
        The provider, or None if disabled or PHOENIX_OTLP_TRACES_ENDPOINT or
        PHOENIX_PROJECT is missing.
    """
    if not enabled:
        return None

    endpoint = os.environ.get("PHOENIX_OTLP_TRACES_ENDPOINT")
    if not endpoint:
        _logger.warning("Agent tracing is not configured: PHOENIX_OTLP_TRACES_ENDPOINT is missing")
        return None

    project = os.environ.get("PHOENIX_PROJECT")
    if not project:
        _logger.warning("Agent tracing is not configured: PHOENIX_PROJECT is missing")
        return None

    resource = Resource.create({"openinference.project.name": project})
    provider = TracerProvider(resource=resource, sampler=ALWAYS_ON)
    provider.add_span_processor(OpenInferenceSpanProcessor())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    return provider


@contextmanager
def isolated_agent_trace() -> Iterator[None]:
    """Let the outermost Pydantic AI run start a root span in a fresh context.

    Wrap the entire awaited agent call, including any stream consumption. Nested
    scopes keep the active span. On exit, including failure or cancellation, this
    restores the caller's context.
    """
    if context.get_value(_agent_scope_key):
        yield
        return

    token = context.attach(context.set_value(_agent_scope_key, True, context.Context()))
    try:
        yield
    finally:
        context.detach(token)
