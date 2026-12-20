"""Client for the Agent API and its persistent server-sent event stream."""

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx

type Json = dict[str, Any]


@dataclass(frozen=True)
class Event:
    """One complete SSE frame with its persistent stream offset."""

    offset: int
    kind: str
    data: Json


def read_events(lines: Iterator[str], after: int, deadline: float) -> Iterator[Event]:
    """Decode SSE frames and reject offset gaps, including on reconnection."""
    fields: dict[str, str] = {}
    data: list[str] = []
    for line in lines:
        assert time.monotonic() < deadline, "SSE stream did not advance or close before the deadline"
        if not line:
            if data:
                offset = int(fields["id"])
                assert offset == after + 1, f"Expected stream offset {after + 1}; received {offset}"
                after = offset
                yield Event(offset, fields["event"], json.loads("\n".join(data)))
            fields.clear()
            data.clear()
        elif not line.startswith(":"):
            name, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if name == "data":
                data.append(value)
            else:
                fields[name] = value
    assert not data, "SSE connection closed with an incomplete event"


def through_text(events: Iterator[Event], text: str) -> list[Event]:
    """Read through the first text delta that completes the expected text."""
    received: list[Event] = []
    streamed = ""
    for event in events:
        received.append(event)
        if event.kind == "text_delta":
            streamed += event.data["text"]
            if text in streamed:
                return received
    raise AssertionError(f"SSE stream closed before {text!r}; received {received!r}")


class AgentHttp:
    """Use only public Agent API routes for user and reviewer actions."""

    def __init__(self, client: httpx.Client, timeout: float) -> None:
        self.client = client
        self.timeout = timeout

    def request(self, method: str, path: str, status: int, body: Json | None = None) -> Json:
        """Read a JSON response and report unexpected HTTP status with context."""
        response = self.client.request(method, path, json=body)
        assert response.status_code == status, (
            f"{method} {path}: expected HTTP {status}; got {response.status_code}: {response.text[:1500]}"
        )
        return response.json()

    def conversation(self) -> str:
        """Create a conversation with no existing messages."""
        return self.request("POST", "/v1/conversations", 201, {})["conversation_id"]

    def start(self, conversation: str, scenario: str, token: str | None = None, **fields: Any) -> str:
        """Send a scripted user message and check the assigned conversation."""
        message = json.dumps({"scenario": scenario, "token": token or uuid4().hex, **fields})
        body = {"request_id": uuid4().hex, "message": message}
        run = self.request("POST", f"/v1/conversations/{conversation}/runs", 202, body)
        assert run["conversation_id"] == conversation, run
        return run["run_id"]

    def run(self, run_id: str) -> Json:
        """Retrieve the run without depending on an SSE connection."""
        run = self.request("GET", f"/v1/runs/{run_id}", 200)
        assert run["run_id"] == run_id, run
        return run

    def outcome(self, conversation: str, run_id: str, status: str, output: str | None = None) -> Json:
        """Wait for the specified terminal status and check the saved result."""
        deadline = time.monotonic() + self.timeout
        while True:
            run = self.run(run_id)
            assert run["conversation_id"] == conversation, run
            if run["status"] == status:
                assert run["output"] == output, run
                return run
            assert run["status"] in {"queued", "running"}, run
            assert time.monotonic() < deadline, f"Run {run_id} did not reach {status}: {run}"
            time.sleep(0.2)

    def pending(self, conversation: str) -> Json:
        """Read the single pending dummy-tool request."""
        return self.request("GET", f"/v1/conversations/{conversation}/pending-approval", 200)

    def decide(self, conversation: str, tool_call_id: str, decision: str) -> str:
        """Approve or reject the identified tool call and return the new run."""
        body = {"request_id": uuid4().hex, "tool_call_id": tool_call_id, "decision": decision}
        run = self.request("POST", f"/v1/conversations/{conversation}/decisions", 202, body)
        assert run["conversation_id"] == conversation, run
        return run["run_id"]

    def cancel(self, run_id: str) -> None:
        """Request cancellation of an active run."""
        self.request("POST", f"/v1/runs/{run_id}/cancel", 202, {})

    @contextmanager
    def events(self, run_id: str, after: int = -1) -> Iterator[Iterator[Event]]:
        """Connect to a stream and close the HTTP response when the caller exits."""
        path = f"/v1/runs/{run_id}/events"
        deadline = time.monotonic() + self.timeout
        try:
            with self.client.stream("GET", path, params={"after_offset": after}) as response:
                response.raise_for_status()
                assert response.headers["Content-Type"].split(";")[0] == "text/event-stream"
                yield read_events(response.iter_lines(), after, deadline)
        except httpx.TimeoutException as error:
            raise AssertionError(f"Run {run_id} SSE timed out after offset {after}") from error
