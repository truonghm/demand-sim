"""Dispatch typed frame calculations and publish their outputs."""

import json
from datetime import date
from uuid import UUID

import polars as pl
from pydantic import BaseModel, ConfigDict

from forecasting import (
    AllocationSettings,
    DemandResult,
    EvaluationSettings,
    EventSettings,
    ForecastSettings,
    GrainSettings,
    adjust_events,
    disaggregate,
    estimate_allocation,
    evaluate,
    forecast,
    prepare_demand,
)
from simulation import (
    DistributorSettings,
    SimulationResult,
    SimulationSettings,
    project_distributor_stock,
    simulate_supply_chain,
)

from .derived import calendar_days
from .quality import Validation, validate_frames
from .schema import TABLES
from .schema import version_keys as resolve_version_keys
from .storage import Document, Problem, PublishedVersion, Store, checked, items, json_document, mapping, texts

type Calculation = DemandResult | SimulationResult


class EstimateSettings(BaseModel):
    """Select the lookback period for historical shares."""

    model_config = ConfigDict(extra="forbid")
    start_date: date
    end_date: date


class ReviewSettings(SimulationSettings):
    """Review replenishment on one day using the simulation's normal policy."""

    days: int = 1


SETTINGS = {
    "aggregate": GrainSettings,
    "forecast": ForecastSettings,
    "evaluation": EvaluationSettings,
    "disaggregate": AllocationSettings,
    "adjust": EventSettings,
    "estimate": EstimateSettings,
    "simulation": SimulationSettings,
    "distributor": DistributorSettings,
    "replenishment": ReviewSettings,
}
REQUIRED_ROLES = {
    "aggregate": ("history",),
    "forecast": ("history",),
    "evaluation": ("history",),
    "disaggregate": ("fact_forecast",),
    "adjust": ("history", "fact_demand_event"),
    "estimate": ("fact_sales_out",),
    "simulation": ("fact_stock_snapshot", "daily_demand"),
    "distributor": ("fact_distributor_balance", "cfg_distributor_stock_target"),
    "replenishment": (
        "fact_stock_snapshot",
        "daily_demand",
        "cfg_inventory_policy",
        "cfg_shipping",
        "map_supply_route",
    ),
}
ALIAS_COLUMNS = {
    "daily_demand": {"date", "facility_id", "product_id", "unit", "quantity"},
    "fact_forecast": {"date", "unit", "forecast_quantity"},
    "weights": {"unit", "share_pct"},
    "opening": {"date", "distributor_id", "product_id", "unit", "closing_quantity"},
    "receipts": {"date", "distributor_id", "product_id", "unit", "quantity"},
}


def check_inputs(store: Store, kind: str, inputs: dict[str, str], settings: Document | None = None) -> None:
    """Check role availability and scope before calculating or enqueueing."""
    missing = set(REQUIRED_ROLES[kind]) - inputs.keys()
    if missing:
        raise Problem(
            422, "missing_inputs", f"Select the required input versions: {', '.join(sorted(missing))}.", "inputs"
        )
    selected: list[tuple[str, str, pl.DataFrame, list[str]]] = []
    reference_frames: dict[str, pl.DataFrame] = {}
    for role, identity in sorted(inputs.items()):
        try:
            UUID(identity)
        except ValueError as error:
            raise Problem(422, "invalid_version_id", f"Select a version UUID for {role}.", role) from error
        version = store.version(identity)
        if version["manifest"]["raw"]:
            raise Problem(422, "raw_input", f"Map the raw input for {role} before calculation.", role)
        contract = TABLES.get(role)
        if contract and role not in ALIAS_COLUMNS:
            if version["table_name"] != role:
                raise Problem(422, "wrong_input_table", f"Select an input version of {role}.", role)
            columns = set((*resolve_version_keys(role, version["manifest"].get("keys")), *contract.required))
        elif role == "history":
            columns = {
                "unit",
                checked((settings or {}).get("date_column", "date"), str),
                checked((settings or {}).get("target_column", "quantity"), str),
            }
        elif role in ALIAS_COLUMNS:
            columns = ALIAS_COLUMNS[role]
        else:
            raise Problem(422, "unknown_input_role", f"The input role {role} is not registered.", role)
        absent = columns - version["column_types"].keys()
        if absent:
            raise Problem(422, "missing_input_columns", f"{role} needs the columns {', '.join(sorted(absent))}.", role)
        table = version["table_name"]
        if table in TABLES:
            frame = store.frame(identity)
            product_ids = (settings or {}).get("product_ids")
            if product_ids and "product_id" in frame.columns and table != "dim_product":
                frame = frame.filter(pl.col("product_id").is_in(texts(product_ids)))
            keys = list(resolve_version_keys(table, version["manifest"].get("keys")))
            selected.append((role, table, frame, keys))
            if role == table and table in {"dim_product", "dim_facility", "ref_unit"}:
                reference_frames[table] = frame
    for role, table, frame, keys in selected:
        issues, _ = validate_frames(
            {**reference_frames, table: frame},
            Validation(),
            require_references=False,
            version_keys={table: keys},
            validation_scope={table},
        )
        if issues:
            raise Problem(
                422,
                "validation_blocked",
                f"{role} has {len(issues)} blocking issues for the selected {table} version.",
                role,
                details=issues[:20],
            )
    if kind == "simulation":
        version = store.version(inputs["daily_demand"])
        sources = version["manifest"]["inputs"]
        forecast_version = sources.get("fact_forecast")
        if forecast_version:
            forecast = store.version(forecast_version)
            omitted = forecast["manifest"]["settings"].get("omitted_series", [])
            if omitted:
                product_ids = (settings or {}).get("product_ids")
                if not product_ids or any(
                    "product_id" not in series or series["product_id"] in texts(product_ids)
                    for series in map(mapping, items(omitted))
                ):
                    raise Problem(
                        422,
                        "incomplete_forecast",
                        "Select a complete product subset before simulating.",
                        "daily_demand",
                    )


def calculate(kind: str, inputs: dict[str, pl.DataFrame], parameters: Document) -> Calculation:
    """Call the offline package for the selected operation."""
    settings = SETTINGS[kind].model_validate(
        {key: value for key, value in parameters.items() if key not in {"profile", "policy_reviewer"}}
    )
    if isinstance(settings, EvaluationSettings):
        return evaluate(
            inputs["history"],
            settings,
            dimensions=inputs,
            coverage=inputs.get("coverage"),
            events=inputs.get("fact_demand_event"),
        )
    if isinstance(settings, ForecastSettings):
        from forecasting.demand import advance

        result = forecast(
            inputs["history"],
            settings,
            dimensions=inputs,
            coverage=inputs.get("coverage"),
            events=inputs.get("fact_demand_event"),
        )
        predicted = result.tables["fact_forecast"]["date"]
        first_history = inputs["history"][settings.date_column].min()
        if isinstance(first_history, str):
            first_history = date.fromisoformat(first_history)
        last_prediction = predicted.max()
        if not isinstance(first_history, date) or not isinstance(last_prediction, date):
            raise ValueError("The forecast calendar requires valid date boundaries.")
        calendar = calendar_days(first_history, advance(last_prediction, settings.frequency) - date.resolution)
        return DemandResult({**result.tables, "dim_calendar": calendar}, result.diagnostics)
    if isinstance(settings, GrainSettings):
        return prepare_demand(inputs["history"], settings, dimensions=inputs, coverage=inputs.get("coverage"))
    if isinstance(settings, EventSettings):
        return adjust_events(inputs["history"], inputs["fact_demand_event"], settings)
    if isinstance(settings, EstimateSettings):
        return estimate_allocation(inputs["fact_sales_out"], settings.start_date, settings.end_date)
    if isinstance(settings, AllocationSettings):
        return disaggregate(
            inputs["fact_forecast"],
            settings,
            history=inputs.get("history"),
            weights=inputs.get("weights"),
            distributor_allocation=inputs.get("map_distributor_allocation"),
        )
    if isinstance(settings, SimulationSettings):
        if kind == "replenishment" and settings.days != 1:
            raise ValueError("A replenishment calculation reviews exactly one simulated day.")
        result = simulate_supply_chain(
            inputs["fact_stock_snapshot"], inputs["daily_demand"], settings, references=inputs
        )
        if kind == "replenishment":
            return SimulationResult(
                {name: result.tables[name] for name in ("fact_order_review", "fact_replenishment_order")},
                result.diagnostics,
            )
        return result
    if isinstance(settings, DistributorSettings):
        balance = inputs["fact_distributor_balance"]
        if "opening" not in inputs:
            first = balance["date"].min()
            opening = balance.filter(pl.col("date") == first)
            balance = balance.filter(pl.col("date") > first)
        else:
            opening = inputs["opening"]
        return project_distributor_stock(
            opening, balance, inputs["cfg_distributor_stock_target"], settings, receipts=inputs.get("receipts")
        )
    raise ValueError(f"Unknown planning operation {kind}.")


def publish_result(
    store: Store,
    identity: str,
    operation: str,
    result: Calculation,
    inputs: dict[str, str],
    settings: Document,
) -> Document:
    """Publish every output of a calculation with a single manifest."""
    version_settings = {**settings, "run_id": identity}
    if operation == "forecast":
        version_settings["omitted_series"] = json.loads(
            json.dumps(
                [
                    *[item for item in map(mapping, items(result.diagnostics["series"])) if item.get("failure")],
                    *items(result.diagnostics["excluded_series"]),
                ],
                default=str,
            )
        )
    tables: dict[str, PublishedVersion] = {}
    for name, frame in result.tables.items():
        with_run = frame.with_columns(pl.lit(identity).alias("run_id"))
        if frame.is_empty():
            with_run = with_run.head(0)
        if name in {"fact_forecast", "fact_demand"}:
            key_fields = ["date", *texts(settings.get("group_by", [])), "unit"]
        elif name == "fact_forecast_accuracy":
            key_fields = [
                "cutoff",
                *texts(settings.get("evaluation_group_by") or settings["group_by"]),
                "unit",
                "method",
            ]
        elif name == "fact_inventory_movement":
            key_fields = ["movement_id"]
        elif name == "fact_replenishment_order":
            key_fields = ["order_id", "line_id"]
        elif name in TABLES:
            key_fields = list(TABLES[name].keys)
        else:
            key_fields = ["date", "facility_id", "product_id", "unit"]
        keys = list(dict.fromkeys(["run_id", *(key for key in key_fields if key in with_run.columns)]))
        tables[name] = store.publish(
            with_run, name, operation, inputs=inputs, settings=json_document(version_settings), keys=keys
        )
    diagnostics = json.loads(json.dumps(result.diagnostics, default=str))
    return {"run_id": identity, "inputs": inputs, "settings": settings, "tables": tables, "diagnostics": diagnostics}
