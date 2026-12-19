"""Configure the global provider used by FastAPI's native request tracing."""

from demand_common.tracing import configure_operational_tracing


def configure_api_tracing() -> None:
    """Install Jaeger tracing before constructing the FastAPI app and starting DBOS."""
    configure_operational_tracing("agent-api")
