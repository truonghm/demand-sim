"""Workflows A through D against the Compose Agent API and worker."""

from collections.abc import Iterator
from dataclasses import dataclass
from uuid import uuid4

import pytest

from tests.agent_http import AgentHttp, through_text
from tests.agent_stack import CLEAN_BASELINE, AgentStack
from tests.agent_traces import Traces, attribute_contains, run_id
from tests.fixtures_data import csv_rows

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Environment:
    """Run-scoped services, accepted fixture versions and telemetry clients."""

    api: AgentHttp
    stack: AgentStack
    versions: dict[str, str]
    traces: Traces


@pytest.fixture(scope="module")
def agent_environment(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Environment]:
    """Create fresh data and one unique, disposable Compose stack for A through D."""
    controls = tmp_path_factory.mktemp("sprint1-controls")
    stack = AgentStack(controls)
    with stack.running():
        versions = stack.seed()
        with stack.http("agent-api", 8001) as agent, stack.http("phoenix", 6006) as phoenix:
            with stack.http("jaeger", 16686) as jaeger:
                traces = Traces(phoenix, jaeger, "demand-planning", stack.timeout)
                yield Environment(AgentHttp(agent, stack.timeout), stack, versions, traces)


def remember(api: AgentHttp, conversation: str) -> tuple[str, str]:
    """Save an unpredictable value in one successful turn."""
    value = f"remember-{uuid4().hex}"
    run = api.start(conversation, "remember", value=value)
    api.outcome(conversation, run, "succeeded", value)
    return value, run


def test_a_inspect_client_data(agent_environment: Environment) -> None:
    """Observe live tool events and text, then recall a value through saved history."""
    api, stack, traces = agent_environment.api, agent_environment.stack, agent_environment.traces
    version = agent_environment.versions["dim_product"]
    product = "SKU-001"
    name = next(
        row["product_name"]
        for row in csv_rows(CLEAN_BASELINE / "dim_product.csv")
        if row["product_id"] == product
    )
    final_text = f"{name} (inspected)"
    token = uuid4().hex
    conversation = api.conversation()
    inspected = api.start(conversation, "inspect", token, version_id=version, product_id=product)
    with api.events(inspected) as events:
        before_release = through_text(events, name)
        call, = [event for event in before_release if event.kind == "tool_call"]
        result, = [event for event in before_release if event.kind == "tool_result"]
        assert call.data["tool_call_id"] == result.data["tool_call_id"]
        assert call.data["arguments"]["version_id"] == version
        assert call.data["arguments"]["product_id"] == product
        row, = [row for row in result.data["result"]["rows"] if row["product_id"] == product]
        assert row["product_name"] == name
        assert api.run(inspected)["status"] == "running"
        stack.release(token, "finish")
        through_text(events, " (inspected)")
        list(events)
    api.outcome(conversation, inspected, "succeeded", final_text)

    recalled = api.start(conversation, "recall_inspection")
    assert recalled != inspected
    api.outcome(conversation, recalled, "succeeded", name)

    roots = traces.wait_roots(conversation, [inspected, recalled])
    assert len(roots) == 2
    assert len({root["context"]["trace_id"] for root in roots}) == 2
    by_run = {run_id(root): root for root in roots}
    root = by_run[inspected]
    assert attribute_contains(root, ("input.value",), token, product, version)
    assert attribute_contains(root, ("output.value",), final_text)
    spans = traces.children(root, {"TOOL", "LLM"})
    tool, = [span for span in spans if span["span_kind"] == "TOOL"]
    models = [span for span in spans if span["span_kind"] == "LLM"]
    assert attribute_contains(tool, ("tool.parameters", "input.value"), version, product)
    assert attribute_contains(tool, ("output.value",), product, name)
    assert any(attribute_contains(span, ("llm.input_messages", "input.value"), name) for span in models)
    assert any(attribute_contains(span, ("llm.output_messages", "output.value"), final_text) for span in models)
    follow_up = by_run[recalled]
    assert attribute_contains(follow_up, ("input.value",), "recall_inspection")
    assert attribute_contains(follow_up, ("output.value",), name)
    follow_up_models = traces.children(follow_up, {"LLM"})
    assert any(attribute_contains(span, ("llm.input_messages", "input.value"), name) for span in follow_up_models)
    traces.check_activity()


def test_b_request_human_approval(agent_environment: Environment) -> None:
    """Keep a pending call through worker restart and execute only the approved action."""
    api, stack = agent_environment.api, agent_environment.stack
    conversation = api.conversation()
    value, original = remember(api, conversation)
    runs = {original}
    calls = set()
    for decision, expected in (("approve", "approved"), ("reject", "rejected")):
        token = uuid4().hex
        requested = api.start(conversation, "approval", token)
        with api.events(requested) as events:
            assert list(events), f"Approval request run {requested} produced no events"
        api.outcome(conversation, requested, "awaiting_approval")
        pending = api.pending(conversation)
        call = pending["tool_call_id"]
        assert call not in calls
        calls.add(call)
        assert pending["run_id"] == requested
        assert pending["arguments"] == {"token": token}
        assert stack.executions(token, "approval") == []

        if decision == "approve":
            stack.restart_worker()
            assert api.pending(conversation) == pending

        reviewed = api.decide(conversation, call, decision)
        assert requested not in runs and reviewed not in runs | {requested}
        runs.update({requested, reviewed})
        with api.events(reviewed) as events:
            observed = list(events)
            assert observed, f"Decision run {reviewed} produced no events"
            if decision == "approve":
                assert any(event.kind == "tool_result" and event.data["tool_call_id"] == call for event in observed)
        api.outcome(conversation, reviewed, "succeeded", f"{expected}:{value}")
        evidence = [entry["token"] for entry in stack.executions(token, "approval")]
        assert evidence == ([token] if decision == "approve" else []), evidence


def test_c_recover_interrupted_execution(agent_environment: Environment) -> None:
    """Resume the original stream and verify the restarted workflow does not repeat a tool."""
    api, stack, traces = agent_environment.api, agent_environment.stack, agent_environment.traces
    conversation = api.conversation()
    value, original = remember(api, conversation)
    token = uuid4().hex
    recovered = api.start(conversation, "recover", token)
    first, missed = f"recover:{token}", f"missed:{token}"
    with api.events(recovered) as events:
        offset = through_text(events, first)[-1].offset
    assert api.run(recovered)["status"] == "running"

    stack.release(token, "next")
    with api.events(recovered, after=offset) as probe:
        missed_offset = through_text(probe, missed)[-1].offset
    assert api.run(recovered)["status"] == "running"
    assert [entry["token"] for entry in stack.executions(token, "recover")] == [token]
    stack.restart_worker(crash=True)

    with api.events(recovered, after=offset) as events:
        replayed = through_text(events, missed)
        assert replayed[-1].offset == missed_offset
        stack.release(token, "finish")
        list(events)
    api.outcome(conversation, recovered, "succeeded", first + missed)
    assert [entry["token"] for entry in stack.executions(token, "recover")] == [token]

    roots = traces.wait_roots(conversation, [original, recovered])
    assert {run_id(root) for root in roots} == {original, recovered}
    before_reconnect = {root["context"]["trace_id"] for root in roots}
    with api.events(recovered, after=offset) as events:
        assert through_text(events, missed)[-1].offset == missed_offset
        list(events)
    checked = api.start(conversation, "recall_recovery")
    assert checked not in {original, recovered}
    api.outcome(conversation, checked, "succeeded", f"{value}|1")
    roots = traces.wait_roots(conversation, [checked])
    assert {run_id(root) for root in roots} == {original, recovered, checked}
    assert {root["context"]["trace_id"] for root in roots if run_id(root) != checked} == before_reconnect


def test_d_cancel_or_fail_a_run(agent_environment: Environment) -> None:
    """Close both unsuccessful streams and continue from the last saved state."""
    api, stack, traces = agent_environment.api, agent_environment.stack, agent_environment.traces
    conversation = api.conversation()
    value, _ = remember(api, conversation)
    stopped = {}
    for scenario, status in (("cancel", "cancelled"), ("fail", "failed")):
        token = uuid4().hex
        run = api.start(conversation, scenario, token)
        with api.events(run) as events:
            through_text(events, f"active:{token}")
            assert api.run(run)["status"] == "running"
            if scenario == "cancel":
                api.cancel(run)
            stack.release(token, "finish")
            list(events)
        api.outcome(conversation, run, status)
        stopped[run] = (token, status)
        recalled = api.start(conversation, "recall_after_interruption")
        api.outcome(conversation, recalled, "succeeded", value)

    roots = traces.wait_roots(conversation, stopped)
    for run, (token, status) in stopped.items():
        root, = [root for root in roots if run_id(root) == run]
        assert attribute_contains(root, ("input.value",), token)
        spans = traces.children(root, {"LLM"})
        assert any(
            attribute_contains(span, ("llm.output_messages", "output.value"), f"active:{token}")
            for span in spans
        ), f"Phoenix did not record model output before run {run} {status}"
        if status == "failed":
            failure = f"scripted failure:{token}"
            assert any(
                span["status_code"] == "ERROR" and failure in str((span["status_message"], span["events"]))
                for span in [root, *spans]
            ), f"Phoenix did not record {failure!r}"
