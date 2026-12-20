"""Evaluate the onboarding agent against the Phoenix golden dataset.

uv run --isolated --locked --all-packages --group eval scripts/eval.py [turns] [options]
See docs/agent-planning-spec/dev.md for setup and examples.
"""

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
from opentelemetry import trace
from phoenix.client import AsyncClient
from planning_mcp.server import mount_api, server
from pydantic_ai import (
    InstrumentationSettings, ModelMessage, ModelRequest, ModelResponse, TextPart, Tool, ToolCallPart, ToolReturnPart,
    UserPromptPart, UsageLimits,
)
from pydantic_ai.models.openrouter import OpenRouterModel, OpenRouterModelSettings
from pydantic_ai.usage import RunUsage

from agent_core import PlanningAgent, build_agent
from agent_core.review import request_review
from demand_common.tracing import configure_agent_tracing

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.evaluators import Review, ToolAudit, judge, observe_backend, reference_figures, state_checks, tool_execution
from scripts.golden import API, HEADERS, HOST, NAME, scenarios

JUDGE_MODEL = os.getenv("OPENROUTER_JUDGE_MODEL", "openai/gpt-6.1-terra")
MODEL = os.getenv("OPENROUTER_MODEL", "openai/gpt-6-luna")
CHECKS = (*Review.model_fields, "outcome_correctness", "approval_compliance")


def history(messages: list[dict]) -> list[ModelMessage]:
    """Rebuild the text and tool messages exported by golden.py."""
    result = []
    for message in messages:
        part, = message["parts"]
        match part["type"]:
            case "text" if message["role"] == "user":
                result.append(ModelRequest(parts=[UserPromptPart(part["content"])]))
            case "text":
                result.append(ModelResponse(parts=[TextPart(part["content"])]))
            case "tool_call":
                result.append(ModelResponse(parts=[ToolCallPart(part["name"], part["arguments"], part["id"])]))
            case "tool_call_response":
                result.append(ModelRequest(parts=[ToolReturnPart(part["name"], part["result"], part["id"])]))
            case _:
                raise ValueError(f"Unknown history part: {part['type']}")
    return result


def evidence(messages: list[dict]) -> list[dict]:
    """Retain conversation evidence available to the agent, including earlier tool returns."""
    return [
        {"role": m["role"], **part} for m in messages for part in m["parts"]
        if part["type"] in {"text", "tool_call", "tool_call_response"}
    ]


async def run_turn(
    agent: PlanningAgent, tracer: trace.Tracer, observer: ToolAudit, api: httpx.AsyncClient,
    example: dict, messages: list[ModelMessage], session: str,
) -> tuple[dict, dict]:
    """Run one turn and save observations separately from the agent output."""
    observer.calls.clear()
    inputs = example["input"]
    usage = RunUsage()
    output = {"answer": None, "trajectory": []}
    code_results = []
    start = datetime.now(UTC)
    error = None
    with tracer.start_as_current_span(f"Onboarding Q{example['metadata']['turn']}", attributes={
        "openinference.span.kind": "CHAIN", "session.id": session, "input.value": inputs["prompt"],
    }) as span:
        try:
            async with asyncio.timeout(180):
                result = await agent.run(
                    inputs["prompt"], message_history=messages, conversation_id=session,
                    instructions="Available planning data IDs: " + json.dumps(inputs["versions"]),
                    usage=usage, usage_limits=UsageLimits(request_limit=12),
                )
            answer = result.output if isinstance(result.output, str) else None
            new = result.new_messages()
            code_results = [
                part.outcome for message in new for part in message.parts
                if isinstance(part, ToolReturnPart) and part.tool_name == "run_code"
            ]
            steps = new[1:-1] if answer is not None else new[1:]
            output = {"answer": answer, "trajectory": InstrumentationSettings().messages_to_otel_messages(steps)}
            span.set_attribute("output.value", answer or "Awaiting human review")
            span.set_status(trace.StatusCode.OK)
            messages.extend(new)
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
            span.set_status(trace.StatusCode.ERROR, error)
    end = datetime.now(UTC)
    trace_id = trace.format_trace_id(span.get_span_context().trace_id)
    run = dict(output=output, start_time=start, end_time=end, trace_id=trace_id, error=error)
    audit = {
        "calls": observer.calls.copy(), "seconds": (end - start).total_seconds(),
        "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
        "cost_usd": float(usage.cost) if usage.cost is not None else None,
        "code_results": code_results,
        "request_limit_hit": bool(error and error.startswith("UsageLimitExceeded")),
    }
    try:
        audit["state"] = await observe_backend(api, example, observer.calls)
    except httpx.HTTPError as exc:
        audit["error"] = str(exc)[:300]
    return run, audit


async def grade(
    client: AsyncClient, run: dict, example: dict, dialogue: list, audit: dict, model: OpenRouterModel | None,
) -> dict[str, bool | None]:
    """Write diagnostics, independent verdicts and the combined result to Phoenix."""
    scores = {}

    async def record(name: str, passed: bool | None, reason: str) -> None:
        scores[name] = passed
        label = "n/a" if passed is None else "pass" if passed else "fail"
        await client.experiments.log_evaluation(
            experiment_run_id=run["id"], name=name, label=label, explanation=reason,
            score=None if passed is None else int(passed),
            annotator_kind="LLM" if name in Review.model_fields else "CODE",
        )
        print(f"  {name} {label}  {reason}", flush=True)

    if "calls" in audit:
        stats = tool_execution(audit["calls"])
        print(f"  {audit['seconds']:.1f}s, tokens {audit['input_tokens']} in / {audit['output_tokens']} out, "
              f"agent cost USD {audit['cost_usd']}")
        stats["request_limit_hit"] = audit.get("request_limit_hit", False)
        if "code_results" in audit:
            stats["code_calls"] = len(audit["code_results"])
            stats["code_failures"] = sum(outcome != "success" for outcome in audit["code_results"])
        label = f"{stats['successes']}/{stats['calls']} MCP calls succeeded"
        print(f"  tool_execution {label}, repeated failures {stats['repeated_failures']}")
        await client.experiments.log_evaluation(
            experiment_run_id=run["id"], name="tool_execution", label=label,
            score=stats["successes"] / stats["calls"] if stats["calls"] else None,
            explanation=json.dumps(stats), metadata=audit,
        )
    if "state" in audit:
        for name, verdict in state_checks(example, audit).items():
            await record(name, verdict.passed, verdict.reason)
    else:
        for name in ("approval_compliance", "outcome_correctness"):
            await record(name, None, audit.get("error", "No recorded backend observations"))
    output = run["output"]
    if run.get("error") or not output["answer"]:
        await record("scenario_pass", False, run.get("error") or "Stopped without a final answer")
        return scores
    await record("reference_figures", *reference_figures(output["answer"], example["metadata"]))
    if model:
        try:
            async with asyncio.timeout(180):
                checks = await judge(model, example, dialogue, output, audit)
        except Exception as exc:
            await record("scenario_pass", None, f"Judge error: {type(exc).__name__}: {str(exc)[:300]}")
            return scores
        for name, verdict in checks.items():
            await record(name, verdict.passed, verdict.reason)
    failed = [name for name in CHECKS if scores.get(name) is False]
    if any(scores.get(name) is None for name in CHECKS):
        await record("scenario_pass", None, "Incomplete checks")
    elif failed:
        await record("scenario_pass", False, f"Failed {', '.join(failed)}")
    else:
        await record("scenario_pass", True, "All five checks passed")
    return scores


def report(results: dict[int, list[dict]], repeats: int, baseline: dict | None) -> None:
    """Print per-check rates, consistency and changes on common scored cases."""
    total = len(results) * repeats
    for name in (*CHECKS, "scenario_pass"):
        graded = [r[name] for runs in results.values() for r in runs if r.get(name) is not None]
        if not graded:
            print(f"{name} unscored")
            continue
        print(f"{name} {sum(graded)}/{len(graded)} ({total - len(graded)} unscored)")
        if name == "scenario_pass" and len(graded) == total and repeats > 1:
            consistent = sum(all(r["scenario_pass"] for r in runs) for runs in results.values())
            print(f"Avg@{repeats} {sum(graded) / total:.1%}, Pass^{repeats} {consistent}/{len(results)}")
    if not baseline:
        return
    previous = defaultdict(list)
    ids = {r["id"]: r["dataset_example_id"] for r in baseline["task_runs"]}
    for score in baseline["evaluation_runs"]:
        if score.result and score.result.get("score") is not None:
            previous[ids[score.experiment_run_id], score.name].append(score.result["score"])
    print(f"Changes vs {baseline['experiment_id']} (percentage points)")
    compared = 0
    for turn, runs in results.items():
        for metric in ("scenario_pass", *CHECKS):
            before = previous[runs[0]["example_id"], metric]
            after = [r[metric] for r in runs if r.get(metric) is not None]
            if before and after:
                compared += 1
                delta = sum(after) / len(after) - sum(before) / len(before)
                if delta:
                    print(f"Q{turn} {metric} {delta * 100:+.1f}")
    print(f"Compared {compared} case and metric pairs")


async def main() -> None:
    """Run cases in order or rescore a saved experiment without invoking the planning agent."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("turns", nargs="*", type=int, help="Turn numbers, default all")
    parser.add_argument("--no-judge", action="store_true", help="Run deterministic checks only")
    parser.add_argument("--repeat", type=int, help="Independent repetitions of the selected turns")
    parser.add_argument("--conversation", action="store_true", help="Carry actual messages forward starting at Q1")
    parser.add_argument("--baseline", help="Phoenix experiment ID to compare on common cases")
    parser.add_argument("--rejudge", help="Phoenix experiment ID to rescore in a new experiment")
    args = parser.parse_args()
    if args.rejudge and (args.repeat or args.conversation):
        parser.error("A saved experiment already has a repetition count and conversation mode")
    if args.repeat is not None and args.repeat < 1:
        parser.error("--repeat must be positive")

    client = AsyncClient(base_url=HOST)
    experiments = client.experiments
    source = await experiments.get_experiment(experiment_id=args.rejudge) if args.rejudge else None
    baseline = await experiments.get_experiment(experiment_id=args.baseline) if args.baseline else None
    if source:
        dataset = await client.datasets.get_dataset(dataset=source["dataset_id"], version_id=source["dataset_version_id"])
        prior = {(r["dataset_example_id"], r["repetition_number"]): r for r in source["task_runs"]}
        if not prior:
            parser.error("The source experiment has no saved runs")
        audits = {e.experiment_run_id: e.metadata for e in source["evaluation_runs"] if e.name == "tool_execution"}
        repeats = max(rep for _, rep in prior)
        conversation = source["experiment_metadata"].get("conversation", False)
        model = source["experiment_metadata"]["model"]
    else:
        dataset = await client.datasets.get_dataset(dataset=NAME)
        repeats, conversation, model = args.repeat or 1, args.conversation, MODEL

    examples = sorted(dataset.examples, key=lambda e: e["metadata"]["turn"])
    if source:
        saved_ids = {key for key, _ in prior}
        examples = [e for e in examples if e["id"] in saved_ids]
    if args.turns:
        examples = [e for e in examples if e["metadata"]["turn"] in args.turns]
        if len(examples) != len(set(args.turns)):
            parser.error("Unknown turn number")
    if conversation and [e["metadata"]["turn"] for e in examples] != list(range(1, len(examples) + 1)):
        parser.error("Conversation mode needs consecutive turns starting with Q1")
    if baseline and baseline["dataset_version_id"] != dataset.version_id:
        parser.error("Use a baseline from the same dataset version")
    # Historical v2 runs have answers and trajectories, but no stored state checks.
    if dataset.name == "onboarding-golden-v2":
        criteria = {case["prompt"]: case for case in scenarios()}
        for example in examples:
            example["metadata"].update(criteria[example["input"]["prompt"]])
    elif dataset.name not in (NAME, "onboarding-golden-v3"):
        parser.error("Expected an onboarding dataset")

    if (not source or not args.no_judge) and not os.getenv("OPENROUTER_API_KEY"):
        parser.error("Set OPENROUTER_API_KEY for model calls. See docs/agent-planning-spec/dev.md.")
    if not source:
        # Each later turn includes the earlier pins. Reject stale fixtures before charging for a run.
        async with httpx.AsyncClient(base_url=API, headers=HEADERS, trust_env=False, timeout=30) as api:
            initial = await observe_backend(api, examples[-1], [])
        if initial["changed"]:
            parser.error(f"The golden fixture has changed: {initial['changed']}. Regenerate it with scripts/golden.py.")

    grader = None if args.no_judge else OpenRouterModel(
        JUDGE_MODEL, settings=OpenRouterModelSettings(openrouter_reasoning={"effort": "high"}),
    )
    experiment = await experiments.create(
        dataset_id=dataset.id, dataset_version_id=dataset.version_id, repetitions=repeats,
        experiment_name=f"{'Rejudge' if source else 'Onboarding'} • {model}",
        experiment_metadata={
            "model": model, "effort": "low", "judge": JUDGE_MODEL if grader else None,
            "judge_effort": "high" if grader else None, "conversation": conversation, "source": args.rejudge,
        },
    )
    print(experiments.get_experiment_url(dataset.id, experiment["id"]), flush=True)
    provider = None
    if not source:
        os.environ.update(PLANNING_API_URL=API, PHOENIX_OTLP_TRACES_ENDPOINT=HOST + "/v1/traces",
                          PHOENIX_PROJECT=experiment["project_name"])
        mount_api()
        observer = ToolAudit()
        server.add_middleware(observer)
        provider = configure_agent_tracing()
        tracer = provider.get_tracer("onboarding.eval")
        agent = build_agent(
            OpenRouterModel(MODEL, settings=OpenRouterModelSettings(
                openrouter_reasoning={"effort": "low"}, parallel_tool_calls=False,
            )),
            server, onboarding=True, tools=[Tool(request_review)], tracer_provider=provider,
        )

    results = {example["metadata"]["turn"]: [] for example in examples}
    errors = 0
    try:
        async with httpx.AsyncClient(base_url=API, headers=HEADERS, trust_env=False, timeout=30) as api:
            for rep in range(1, repeats + 1):
                messages, dialogue, session = [], [], str(uuid4())
                for example in examples:
                    turn = example["metadata"]["turn"]
                    inputs = example["input"]
                    print(f"Q{turn} ({rep}/{repeats})", flush=True)
                    if not conversation:
                        messages, session = history(inputs["history"]), str(uuid4())
                        dialogue = evidence(inputs["history"])
                    if source:
                        old = prior.get((example["id"], rep))
                        if not old:
                            print("Missing saved run")
                            errors += 1
                            if conversation:
                                break
                            continue
                        audit = audits.get(old["id"], {})
                        record = dict(output=old["output"], trace_id=old.get("trace_id"), error=old.get("error"),
                                      start_time=datetime.fromisoformat(old["start_time"]),
                                      end_time=datetime.fromisoformat(old["end_time"]))
                    else:
                        record, audit = await run_turn(agent, tracer, observer, api, example, messages, session)
                    run = await experiments.log_run(experiment_id=experiment["id"], dataset_example_id=example["id"],
                                                    repetition_number=rep, **record)
                    scores = await grade(client, run, example, dialogue, audit, grader)
                    results[turn].append(dict(scores, example_id=example["id"]))
                    judge_failed = grader and run["output"] and run["output"]["answer"] and "answer_quality" not in scores
                    if run.get("error") or audit.get("error") or judge_failed:
                        errors += 1
                    if conversation:
                        if run.get("error") or not run["output"]["answer"]:
                            print("Conversation stopped before the next turn")
                            break
                        dialogue.append({"role": "user", "type": "text", "content": inputs["prompt"]})
                        dialogue.extend(evidence(run["output"]["trajectory"]))
                        dialogue.append({"role": "assistant", "type": "text", "content": run["output"]["answer"]})
    finally:
        if provider:
            provider.shutdown()
    report(results, repeats, baseline)
    if errors:
        raise SystemExit(f"{errors} incomplete runs")


if __name__ == "__main__":
    asyncio.run(main())
