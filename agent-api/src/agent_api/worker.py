"""Run one planning agent turn per queued DBOS workflow."""

import os
import signal
from asyncio import to_thread
from collections.abc import AsyncIterable
from threading import Event

from dbos import DBOS
from opentelemetry.sdk.trace import TracerProvider
from pydantic_ai import (
    AgentRunResult,
    AgentStreamEvent,
    Conversation,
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
    ToolReturnPart,
)
from pydantic_ai.durable_exec.dbos import DBOSDurability
from pydantic_ai.messages import repair_messages

from agent_core import PlanningAgent, build_agent
from agent_core.scripted import dummy_action, recover, scripted_model
from agent_core.tracing import record_streamed_text
from demand_common.tracing import configure_agent_tracing, configure_operational_tracing, isolated_agent_trace

from agent_api import storage
from agent_api.workflows import EVENT_STREAM, QUEUE_NAME, WORKFLOW_NAME


async def emit(event: dict[str, object]) -> None:
    """Append a live event to the current workflow's durable stream."""
    await DBOS.write_stream_async(EVENT_STREAM, event)


def tool_result_event(result: ToolReturnPart) -> dict[str, object]:
    """Expose tool outcomes and the calls recorded by CodeMode in invocation order.

    A nested result is available only when run_code returns. Keep that evidence
    on the parent event, without inventing live progress or completion times.
    """
    event: dict[str, object] = {
        "kind": "tool_result",
        "tool_call_id": result.tool_call_id,
        "tool_name": result.tool_name,
        "result": result.content,
        "outcome": result.outcome,
    }
    if result.tool_name == "run_code" and result.metadata and result.metadata.get("code_mode"):
        nested: list[dict[str, object]] = []
        for call_id, call in result.metadata["tool_calls"].items():
            entry: dict[str, object] = {
                "tool_call_id": call_id,
                "tool_name": call.tool_name,
                "arguments": call.args_as_dict(),
            }
            if returned := result.metadata["tool_returns"].get(call_id):
                entry.update(result=returned.content, outcome=returned.outcome)
            nested.append(entry)
        event["nested_calls"] = nested
    return event


async def live_events(ctx: RunContext[None], events: AsyncIterable[AgentStreamEvent]) -> None:
    """Forward tool events immediately. Hold drafts until goal verification finishes."""
    draft = "goal" in ctx.active_capability_ids
    async for event in events:
        match event:
            case PartStartEvent(part=TextPart(content=text)) | PartDeltaEvent(delta=TextPartDelta(content_delta=text)):
                record_streamed_text(text)
                if not draft:
                    await emit({"kind": "text_delta", "text": text})
            case FunctionToolCallEvent(part=call, args_valid=valid):
                await emit({
                    "kind": "tool_call",
                    "tool_call_id": call.tool_call_id,
                    "tool_name": call.tool_name,
                    "arguments": call.args_as_dict(),
                    "args_valid": valid,
                })
            case FunctionToolResultEvent(part=result):
                await emit(tool_result_event(result))


def worker_agent(mcp_url: str, tracer_provider: TracerProvider | None = None) -> PlanningAgent:
    """Register the durable model, MCP operations and local tool steps before launch."""
    durability = DBOSDurability(
        event_stream_handler=live_events,
        model_step_config={"preemptible": True, "retries_allowed": False},
    )
    if os.getenv("OPENROUTER_API_KEY"):
        from pydantic_ai.models.openrouter import OpenRouterModel, OpenRouterModelSettings

        from agent_core.review import request_review

        return build_agent(
            OpenRouterModel(
                os.getenv("OPENROUTER_MODEL", "openai/gpt-6-luna"),
                settings=OpenRouterModelSettings(openrouter_reasoning={"effort": "low"}, parallel_tool_calls=False),
            ),
            mcp_url,
            onboarding=True,
            tools=[Tool(DBOS.step()(request_review))],
            capabilities=[durability],
            tracer_provider=tracer_provider,
        )
    return build_agent(
        scripted_model(),
        mcp_url,
        tools=[Tool(DBOS.step()(recover)), Tool(DBOS.step()(dummy_action), requires_approval=True)],
        capabilities=[durability],
        tracer_provider=tracer_provider,
    )


def register_workflow(agent: PlanningAgent, tracer_provider: TracerProvider | None = None) -> None:
    """Bind the queued workflow to this worker's agent."""

    database_url = os.environ["AGENT_DATABASE_URL"]
    verify_answer = any(cap.id == "goal" for cap in agent.root_capability.capabilities)

    @DBOS.step()
    async def load_run(run_id: str, conversation_id: str) -> tuple[storage.Run, Conversation]:
        """Checkpoint the input and history before executing any agent steps."""
        return await storage.load_run(database_url, run_id, conversation_id)

    @DBOS.step()
    async def save_run(previous: Conversation, result: AgentRunResult[str | DeferredToolRequests]) -> None:
        """Commit the result before the workflow returns."""
        await storage.save_run(database_url, previous, result)

    @DBOS.step()
    async def fail_run(run_id: str) -> None:
        """Checkpoint the failed outcome before DBOS closes the stream."""
        await storage.fail_run(database_url, run_id)

    @DBOS.workflow(name=WORKFLOW_NAME)
    async def run_agent(
        conversation_id: str,
        message: str | None,
        message_history: list[ModelMessage] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
    ) -> AgentRunResult[str | DeferredToolRequests]:
        """Execute a new message or a review decision in the original conversation."""
        run_id = DBOS.workflow_id
        if run_id is None:
            raise RuntimeError("The agent requires a DBOS workflow ID")
        try:
            run, previous = await load_run(run_id, conversation_id)
            result = await execute(run, previous, message, message_history, deferred_tool_results)
            await save_run(previous, result)
            return result
        except Exception:
            # DBOS cancellation and loss of workflow ownership bypass Exception.
            await fail_run(run_id)
            raise

    async def execute(
        run: storage.Run,
        previous: Conversation,
        message: str | None,
        message_history: list[ModelMessage] | None,
        deferred_tool_results: DeferredToolResults | None,
    ) -> AgentRunResult[str | DeferredToolRequests]:
        """Validate the queued input and run the agent against the last committed turn."""
        if message != run.message or (message_history is not None and message_history != previous.messages):
            raise storage.Conflict("Queued input differs from the stored conversation")
        if run.tool_call_id is None:
            if deferred_tool_results is not None:
                raise storage.Conflict("The run has no review decision")
        elif deferred_tool_results is None or deferred_tool_results.approvals != {
            run.tool_call_id: run.decision == "approve"
        }:
            raise storage.Conflict("Queued approval differs from the stored decision")
        # A stopped decision consumed the pending approval but left its call
        # unanswered. Only a new prompt can abandon it without executing it.
        history = repair_messages(previous.messages) if run.message is not None else previous.messages
        try:
            with isolated_agent_trace():
                result = await agent.run(
                    run.message,
                    conversation_id=run.conversation_id,
                    run_id=run.run_id,
                    metadata={"approvals": deferred_tool_results.approvals} if deferred_tool_results else None,
                    message_history=history,
                    deferred_tool_results=deferred_tool_results,
                )
                if verify_answer and isinstance(result.output, str):
                    await emit({"kind": "text_delta", "text": result.output})
                return result
        finally:
            # A subsequent worker crash must not discard a completed run's queued spans.
            if tracer_provider is not None:
                await to_thread(tracer_provider.force_flush)


def main() -> None:
    """Start the DBOS worker and listen until the process receives a stop signal."""
    stopped = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    operational_provider = configure_operational_tracing("agent-worker")
    agent_provider = configure_agent_tracing()
    DBOS(config={
        "name": "demand-agent",
        "system_database_url": os.environ["AGENT_DATABASE_URL"],
        "enable_otlp": operational_provider is not None,
    })
    agent = worker_agent(os.environ["PLANNING_MCP_URL"], tracer_provider=agent_provider)
    register_workflow(agent, agent_provider)
    DBOS.launch()
    try:
        DBOS.register_queue(QUEUE_NAME)
        stopped.wait()
    finally:
        DBOS.destroy()


if __name__ == "__main__":
    main()
