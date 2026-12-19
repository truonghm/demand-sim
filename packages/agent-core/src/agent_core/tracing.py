"""Keep partial model output on the Pydantic AI request span across a durable step."""

from contextvars import ContextVar
from typing import Any

from opentelemetry import trace
from pydantic_ai import AgentRunResult, ModelResponse, RunContext
from pydantic_ai.capabilities import AbstractCapability, WrapModelRequestHandler, WrapRunHandler
from pydantic_ai.models import ModelRequestContext

_chunks: ContextVar[list[str]] = ContextVar("streamed_text")


def record_streamed_text(text: str) -> None:
    """Collect a live text delta only while a traced model request is active."""
    if (chunks := _chunks.get(None)) is not None:
        chunks.append(text)


def _mark_interruption(error: BaseException) -> None:
    """Pydantic AI records Exception, but cancellation can derive directly from BaseException."""
    if not isinstance(error, Exception):
        trace.get_current_span().set_status(trace.StatusCode.ERROR, type(error).__name__)


class TraceInterruptedOutput(AbstractCapability[None]):
    """Retain streamed text when the durable model step exits without returning a response."""

    async def wrap_run(self, ctx: RunContext[None], *, handler: WrapRunHandler) -> AgentRunResult[Any]:
        """Share a buffer across the model span task and the graph task that consumes the stream."""
        token = _chunks.set([])
        try:
            return await handler()
        except BaseException as error:
            _mark_interruption(error)
            raise
        finally:
            _chunks.reset(token)

    async def wrap_model_request(
        self,
        ctx: RunContext[None],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        """Record partial output before the enclosing Instrumentation capability ends its span."""
        chunks = _chunks.get()
        chunks.clear()
        try:
            return await handler(request_context)
        except BaseException as error:
            _mark_interruption(error)
            if chunks:
                span = trace.get_current_span()
                text = "".join(chunks)
                span.set_attribute("llm.output_messages.0.message.content", text)
                span.set_attribute("output.value", text)
            raise
