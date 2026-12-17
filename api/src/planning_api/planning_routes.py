"""Typed HTTP routes for synchronous and queued planning operations."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Body, Header, Response
from pydantic import BaseModel, Field, ValidationError
from typing_extensions import TypedDict

from forecasting import AllocationSettings, EvaluationSettings, EventSettings, ForecastSettings, GrainSettings
from simulation import DistributorSettings, SimulationSettings

from . import jobs
from .changes import ProfileRef, profile_revision
from .compute import SETTINGS, EstimateSettings, ReviewSettings, calculate, check_inputs, publish_result
from .result_models import ComparisonResult, JobResult, ManifestResult
from .storage import Document, Problem, Value, checked, mapping
from .transport import RequestModel, Result, Scope, envelope, router


class CalculationRequest[T: BaseModel](RequestModel):
    """Pin selected immutable inputs and type each operation's settings."""

    inputs: dict[str, str]
    settings: T | Document = Field(default_factory=dict)
    profile: ProfileRef | None = None


class JobSubmission(RequestModel):
    """Describe a persisted job and its result location."""

    job_id: str
    status: str
    results_url: str


class Comparison(RequestModel):
    """Select two successful simulations to compare."""

    baseline_run_id: UUID
    candidate_run_id: UUID


class ComparisonRequest(RequestModel):
    """Read two published scenarios and compare their manifests."""

    inputs: dict[str, str] = Field(default_factory=dict)
    settings: Comparison


class ComparisonWindow(RequestModel):
    """Set the same inclusive observation window for all grains."""

    start_date: date
    end_date: date


class GrainComparison(RequestModel):
    """Analyze a list of candidate grains on shared observations."""

    inputs: dict[str, str]
    candidate_grains: list[GrainSettings] = Field(min_length=1)
    window: ComparisonWindow


class CoverageRequest(RequestModel):
    """Select a grain and observation window for coverage."""

    inputs: dict[str, str]
    grain: GrainSettings
    start_date: date
    end_date: date


def _resolve[T: BaseModel](kind: str, body: CalculationRequest[T], store: Scope) -> Document:
    supplied = (
        body.settings.model_dump(exclude_unset=True, mode="json")
        if isinstance(body.settings, BaseModel)
        else body.settings
    )
    defaults = {}
    if body.profile:
        saved = profile_revision(store, body.profile.profile_id, body.profile.revision)
        defaults = mapping(mapping(mapping(saved["settings"]).get("planning", {})).get(kind, {}))
    try:
        settings = SETTINGS[kind].model_validate({**defaults, **supplied}).model_dump(mode="json")
    except ValidationError as error:
        raise Problem(422, "invalid_settings", str(error), "settings") from error
    if body.profile:
        settings["profile"] = body.profile.model_dump()
    if (
        settings.get("missing_policy") == "zero"
        or settings.get("negative_policy") == "clip"
        or (settings.get("customer_weight") == "equal")
    ):
        if store.reviewer_role != "meaning":
            raise Problem(
                403, "planning_policy_approval", "Imputation, clipping or equal shares require planner confirmation."
            )
        settings["policy_approved"] = True
        settings["policy_reviewer"] = store.reviewer_id
    return settings


def _run[T: BaseModel](kind: str, body: CalculationRequest[T], store: Scope) -> Result:
    settings = _resolve(kind, body, store)
    check_inputs(store, kind, body.inputs, settings)
    try:
        result = calculate(kind, store.frames(body.inputs), settings)
    except (ValueError, KeyError) as error:
        raise Problem(422, "calculation_input", str(error)) from error
    identity = str(uuid4())
    return envelope(publish_result(store, identity, kind, result, body.inputs, settings), identity)


def _submit[T: BaseModel](
    kind: str,
    body: CalculationRequest[T],
    store: Scope,
    response: Response,
    idempotency_key: str | None,
) -> JobSubmission:
    settings = _resolve(kind, body, store)
    check_inputs(store, kind, body.inputs, settings)
    submission = jobs.submit(store, kind, body.inputs, settings, idempotency_key)
    response.headers["Location"] = f"/v1/jobs/{submission['job_id']}"
    return JobSubmission.model_validate(submission)


@router.post("/profiles/coverage")
def coverage(body: CoverageRequest, store: Scope) -> Result:
    """Report observed, zero and missing periods for the selected grain."""
    check_inputs(store, "aggregate", body.inputs)
    frames = store.frames(body.inputs)
    settings = {**body.grain.model_dump(mode="json"), "start_date": body.start_date, "end_date": body.end_date}
    try:
        result = calculate("aggregate", frames, settings)
    except (ValueError, KeyError) as error:
        raise Problem(422, "calculation_input", str(error)) from error
    return envelope(result.diagnostics)


@router.post("/grains/analyze")
def analyze(body: GrainComparison, store: Scope) -> Result:
    """Report coverage and volume for comparable candidate grains."""
    check_inputs(store, "aggregate", body.inputs)
    frames = store.frames(body.inputs)
    results = []
    for candidate in body.candidate_grains:
        try:
            result = calculate("aggregate", frames, {**candidate.model_dump(mode="json"), **body.window.model_dump()})
        except (ValueError, KeyError) as error:
            raise Problem(422, "calculation_input", str(error)) from error
        results.append({"group_by": candidate.group_by, **result.diagnostics})
    return envelope({"grains": results})


@router.post("/grains/aggregate", response_model=ManifestResult)
def aggregate(body: CalculationRequest[GrainSettings], store: Scope) -> Result:
    """Publish covered demand aggregated to a selected grain."""
    return _run("aggregate", body, store)


@router.post("/demand/adjust", response_model=ManifestResult)
def adjust(body: CalculationRequest[EventSettings], store: Scope) -> Result:
    """Calculate demand after approved event adjustment."""
    return _run("adjust", body, store)


@router.post("/demand/disaggregate", response_model=ManifestResult)
def allocate(body: CalculationRequest[AllocationSettings], store: Scope) -> Result:
    """Publish daily allocation with parent conservation diagnostics."""
    return _run("disaggregate", body, store)


@router.post("/allocations/estimate", response_model=ManifestResult)
def estimate(body: CalculationRequest[EstimateSettings], store: Scope) -> Result:
    """Estimate shares from positive observed distributor sales."""
    return _run("estimate", body, store)


@router.post("/replenishments/calculate", response_model=ManifestResult)
def replenish(body: CalculationRequest[ReviewSettings], store: Scope) -> Result:
    """Calculate order decisions and quantities."""
    return _run("replenishment", body, store)


@router.post("/distributors/project", response_model=ManifestResult)
def project(body: CalculationRequest[DistributorSettings], store: Scope) -> Result:
    """Publish distributor opening, closing and request quantities."""
    return _run("distributor", body, store)


@router.post("/forecasts", status_code=202)
def queue_forecast(
    body: Annotated[
        CalculationRequest[ForecastSettings],
        Body(
            openapi_examples={
                "monthly": {
                    "summary": "Monthly product forecast",
                    "value": {
                        "inputs": {"history": "00000000-0000-4000-8000-000000000001"},
                        "settings": {
                            "group_by": ["product_id"],
                            "frequency": "month",
                            "horizon": 3,
                            "method": "auto_arima",
                            "season_length": 12,
                        },
                    },
                }
            }
        ),
    ],
    store: Scope,
    response: Response,
    idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
) -> JobSubmission:
    """Queue a forecast using pinned history and model settings."""
    return _submit("forecast", body, store, response, idempotency_key)


@router.post("/forecasts/evaluate", status_code=202)
def queue_evaluation(
    body: CalculationRequest[EvaluationSettings],
    store: Scope,
    response: Response,
    idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
) -> JobSubmission:
    """Queue a holdout and naive benchmark at a common evaluation grain."""
    return _submit("evaluation", body, store, response, idempotency_key)


@router.post("/simulations", status_code=202)
def queue_simulation(
    body: CalculationRequest[SimulationSettings],
    store: Scope,
    response: Response,
    idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
) -> JobSubmission:
    """Queue a simulation with pinned stock, demand and effective policy."""
    return _submit("simulation", body, store, response, idempotency_key)


@router.get("/jobs/{job_id}", response_model=JobResult)
def job_status(job_id: UUID, store: Scope) -> Result:
    """Read persisted job state."""
    identity = str(job_id)
    row = jobs.job_for_client(store, identity)
    return envelope(
        {
            name: row[name]
            for name in (
                "kind",
                "status",
                "attempt",
                "created_at",
                "started_at",
                "heartbeat_at",
                "finished_at",
                "error",
            )
        },
        identity,
        status=checked(row["status"], str),
    )


@router.get("/jobs/{job_id}/results", response_model=ManifestResult)
def job_results(job_id: UUID, store: Scope) -> Result:
    """Read the immutable results of a successful job."""
    identity = str(job_id)
    row = jobs.job_for_client(store, identity)
    if row["status"] != "succeeded":
        raise Problem(409, "results_unavailable", "Results are available after successful publication.")
    return envelope(mapping(row["result"]), identity)


class SimulationComparisonRun(TypedDict, closed=True):
    """Values read from each simulation for scenario comparison."""

    run_id: str
    inputs: Value
    settings: Mapping[str, Value]
    metrics: Mapping[str, Value]


@router.post("/simulations/compare", response_model=ComparisonResult)
def compare(body: ComparisonRequest, store: Scope) -> Result:
    """Compare the outputs of two compatible planning scenarios."""
    if body.inputs:
        raise Problem(422, "comparison_uses_runs", "Compare simulations by their submitted run IDs.")
    runs: list[SimulationComparisonRun] = []
    for identity in (body.settings.baseline_run_id, body.settings.candidate_run_id):
        row = jobs.job_for_client(store, str(identity))
        if row["status"] != "succeeded" or row["kind"] != "simulation":
            raise Problem(409, "simulation_unavailable", "Both references must be successful simulation runs.")
        result = mapping(row["result"])
        runs.append(
            {
                "run_id": str(identity),
                "inputs": result["inputs"],
                "settings": mapping(result["settings"]),
                "metrics": mapping(mapping(result["diagnostics"])["network_totals"]),
            }
        )
    baseline, candidate = runs
    inputs, settings = baseline["inputs"], baseline["settings"]
    if inputs != candidate["inputs"] or any(
        settings[name] != candidate["settings"][name] for name in ("start_date", "days", "product_ids", "facilities")
    ):
        raise Problem(422, "incompatible_runs", "Select runs with common pinned inputs, scope and horizon.")
    changed = {
        name: {"baseline": settings.get(name), "candidate": candidate["settings"].get(name)}
        for name in sorted(set(settings) | set(candidate["settings"]))
        if settings.get(name) != candidate["settings"].get(name)
    }
    deltas = {
        name: Decimal(str(candidate["metrics"][name])) - Decimal(str(value))
        if value is not None and candidate["metrics"][name] is not None
        else None
        for name, value in baseline["metrics"].items()
    }
    result = {"baseline": baseline, "candidate": candidate, "changed_settings": changed, "deltas": deltas}
    identity = store.create_record(
        "comparison",
        {**result, "deltas": {key: str(value) if value is not None else None for key, value in deltas.items()}},
    )
    return envelope(result, identity)
