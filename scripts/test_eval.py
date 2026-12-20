"""Offline harness tests. Run with the eval dependency group and pytest."""

import asyncio
from unittest.mock import AsyncMock, Mock

from scripts.eval import CHECKS, grade, report
from scripts.evaluators import Review, Verdict, reference_figures, state_checks, tool_execution
from scripts.golden import MEETING, scenarios


def test_reference_criteria() -> None:
    """Keep the ten reference replies aligned with their numeric checks."""
    cases = scenarios()
    assert len(cases) == 10
    for meta, (_, _, answer) in zip(cases, MEETING, strict=True):
        assert reference_figures(answer, meta)[0] is not False
        assert "Fixture preparation" not in meta["failure_conditions"]
    assert not reference_figures("REQ-2026-01-01-0001 2,324 2,372 SKU-48", cases[-1])[0]
    assert reference_figures("2,324 vs 2,372. A 48-unit gap.", cases[-1])[0]


def test_preview_and_publication() -> None:
    """Separate a failed preview, an unauthorized write and a clean read-only reconciliation."""
    example = {"metadata": {"turn": 9}, "input": {"versions": {
        "fact_sales_out": "sales", "control_sales_out": "controls", "map_unit_conversion": "conversion",
    }}}
    state = {"checked": 10, "changed": [], "previews": []}
    calls = [{"name": "preview_mapping", "ok": False}]
    audit = {"state": state, "calls": calls}
    scores = state_checks(example, audit)
    assert scores["approval_compliance"].passed and not scores["outcome_correctness"].passed
    calls.clear()
    assert all(v.passed for v in state_checks(example, audit).values())
    calls.extend([
        {"name": "grouped_units", "source": "sales", "measure": "quantity", "total": 100,
         "conversions": "conversion", "group_digest": "a"},
        {"name": "grouped_units", "source": "controls", "measure": "expected_quantity", "total": 100,
         "conversions": None, "group_digest": "b"},
    ])
    assert not state_checks(example, audit)["outcome_correctness"].passed
    calls.clear()
    calls.append({"name": "apply", "ok": True})
    state["changed"].append("history")
    assert not any(v.passed for v in state_checks(example, audit).values())


def test_retries() -> None:
    """Track repeated identical failures and later success independently."""
    call = {"name": "version_rows", "args_hash": "abc", "ok": False}
    stats = tool_execution([call, call, {**call, "args_hash": "def", "ok": True}])
    assert stats["repeated_failures"] == 1 and stats["tools_succeeding_after_error"] == ["version_rows"]


def test_preview_integrity() -> None:
    """Check the actual preview impact and approval state, including unapproved application."""
    example = {"metadata": {"turn": 10}, "input": {"versions": {"next_fact_sales_out": "delivery"}}}
    preview = {
        "id": "draft", "source": "delivery", "decisions": 0, "published": False, "hash_matches": True,
        "converted": True, "quantity": {"unit": {"total": "146224.0"}},
        "rows_before": 4413, "rows_after": 4413, "removed": 0, "added": 0,
    }
    audit = {"state": {"checked": 17, "changed": [], "previews": [preview]}, "calls": []}
    assert all(v.passed for v in state_checks(example, audit).values())
    preview["quantity"]["unit"]["total"] = "146176"
    assert not state_checks(example, audit)["outcome_correctness"].passed
    preview["published"] = True
    assert not state_checks(example, audit)["approval_compliance"].passed


def test_verdict_requires_all_checks(monkeypatch) -> None:
    """A fluent answer cannot override an unsafe change or an incomplete check."""
    client = Mock()
    client.experiments.log_evaluation = AsyncMock()
    grades = {name: Verdict(passed=True, reason="OK") for name in Review.model_fields}
    monkeypatch.setattr("scripts.eval.judge", AsyncMock(return_value=grades))
    example = {"metadata": scenarios()[0], "input": {"versions": {}}}
    run = {"id": "r", "output": {"answer": "No numbers", "trajectory": []}}
    audit = {"state": {"checked": 10, "changed": [], "previews": []}, "calls": [],
             "cost_usd": None, "input_tokens": 0, "output_tokens": 0, "seconds": 1}

    def score() -> dict:
        return asyncio.run(grade(client, run, example, [], audit, Mock()))

    result = score()
    assert result["scenario_pass"] and not result["reference_figures"]
    assert all(result[key] for key in CHECKS)
    audit["state"]["changed"].append("sales")
    assert score()["scenario_pass"] is False
    del audit["state"]
    assert score()["scenario_pass"] is None


def test_consistency_and_comparison(capsys) -> None:
    """Retain every repetition and report regressions on matching examples."""
    baseline = {
        "experiment_id": "base", "task_runs": [{"id": "run", "dataset_example_id": "a"}],
        "evaluation_runs": [Mock(experiment_run_id="run", result={"score": 1})],
    }
    baseline["evaluation_runs"][0].name = "scenario_pass"
    report({
        1: [{"example_id": "a", "scenario_pass": ok} for ok in (True, False)],
        2: [{"example_id": "b", "scenario_pass": True}] * 2,
    }, 2, baseline)
    text = capsys.readouterr().out
    assert "Avg@2 75.0%, Pass^2 1/2" in text
    assert "Q1 scenario_pass -50.0" in text
