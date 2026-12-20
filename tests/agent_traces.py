"""Check the traces exported by the live agent and its services."""

import json
import time
from collections.abc import Callable, Iterable

import httpx

from tests.agent_http import Json


def eventually[T](read: Callable[[], T], accept: Callable[[T], bool], timeout: float, context: str) -> T:
    """Allow bounded time for asynchronous telemetry export."""
    deadline = time.monotonic() + timeout
    while True:
        result = read()
        if accept(result):
            return result
        assert time.monotonic() < deadline, f"{context}; last observation: {str(result)[:2000]}"
        time.sleep(0.25)


def attribute_contains(span: Json, prefixes: tuple[str, ...], *values: str) -> bool:
    """Check selected OpenInference attributes without matching unrelated fields."""
    attributes = {key: value for key, value in span["attributes"].items() if key.startswith(prefixes)}
    return all(value in json.dumps(attributes, ensure_ascii=False) for value in values)


def run_id(root: Json) -> str:
    """Read the stable run ID carried by the Phoenix root span."""
    return root["attributes"]["metadata.run_id"]


class Traces:
    """Query exported telemetry from Phoenix and Jaeger, independent of Agent API."""

    def __init__(self, phoenix: httpx.Client, jaeger: httpx.Client, project: str, timeout: float) -> None:
        self.phoenix = phoenix
        self.jaeger = jaeger
        self.project = project
        self.timeout = timeout

    def spans(self, **filters: str | list[str]) -> list[Json]:
        """Fetch spans using Phoenix's project REST API."""
        params = {"limit": 500, **filters}
        response = self.phoenix.get(f"/v1/projects/{self.project}/spans", params=params)
        if response.status_code == 404:
            return []
        body = response.raise_for_status().json()
        assert not body["next_cursor"], "Unexpected number of spans in the isolated suite"
        return body["data"]

    def roots(self, conversation: str) -> list[Json]:
        """Find open-inference AGENT roots in this Phoenix session."""
        return [
            span for span in self.spans(span_kind="AGENT")
            if span["parent_id"] is None and span["attributes"].get("session.id") == conversation
        ]

    def wait_roots(self, conversation: str, runs: Iterable[str]) -> list[Json]:
        """Wait for every specified run to arrive in its conversation's session."""
        expected = set(runs)
        return eventually(
            lambda: self.roots(conversation),
            lambda roots: expected <= {run_id(root) for root in roots},
            self.timeout,
            f"Phoenix session {conversation} is missing roots for {expected}",
        )

    def children(self, root: Json, kinds: set[str]) -> list[Json]:
        """Get spans in the same trace and verify requested kinds link to its root."""
        trace_id = root["context"]["trace_id"]
        spans = eventually(
            lambda: self.spans(trace_id=trace_id),
            lambda spans: kinds <= {span["span_kind"] for span in spans},
            self.timeout,
            f"Phoenix trace {trace_id} is missing span kinds {kinds}",
        )
        by_id = {span["context"]["span_id"]: span for span in spans}
        root_id = root["context"]["span_id"]
        children = [span for span in spans if span["span_kind"] in kinds]
        for span in children:
            parent = span["parent_id"]
            seen = set()
            while parent != root_id:
                assert parent in by_id and parent not in seen, f"Span is detached from agent root: {span}"
                seen.add(parent)
                parent = by_id[parent]["parent_id"]
        return children

    def check_activity(self) -> None:
        """Require operational traces in Jaeger without requiring cross-service linkage."""
        def query() -> list[Json]:
            response = self.jaeger.get("/api/traces", params={"service": "agent-api", "limit": 10})
            return response.raise_for_status().json()["data"] or []

        eventually(query, lambda traces: any(trace["spans"] for trace in traces), self.timeout, "No Jaeger API spans")
