"""Run one planning agent turn per queued DBOS workflow."""

import json
import os
import signal
from collections.abc import AsyncIterable
from threading import Event

from dbos import DBOS
from opentelemetry.trace import TracerProvider
from pydantic_ai import (
    AgentRunResult,
    AgentStreamEvent,
    DeferredToolRequests,
    DeferredToolResults,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelMessage,
    PartDeltaEvent,
    PartStartEvent,
    RunContext,
    TextPart,
    TextPartDelta,
    Tool,
)
from pydantic_ai.durable_exec.dbos import DBOSDurability

from agent_core import PlanningAgent, build_agent
from agent_core.scripted import dummy_action, recover, scripted_model

QUEUE_NAME = "agent-runs"
WORKFLOW_NAME = "run_agent"


async def emit(event: dict[str, object]) -> None:
    """Deliver a live event to the worker log until S1-06 connects the persistent stream."""
    DBOS.logger.info("Run %s %s", DBOS.workflow_id, json.dumps(event, ensure_ascii=False))


async def live_events(ctx: RunContext[None], events: AsyncIterable[AgentStreamEvent]) -> None:
    """Forward text and tool events inside the steps that produce them."""
    async for event in events:
        match event:
            case PartStartEvent(part=TextPart(content=text)) | PartDeltaEvent(delta=TextPartDelta(content_delta=text)):
                await emit({"kind": "text_delta", "text": text})
            case FunctionToolCallEvent(part=call):
                await emit({
                    "kind": "tool_call",
                    "tool_call_id": call.tool_call_id,
                    "tool_name": call.tool_name,
                    "arguments": call.args_as_dict(),
                })
            case FunctionToolResultEvent(part=result):
                await emit({
                    "kind": "tool_result",
                    "tool_call_id": result.tool_call_id,
                    "tool_name": result.tool_name,
                    "result": result.content,
                })


def worker_agent(mcp_url: str, tracer_provider: TracerProvider | None = None) -> PlanningAgent:
    """Register the durable model, MCP operations and local tool steps before launch."""
    durability = DBOSDurability(
        event_stream_handler=live_events,
        model_step_config={"preemptible": True, "retries_allowed": False},
    )
    return build_agent(
        scripted_model(),
        mcp_url,
        tools=[Tool(DBOS.step()(recover)), Tool(DBOS.step()(dummy_action), requires_approval=True)],
        capabilities=[durability],
        tracer_provider=tracer_provider,
    )


def register_workflow(agent: PlanningAgent) -> None:
    """Bind the queued workflow to this worker's agent."""

    @DBOS.workflow(name=WORKFLOW_NAME)
    async def run_agent(
        conversation_id: str,
        message: str | None,
        message_history: list[ModelMessage] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
    ) -> AgentRunResult[str | DeferredToolRequests]:
        """Execute a new message or a review decision in the original conversation."""
        run_id = DBOS.workflow_id
        return await agent.run(
            message,
            conversation_id=conversation_id,
            run_id=run_id,
            metadata={"run_id": run_id},
            message_history=message_history,
            deferred_tool_results=deferred_tool_results,
        )


def main() -> None:
    """Start the DBOS worker and listen until the process receives a stop signal."""
    stopped = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    DBOS(config={"name": "demand-agent", "system_database_url": os.environ["AGENT_DATABASE_URL"]})
    register_workflow(worker_agent(os.environ["PLANNING_MCP_URL"]))
    DBOS.launch()
    try:
        DBOS.register_queue(QUEUE_NAME)
        stopped.wait()
    finally:
        DBOS.destroy()


if __name__ == "__main__":
    main()
