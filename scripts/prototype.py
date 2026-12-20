"""Run FunctionModel with Monty and the local planning backend. Each run uploads three CSV rows.

uv run --isolated --locked --package planning-mcp --with 'pydantic-ai-harness[code-mode]==0.83.0' --with 'pydantic-ai-slim[mcp]==2.83.0' scripts/prototype.py
"""

import os
from pathlib import Path

from demand_common.tracing import configure_agent_tracing
from planning_mcp.server import mount_api, server
from pydantic_ai import Agent, InstrumentationSettings, ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.capabilities import Instrumentation
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai_harness.code_mode import CodeMode

SOURCE = Path(__file__).resolve().parents[1] / "fixtures/seed-42/E10/baseline_history/map_distributor_allocation.csv"
SAMPLE = "\n".join(SOURCE.read_text().splitlines()[:4])
CODE = f"""
source = await upload(filename="allocations.csv", csv_text={SAMPLE!r})
name = source["data"]["parts"][0]["name"]
preview = await preview_import(import_id=source["id"], parts=[dict(name=name)])
part = preview["data"]["parts"][0]
assert part["row_count"] == len(part["sample_rows"])
totals = {{}}
for row in part["sample_rows"]:
    key = (row["customer_id"], row["product_id"])
    totals[key] = totals.get(key, 0) + int(row["share_pct"])
for (customer, product), pct in totals.items():
    if pct != 100:
        print(f"{{customer}} / {{product}} totals {{pct}}%. Which shares should change?")
"""


def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Ask Monty to inspect the upload, then relay the computed finding."""
    part = messages[-1].parts[-1]
    if isinstance(part, ToolReturnPart):
        return ModelResponse(parts=[TextPart(part.content["output"].strip())])
    return ModelResponse(parts=[ToolCallPart("run_code", {"code": CODE})])


if __name__ == "__main__":
    mount_api()
    os.environ.update(PHOENIX_OTLP_TRACES_ENDPOINT="http://localhost:6006/v1/traces", PHOENIX_PROJECT="planning-prototype")
    provider = configure_agent_tracing()
    agent = Agent(
        FunctionModel(respond, model_name="scripted-planning"),
        toolsets=[MCPToolset(server, tool_error_behavior="error")],
        capabilities=[CodeMode(), Instrumentation(InstrumentationSettings(tracer_provider=provider))],
    )
    answer = agent.run_sync("Do the distributor shares in this sample add up to 100%?").output
    print(answer)
    assert "LOC-001 / SKU-002 totals 95%" in answer
