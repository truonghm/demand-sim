"""StatsForecast fitting, fallback and comparable holdout metrics."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from math import isfinite, sqrt
from statistics import mean
from typing import Literal

import polars as pl
from pydantic import Field

from .demand import (
    DemandResult,
    EventSettings,
    GrainSettings,
    Key,
    Row,
    Value,
    adjust_events,
    advance,
    frame_rows,
    period_start,
    periods,
    prepare_demand,
    series_statistics,
)

type Method = Literal["auto_arima", "naive", "seasonal_naive", "moving_average"]
FREQUENCIES = {"day": "D", "week": "W-MON", "month": "MS", "quarter": "QS-JAN", "year": "YS-JAN"}
QUANTUM = Decimal("0.00000001")


class ForecastSettings(GrainSettings):
    """Select a model and define its forecast and missing-data policies."""

    horizon: int = Field(gt=0)
    method: Method = "auto_arima"
    season_length: int = Field(1, gt=0)
    prediction_intervals: list[int] = Field(default_factory=list)
    fallback: Literal["naive", "error"] = "naive"
    nonnegative: bool = True
    moving_average_window: int = Field(3, gt=0)
    cutoff: date | None = None
    ordered_event_ids: list[str] | None = None


class EvaluationSettings(ForecastSettings):
    """Select the training and evaluation windows and common target grain."""

    evaluation_group_by: list[str] | None = None
    training_start: date | None = None
    training_end: date | None = None
    evaluation_start: date | None = None
    evaluation_end: date | None = None
    benchmark: Literal["naive"] = "naive"


def _quantity(value: float) -> Decimal:
    if not isfinite(value):
        raise ValueError("The model produced a nonfinite result.")
    return Decimal(str(value)).quantize(QUANTUM, rounding=ROUND_HALF_UP)


def _fit(
    dates: list[date],
    values: list[float],
    settings: ForecastSettings,
    season: int,
    method: Method,
) -> list[Row]:
    if method == "auto_arima":
        import pandas as pd
        from statsforecast import StatsForecast
        from statsforecast.models import AutoARIMA

        if len(values) < 4:
            raise ValueError("AutoARIMA requires at least four observations.")
        data = pd.DataFrame({"unique_id": ["series"] * len(dates), "ds": pd.to_datetime(dates), "y": values})
        model = StatsForecast(
            models=[AutoARIMA(season_length=season, alias="prediction")], freq=FREQUENCIES[settings.frequency], n_jobs=1
        )
        result = model.forecast(df=data, h=settings.horizon, level=settings.prediction_intervals or None)
        if len(result) != settings.horizon or any(not isfinite(value) for value in result["prediction"]):
            raise ValueError("AutoARIMA returned an incomplete or invalid forecast.")
        return result.to_dict("records")
    if method == "seasonal_naive":
        if len(values) < settings.season_length:
            raise ValueError("Seasonal naive requires a complete cycle.")
        cycle = values[-settings.season_length :]
        predictions = [cycle[index % len(cycle)] for index in range(settings.horizon)]
    elif method == "moving_average":
        window = settings.moving_average_window
        if len(values) < window:
            raise ValueError("The moving average requires a complete training window.")
        predictions = [mean(values[-window:])] * settings.horizon
    else:
        predictions = [values[-1]] * settings.horizon
    return [{"prediction": value} for value in predictions]


def forecast(
    history: pl.DataFrame,
    settings: ForecastSettings,
    *,
    dimensions: dict[str, pl.DataFrame] | None = None,
    coverage: pl.DataFrame | None = None,
    events: pl.DataFrame | None = None,
) -> DemandResult:
    """Fit the requested forecast and report all successful and failed series."""
    if len(set(settings.prediction_intervals)) != len(settings.prediction_intervals) or any(
        level <= 0 or level >= 100 for level in settings.prediction_intervals
    ):
        raise ValueError("Prediction interval levels must be distinct integers between 1 and 99.")
    grain = GrainSettings.model_validate(
        {
            **settings.model_dump(include=set(GrainSettings.model_fields)),
            "end_date": advance(period_start(settings.cutoff, settings.frequency), settings.frequency) - date.resolution
            if settings.cutoff
            else settings.end_date,
        }
    )
    if events is not None:
        renamed = history.rename(
            {
                old: new
                for old, new in (
                    (settings.date_column, "date"),
                    (settings.target_column, "quantity"),
                )
                if old != new
            }
        )
        if not {"customer_id", "product_id", "unit", "date", "quantity"} <= set(renamed.columns):
            raise ValueError("Adjust events on original customer-product demand before aggregating.")
        adjusted = adjust_events(
            renamed, events, EventSettings(frequency=settings.frequency, ordered_event_ids=settings.ordered_event_ids)
        )
        history = adjusted.tables["fact_baseline_demand"].with_columns(pl.col("baseline_quantity").alias("quantity"))
        grain = grain.model_copy(update={"date_column": "date", "target_column": "quantity"})
    prepared = prepare_demand(history, grain, dimensions=dimensions, coverage=coverage)
    table = prepared.tables["fact_demand"]
    diagnostics = []
    outputs = []
    series_diagnostics = prepared.diagnostics["series"]
    if not isinstance(series_diagnostics, Sequence):
        raise ValueError("Demand preparation requires series diagnostics.")
    series_records = []
    for item in series_diagnostics:
        if not isinstance(item, Mapping):
            raise ValueError("Demand preparation requires a diagnostic record for each series.")
        series_records.append(item)
    excluded = [item for item in series_records if item["excluded"]]
    if table.is_empty():
        raise ValueError("No series has usable demand in the selected training window.")
    cutoffs = {item["last_observed"] for item in series_records if not item["excluded"]}
    if len(cutoffs) > 1 and settings.cutoff is None and settings.missing_policy == "error":
        raise ValueError("Series require a common last observed period or an explicit cutoff and missing policy.")
    keys = [*settings.group_by, "unit"]
    for series in table.sort("date").partition_by(keys):
        identity = {name: series[name][0] for name in keys}
        dates = series["date"].to_list()
        values = series["quantity"].to_list()
        mask = series["observed"].to_list()
        if any(value is None for value in values):
            diagnostics.append(
                {
                    **identity,
                    "failure": "Missing training demand.",
                    "requested_method": settings.method,
                    "method_used": None,
                    "fallback_reason": None,
                }
            )
            continue
        values = list(map(float, values))
        if any(not isfinite(value) for value in values):
            diagnostics.append(
                {
                    **identity,
                    "failure": "Invalid training quantity.",
                    "requested_method": settings.method,
                    "method_used": None,
                    "fallback_reason": None,
                }
            )
            continue
        season = settings.season_length
        warnings = []
        if settings.method == "auto_arima" and len(values) < 2 * season:
            season = 1
            warnings.append("Insufficient observations for two seasonal cycles. Used nonseasonal fit.")
        method = settings.method
        reason = None
        try:
            fitted = _fit(dates, values, settings, season, method)
        except (ValueError, ArithmeticError, RuntimeError) as error:
            if method == "naive" or settings.fallback == "error":
                diagnostics.append(
                    {
                        **identity,
                        "failure": str(error),
                        "requested_method": settings.method,
                        "method_used": None,
                        "fallback_reason": None,
                    }
                )
                continue
            method, season, reason = "naive", 1, str(error)
            fitted = _fit(dates, values, settings, season, method)
        corrections = 0
        missing_bounds = False
        for index, model_row in enumerate(fitted, 1):
            fields: dict[str, Value] = {"forecast_quantity": model_row["prediction"]}
            for level in settings.prediction_intervals:
                fields[f"lower_{level}"] = model_row.get(f"prediction-lo-{level}")
                fields[f"upper_{level}"] = model_row.get(f"prediction-hi-{level}")
            values_out = {}
            for name, value in fields.items():
                if value is not None and not isinstance(value, int | float | Decimal):
                    raise TypeError(f"A forecast prediction must be numeric, got {value!r}.")
                if value is None or not isfinite(value):
                    values_out[name] = None
                    missing_bounds = True
                else:
                    if settings.nonnegative and value < 0:
                        value = 0
                        corrections += 1
                    values_out[name] = _quantity(float(value))
            outputs.append(
                {**identity, "date": advance(dates[-1], settings.frequency, index), "method_used": method, **values_out}
            )
        if missing_bounds:
            warnings.append("One or more requested prediction bounds are unavailable.")
        diagnostics.append(
            {
                **identity,
                "training_start": dates[0],
                "training_end": dates[-1],
                "row_count": len(values),
                "requested_method": settings.method,
                "method_used": method,
                "season_length": season,
                "imputed_count": mask.count(False),
                "fallback_reason": reason,
                "warnings": warnings,
                "nonnegative_adjustments": corrections,
                "failure": None,
                **series_statistics(
                    [value for value, observed in zip(values, mask, strict=True) if observed], settings.season_length
                ),
            }
        )
    if not outputs:
        raise ValueError("The forecast failed for every selected series.")
    quantities = (
        "forecast_quantity",
        *(f"{side}_{level}" for level in settings.prediction_intervals for side in ("lower", "upper")),
    )
    return DemandResult(
        {"fact_forecast": frame_rows(outputs, quantities).sort(keys + ["date"])},
        {"series": diagnostics, "excluded_series": excluded, "frequency": settings.frequency},
    )


def _metrics(samples: list[tuple[float, float]]) -> Row:
    if not samples:
        return dict(sample_count=0, evaluated_volume=0, mae=None, rmse=None, mape=None, smape=None, wmape=None)
    errors = [prediction - actual for actual, prediction in samples]
    absolute = [abs(error) for error in errors]
    volume = sum(abs(actual) for actual, _ in samples)
    ratios = [100 * abs(prediction - actual) / abs(actual) for actual, prediction in samples if actual]
    symmetric = [
        200 * abs(prediction - actual) / (abs(actual) + abs(prediction)) if prediction or actual else 0
        for actual, prediction in samples
    ]
    return dict(
        sample_count=len(samples),
        evaluated_volume=volume,
        mae=mean(absolute),
        rmse=sqrt(mean([error**2 for error in errors])),
        mape=mean(ratios) if ratios else None,
        smape=mean(symmetric),
        wmape=100 * sum(absolute) / volume if volume else None,
    )


def _prediction_at_grain(
    predictions: pl.DataFrame,
    training: pl.DataFrame,
    prediction_keys: list[str],
    evaluation_keys: list[str],
) -> dict[Key, float]:
    output: defaultdict[Key, float] = defaultdict(float)
    children: defaultdict[Key, dict[Key, Decimal]] = defaultdict(dict)
    parent_totals: defaultdict[Key, Decimal] = defaultdict(Decimal)
    if not set(evaluation_keys) <= set(prediction_keys):
        for row in training.iter_rows(named=True):
            parent = tuple(row[name] for name in prediction_keys)
            child = tuple(row[name] for name in evaluation_keys)
            quantity = max(Decimal(0), Decimal(str(row["quantity"] or 0)))
            children[parent][child] = children[parent].get(child, Decimal(0)) + quantity
            parent_totals[parent] += quantity
    for row in predictions.iter_rows(named=True):
        quantity = Decimal(str(row["forecast_quantity"]))
        if set(evaluation_keys) <= set(prediction_keys):
            child = tuple(row[name] for name in evaluation_keys)
            output[(*child, row["date"])] += float(quantity)
        else:
            parent = tuple(row[name] for name in prediction_keys)
            denominator = parent_totals[parent]
            if denominator <= 0:
                continue
            for child, weight in children[parent].items():
                output[(*child, row["date"])] += float(quantity * weight / denominator)
    return dict(output)


def evaluate(
    history: pl.DataFrame,
    settings: EvaluationSettings,
    *,
    dimensions: dict[str, pl.DataFrame] | None = None,
    coverage: pl.DataFrame | None = None,
    events: pl.DataFrame | None = None,
) -> DemandResult:
    """Train before the holdout and compare both models on matched actuals."""
    if settings.date_column not in history.columns:
        raise ValueError("The evaluation requires a date column.")
    date_column = history[settings.date_column]
    if date_column.dtype == pl.String:
        history = history.with_columns(pl.col(settings.date_column).str.to_date("%Y-%m-%d"))
    else:
        history = history.with_columns(pl.col(settings.date_column).cast(pl.Date))
    last_date = settings.evaluation_end or history[settings.date_column].max()
    if not isinstance(last_date, date):
        raise ValueError("The evaluation requires a valid end date.")
    last = period_start(last_date, settings.frequency)
    first = (
        period_start(settings.evaluation_start, settings.frequency)
        if settings.evaluation_start
        else advance(last, settings.frequency, 1 - settings.horizon)
    )
    if len(periods(first, last, settings.frequency)) != settings.horizon:
        raise ValueError("The evaluation window must match the requested horizon.")
    cutoff = (
        period_start(settings.training_end, settings.frequency)
        if settings.training_end
        else advance(first, settings.frequency, -1)
    )
    if advance(cutoff, settings.frequency) != first:
        raise ValueError("The training cutoff must immediately precede the evaluation window.")
    horizon_end = advance(last, settings.frequency)
    train_end = advance(cutoff, settings.frequency)
    train = history.filter(pl.col(settings.date_column) < train_end)
    if settings.training_start:
        train = train.filter(pl.col(settings.date_column) >= settings.training_start)
    actual = history.filter((pl.col(settings.date_column) >= first) & (pl.col(settings.date_column) < horizon_end))
    run_settings = {
        **settings.model_dump(include=set(ForecastSettings.model_fields)),
        "start_date": settings.training_start,
        "end_date": cutoff,
        "cutoff": cutoff,
    }
    baseline_keys = settings.evaluation_group_by or settings.group_by
    actual_settings = GrainSettings(
        group_by=baseline_keys,
        frequency=settings.frequency,
        start_date=first,
        end_date=horizon_end - date.resolution,
        product_ids=settings.product_ids,
        date_column=settings.date_column,
        target_column=settings.target_column,
        negative_policy=settings.negative_policy,
        policy_approved=settings.policy_approved,
    )
    actual_result = prepare_demand(actual, actual_settings, dimensions=dimensions, coverage=coverage)
    actuals = actual_result.tables["fact_demand"].filter(pl.col("observed") & pl.col("quantity").is_not_null())
    model = forecast(
        train, ForecastSettings.model_validate(run_settings), dimensions=dimensions, coverage=coverage, events=events
    )
    naive = forecast(
        train,
        ForecastSettings.model_validate({**run_settings, "method": "naive", "group_by": baseline_keys}),
        dimensions=dimensions,
        coverage=coverage,
    )
    evaluation_keys = [*baseline_keys, "unit"]
    model_keys = [*settings.group_by, "unit"]
    weight_training = train
    if not set(evaluation_keys) <= set(model_keys):
        union_keys = list(dict.fromkeys([*settings.group_by, *baseline_keys]))
        weight_training = prepare_demand(
            train,
            GrainSettings(
                group_by=union_keys,
                frequency=settings.frequency,
                date_column=settings.date_column,
                target_column=settings.target_column,
                product_ids=settings.product_ids,
            ),
            dimensions=dimensions,
            coverage=coverage,
        ).tables["fact_demand"]
    predicted = _prediction_at_grain(model.tables["fact_forecast"], weight_training, model_keys, evaluation_keys)
    benchmark = _prediction_at_grain(naive.tables["fact_forecast"], train, evaluation_keys, evaluation_keys)
    methods = (
        [(settings.method, predicted)]
        if settings.method == "naive"
        else [(settings.method, predicted), ("naive", benchmark)]
    )
    scored: defaultdict[Key, list[tuple[float, float]]] = defaultdict(list)
    pooled: defaultdict[str, list[tuple[float, float]]] = defaultdict(list)
    missing_predictions = []
    for row in actuals.iter_rows(named=True):
        key = tuple(row[name] for name in evaluation_keys)
        full_key = (*key, row["date"])
        if full_key not in predicted or full_key not in benchmark:
            missing_predictions.append({name: row[name] for name in (*evaluation_keys, "date")})
            continue
        for method, values in methods:
            pair = float(row["quantity"]), values[full_key]
            scored[(*key, method)].append(pair)
            pooled[method].append(pair)
    scored_rows = [
        {
            **dict(zip(evaluation_keys, key[:-1], strict=True)),
            "cutoff": cutoff,
            "horizon": settings.horizon,
            "method": key[-1],
            **_metrics(samples),
        }
        for key, samples in sorted(scored.items())
    ]
    return DemandResult(
        {"fact_forecast_accuracy": frame_rows(scored_rows)},
        {
            "overall": _metrics(pooled[settings.method]),
            "benchmark": _metrics(pooled["naive"]),
            "training_cutoff": cutoff,
            "series": model.diagnostics["series"],
            "excluded_series": model.diagnostics["excluded_series"],
            "missing_predictions": missing_predictions,
            "actual_coverage": actual_result.diagnostics["series"],
        },
    )
