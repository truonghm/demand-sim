"""Demand planning agent definition and tool configuration."""

from collections.abc import Sequence
from importlib.metadata import version

from opentelemetry.trace import TracerProvider
from pydantic_ai import Agent, DeferredToolRequests, InstrumentationSettings, Tool
from pydantic_ai.capabilities import AbstractCapability, Instrumentation
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models import Model

from .tracing import TraceInterruptedOutput

type PlanningAgent = Agent[None, str | DeferredToolRequests]


def build_agent(
    model: Model,
    mcp_url: str,
    *,
    onboarding: bool = False,
    tools: Sequence[Tool[None]] = (),
    capabilities: Sequence[AbstractCapability[None]] = (),
    tracer_provider: TracerProvider | None = None,
) -> PlanningAgent:
    """Build an agent for the worker or a standalone caller.

    Args:
        model: Model instance selected by the caller.
        mcp_url: Streamable HTTP endpoint for the planning tools.
        onboarding: Enable Monty and the planner-facing instructions.
        tools: Additional local tools, including the scripted actions in Sprint 1.
        capabilities: Runtime capabilities such as workflow durability.
        tracer_provider: Dedicated agent provider when tracing is enabled.
    """
    enabled = list(capabilities)
    instructions = "Inspect planning data with the planning tools. Use the returned records in your answer."
    if onboarding:
        from pydantic_ai_harness.code_mode import CodeMode

        enabled.append(CodeMode(tools=lambda ctx, tool: tool.name != "request_review"))
        instructions = (
            "Help a demand planner onboard data. Use planning tools to investigate, show evidence and ask "
            "about uncertain business meaning. Preview changes and explain their impact. "
            "When asked to publish, call request_review once per required decision, one at a time, "
            "then apply the approved preview. Stop on rejection. Report errors and verify publication before claiming success."
        )
    agent_version = version("agent-core")
    if tracer_provider is not None:
        enabled.append(Instrumentation(settings=InstrumentationSettings(tracer_provider=tracer_provider)))
        enabled.append(TraceInterruptedOutput())
    return Agent(
        model,
        name="planning_agent",
        metadata=lambda ctx: {"run_id": ctx.run_id, "agent_version": agent_version},
        instructions=instructions,
        output_type=[str, DeferredToolRequests],
        toolsets=[MCPToolset(mcp_url, id="planning", tool_error_behavior="failed" if onboarding else "error")],
        tools=tools,
        capabilities=enabled,
    )
