"""Sprint 1 model and local actions for synthetic planning conversations."""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field
from pydantic_ai import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel

type Token = Annotated[str, Field(pattern=r"^[0-9a-f]+$")]


class Command(BaseModel):
    """A scripted user message. The token also identifies its control files."""

    scenario: str
    token: Token
    version_id: str | None = None
    product_id: str | None = None
    value: str | None = None


@dataclass
class Turn:
    """A user command and the single tool return that belongs to it, if any."""

    command: Command
    result: ToolReturnPart | None = None

    def product_name(self) -> str:
        """Read the requested product from the inspection tool's structured result."""
        if self.result is None or self.result.tool_name != "inspect_client_data" or self.result.outcome != "success":
            raise ValueError("Missing successful inspection result")
        for row in self.result.content["rows"]:
            if row["product_id"] == self.command.product_id:
                return row["product_name"]
        raise ValueError("Product missing from inspection result")


def _turns(messages: list[ModelMessage]) -> list[Turn]:
    """Reconstruct turns from model input, including a resumed approval."""
    turns: list[Turn] = []
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                turns.append(Turn(Command.model_validate_json(part.content)))
            elif isinstance(part, ToolReturnPart) and turns:
                turns[-1].result = part
    return turns


def _previous(turns: list[Turn], scenario: str) -> Turn:
    """Find the most recent matching user request in saved history."""
    for turn in reversed(turns):
        if turn.command.scenario == scenario:
            return turn
    raise ValueError(f"No earlier {scenario} request")


def _remembered(turns: list[Turn]) -> str:
    """Read the previously supplied value from saved messages."""
    value = _previous(turns, "remember").command.value
    if value is None:
        raise ValueError("Missing remembered value")
    return value


async def _wait(token: str, gate: Literal["next", "finish"]) -> None:
    """Wait for a reusable signal only when the worker has a control directory."""
    if directory := os.environ.get("AGENT_TEST_CONTROL_DIR"):
        signal = Path(directory) / f"{token}.{gate}"
        async with asyncio.timeout(300):
            while not signal.is_file():
                await asyncio.sleep(0.05)


def _record(token: str, action: Literal["recover", "approval"]) -> None:
    """Append one record per invocation. Closing the file flushes the record."""
    if directory := os.environ.get("AGENT_TEST_CONTROL_DIR"):
        with (Path(directory) / f"{token}.{action}.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"token": token}) + "\n")


async def recover(token: Token) -> str:
    """Record a recovery action and return its identifier."""
    _record(token, "recover")
    return f"recover:{token}"


async def dummy_action(token: Token) -> str:
    """Record an approved action and return the decision."""
    _record(token, "approval")
    return "approved"


async def _script(messages: list[ModelMessage]) -> AsyncIterator[str | ToolCallPart]:
    """Generate one model response from the messages supplied by the agent."""
    *history, current = _turns(messages)
    command, result = current.command, current.result
    token = command.token
    match command.scenario:
        case "inspect":
            if command.version_id is None or command.product_id is None:
                raise ValueError("Inspection requires version_id and product_id")
            if result is None:
                yield ToolCallPart(
                    "inspect_client_data", {"version_id": command.version_id, "product_id": command.product_id}
                )
                return
            yield current.product_name()
            await _wait(token, "finish")
            yield " (inspected)"
        case "recall_inspection":
            yield _previous(history, "inspect").product_name()
        case "remember":
            if command.value is None:
                raise ValueError("Missing value to remember")
            yield command.value
        case "approval":
            if result is None:
                yield ToolCallPart("dummy_action", {"token": token})
                return
            if result.tool_name != "dummy_action" or result.outcome not in {"success", "denied"}:
                raise ValueError("Unexpected approval result")
            decision = "rejected" if result.outcome == "denied" else result.content
            yield f"{decision}:{_remembered(history)}"
        case "recover":
            if result is None:
                yield ToolCallPart("recover", {"token": token})
                return
            if result.tool_name != "recover" or result.outcome != "success":
                raise ValueError("Missing successful recovery result")
            yield result.content
            await _wait(token, "next")
            yield f"missed:{token}"
            await _wait(token, "finish")
        case "recall_recovery":
            recovery = _previous(history, "recover")
            if recovery.result is None:
                raise ValueError("Missing recovery result")
            complete = f"{recovery.result.content}missed:{recovery.command.token}"
            count = sum(isinstance(message, ModelResponse) and message.text == complete for message in messages)
            yield f"{_remembered(history)}|{count}"
        case "cancel" | "fail":
            yield f"active:{token}"
            await _wait(token, "finish")
            if command.scenario == "fail":
                raise RuntimeError(f"scripted failure:{token}")
        case "recall_after_interruption":
            if any(turn.command.scenario in {"cancel", "fail"} for turn in history):
                raise ValueError("Interrupted turn found in saved history")
            yield _remembered(history)
        case _:
            raise ValueError(f"Unknown scenario: {command.scenario}")


async def _stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
    """Translate each scripted tool request or text chunk into a live model event."""
    async for part in _script(messages):
        if isinstance(part, ToolCallPart):
            call = DeltaToolCall(
                name=part.tool_name, json_args=part.args_as_json_str(), tool_call_id=part.tool_call_id
            )
            yield {0: call}
        else:
            yield part


async def _response(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Use the same script for standalone agent.run calls without a stream handler."""
    chunks: list[str] = []
    async for part in _script(messages):
        if isinstance(part, ToolCallPart):
            return ModelResponse(parts=[part])
        chunks.append(part)
    return ModelResponse(parts=[TextPart("".join(chunks))])


def scripted_model() -> FunctionModel:
    """Create the local model used for all Sprint 1 runs."""
    return FunctionModel(_response, stream_function=_stream, model_name="scripted-planning")
