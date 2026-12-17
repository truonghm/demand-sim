"""Demand preparation with explicit coverage, grain and event evidence."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from statistics import mean, stdev
from typing import Literal

import polars as pl
from pydantic import BaseModel, ConfigDict, Field, model_validator

type Frequency = Literal["day", "week", "month", "quarter", "year"]
type Scalar = str | int | float | bool | date | Decimal | None
type Value = Scalar | Sequence[Value] | Mapping[str, Value]
type Row = dict[str, Value]
type Key = tuple[Scalar, ...]
QUANTITY = pl.Decimal(28, 8)


@dataclass(frozen=True)
class DemandResult:
    """Calculated frames and serializable diagnostic data."""

    tables: dict[str, pl.DataFrame]
    diagnostics: Row = field(default_factory=dict)


class Settings(BaseModel):
    """Shared validation for calculation settings."""

    model_config = ConfigDict(extra="forbid")


class GrainSettings(Settings):
    """Select the demand grain, inclusive date window and optional product subset."""

    group_by: list[str] = Field(min_length=1)
    frequency: Frequency
    start_date: date | None = None
    end_date: date | None = None
    product_ids: list[str] | None = None
    date_column: str = "date"
    target_column: str = "quantity"
    missing_policy: Literal["error", "zero", "exclude"] = "error"
    negative_policy: Literal["error", "keep", "clip"] = "error"
    inactive_lookback: int = Field(3, gt=0)
    policy_approved: bool = False

    @model_validator(mode="after")
    def check_grain(self) -> "GrainSettings":
        """Reject duplicate group dimensions and reversed windows."""
        if len(set(self.group_by)) != len(self.group_by) or {"date", "unit"} & set(self.group_by):
            raise ValueError("Choose distinct grouping dimensions other than date and unit.")
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("The selected date range is reversed.")
        return self


class EventSettings(Settings):
    """Settings for original customer-product demand adjustment."""

    group_by: list[str] = Field(default_factory=lambda: ["customer_id", "product_id"])
    frequency: Frequency = "day"
    ordered_event_ids: list[str] | None = None


def period_start(day: date, frequency: Frequency) -> date:
    """Align a local business date to the start of the named period."""
    if frequency == "day":
        return day
    if frequency == "week":
        return day - timedelta(days=day.weekday())
    if frequency == "month":
        return day.replace(day=1)
    if frequency == "quarter":
        return date(day.year, 3 * ((day.month - 1) // 3) + 1, 1)
    return date(day.year, 1, 1)


def advance(day: date, frequency: Frequency, count: int = 1) -> date:
    """Advance an aligned period by a signed number of periods."""
    if frequency in {"day", "week"}:
        return day + timedelta(days=count * (1 if frequency == "day" else 7))
    months = {"month": 1, "quarter": 3, "year": 12}[frequency]
    year, month = divmod(day.year * 12 + day.month - 1 + count * months, 12)
    return date(year, month + 1, 1)


def periods(first: date, last: date, frequency: Frequency) -> list[date]:
    """List period starts within the inclusive aligned window."""
    values = []
    while first <= last:
        values.append(first)
        first = advance(first, frequency)
    return values


def frame_rows(rows: Sequence[Mapping[str, Value]], quantities: tuple[str, ...] = ()) -> pl.DataFrame:
    """Build an output frame with exact decimal quantity columns."""
    if not rows:
        return pl.DataFrame()
    return pl.DataFrame(rows, infer_schema_length=None, schema_overrides={name: QUANTITY for name in quantities})


def _dates(frame: pl.DataFrame) -> pl.DataFrame:
    dates = pl.col("date")
    return frame.with_columns(
        dates.str.to_date("%Y-%m-%d") if frame.schema["date"] == pl.String else dates.cast(pl.Date)
    )


def _dimensions(frame: pl.DataFrame, dimensions: dict[str, pl.DataFrame], fields: list[str]) -> pl.DataFrame:
    for name, id_column in (("dim_product", "product_id"), ("dim_facility", "facility_id")):
        reference = dimensions.get(name)
        if reference is None:
            continue
        missing = [field for field in fields if field not in frame.columns and field in reference.columns]
        if not missing:
            continue
        left_key = id_column if id_column in frame.columns else "customer_id" if id_column == "facility_id" else None
        if left_key and left_key in frame.columns:
            frame = frame.join(
                reference.select(id_column, *missing), left_on=left_key, right_on=id_column, how="left", validate="m:1"
            )
    return frame


def prepare_demand(
    history: pl.DataFrame,
    settings: GrainSettings,
    *,
    dimensions: dict[str, pl.DataFrame] | None = None,
    coverage: pl.DataFrame | None = None,
) -> DemandResult:
    """Align and sum normalized demand in base units, retaining observed coverage."""
    dimensions = dimensions or {}
    if (settings.missing_policy == "zero" or settings.negative_policy == "clip") and not settings.policy_approved:
        raise ValueError("Zero imputation or negative clipping needs an approved interpretation.")
    history = history.rename(
        {
            old: new
            for old, new in (
                (settings.date_column, "date"),
                (settings.target_column, "quantity"),
            )
            if old != new
        }
    )
    if not {"date", "quantity", "unit"} <= set(history.columns):
        raise ValueError("History needs date, quantity and unit columns.")
    history = _dates(history)
    if settings.product_ids is not None:
        if "product_id" not in history.columns:
            raise ValueError("Filter products before aggregating away product_id.")
        history = history.filter(pl.col("product_id").is_in(settings.product_ids))
    if settings.start_date:
        history = history.filter(pl.col("date") >= settings.start_date)
    if settings.end_date:
        history = history.filter(pl.col("date") <= settings.end_date)
    observed_mask = pl.col("observed").fill_null(False) if "observed" in history.columns else pl.lit(True)
    if (
        history.is_empty()
        or history["date"].null_count()
        or history.filter(observed_mask & pl.col("quantity").is_null()).height
    ):
        raise ValueError("Selected demand has no observations or has a missing date or quantity.")
    first_date = settings.start_date or history["date"].min()
    last_date = settings.end_date or history["date"].max()
    if not isinstance(first_date, date) or not isinstance(last_date, date):
        raise ValueError("Selected demand requires valid date boundaries.")
    first = period_start(first_date, settings.frequency)
    last = period_start(last_date, settings.frequency)
    grid = periods(first, last, settings.frequency)
    keys = [*settings.group_by, "unit"]
    history = _dimensions(history, dimensions, settings.group_by)
    if any(name not in history.columns or history[name].null_count() for name in keys):
        raise ValueError("The demand grain contains unknown or unmatched group keys.")
    money_fields = [name for name in ("gross_value", "net_value") if name in history.columns]
    if money_fields and "currency" not in history.columns:
        raise ValueError("Monetary demand fields require a currency.")
    selections = list(
        dict.fromkeys(
            [
                *keys,
                "date",
                "quantity",
                *money_fields,
                *[name for name in ("observed", "product_id", "currency") if name in history.columns],
            ]
        )
    )
    observations: defaultdict[Key, dict[date, Decimal]] = defaultdict(dict)
    evidence: defaultdict[Key, set[date]] = defaultdict(set)
    explicit_missing: defaultdict[Key, set[date]] = defaultdict(set)
    contributors: defaultdict[Key, set[str]] = defaultdict(set)
    expected_products: defaultdict[Key, set[str]] = defaultdict(set)
    amounts: defaultdict[Key, dict[str, Decimal | str | None]] = defaultdict(dict)
    for row in history.select(selections).iter_rows(named=True):
        key = tuple(row[name] for name in keys)
        day = period_start(row["date"], settings.frequency)
        if not row.get("observed", True):
            observations[key].setdefault(day, Decimal(0))
            explicit_missing[key].add(day)
            continue
        quantity = Decimal(str(row["quantity"]))
        observations[key][day] = observations[key].get(day, Decimal(0)) + quantity
        evidence[key].add(day)
        if row.get("product_id"):
            contributors[(*key, day)].add(row["product_id"])
        if money_fields:
            entry = amounts[(*key, day)]
            currency = row["currency"]
            if "currency" in entry and entry["currency"] != currency:
                raise ValueError(f"Normalize mixed currencies before summing monetary demand for {key} on {day}.")
            entry["currency"] = currency
            for name in money_fields:
                previous = entry.get(name, Decimal(0))
                entry[name] = (
                    previous + Decimal(str(row[name]))
                    if isinstance(previous, Decimal) and row[name] is not None
                    else None
                )
    if coverage is not None:
        coverage = _dimensions(coverage, dimensions, settings.group_by)
        units = {}
        if "dim_product" in dimensions:
            units = {row["product_id"]: row["base_unit"] for row in dimensions["dim_product"].iter_rows(named=True)}
        elif "product_id" in history.columns:
            by_product = history.select("product_id", "unit").unique()
            if by_product["product_id"].n_unique() != by_product.height:
                raise ValueError("Coverage needs a single base unit per product.")
            units = dict(by_product.iter_rows())
        for row in coverage.iter_rows(named=True):
            product = row.get("product_id")
            if settings.product_ids is not None and product not in settings.product_ids:
                continue
            unit = row.get("unit") or units.get(product)
            if unit is None or any(row.get(name) is None for name in settings.group_by):
                continue
            key = (*[row[name] for name in settings.group_by], unit)
            lower = row["effective_from"]
            upper = row.get("effective_to") or date.max
            if lower > (settings.end_date or last) and lower >= advance(last, settings.frequency):
                continue
            for day in grid:
                if day <= upper and advance(day, settings.frequency) > lower and day not in explicit_missing[key]:
                    observations[key].setdefault(day, Decimal(0))
                    evidence[key].add(day)
                    if product is not None:
                        expected_products[(*key, day)].add(product)
                        contributors[(*key, day)].add(product)
    result = []
    diagnostics = []
    units_by_series: defaultdict[Key, set[Scalar]] = defaultdict(set)
    for key in observations:
        units_by_series[key[:-1]].add(key[-1])
    if any(len(units) > 1 for units in units_by_series.values()):
        raise ValueError("Normalize mixed units before grouping series.")
    for key, observed in sorted(observations.items()):
        identity = dict(zip(keys, key, strict=True))
        missing = [day for day in grid if day not in evidence[key]]
        diagnostics.append(
            {
                **identity,
                "first_observed": min(evidence[key], default=None),
                "last_observed": max(evidence[key], default=None),
                "expected_periods": len(grid),
                "observed_periods": len(evidence[key]),
                "missing_dates": missing,
                "zero_periods": sum(observed.get(day) == 0 for day in evidence[key]),
                "negative_periods": sum(value < 0 for value in observed.values()),
                "quantity": sum(observed.values()),
                "coverage": len(evidence[key]) / len(grid),
                "potentially_inactive": bool(evidence[key])
                and not any(
                    observed.get(day, Decimal(0)) > 0
                    for day in grid[-settings.inactive_lookback :]
                    if day in evidence[key]
                ),
                "reporting_products": [
                    {
                        "date": day,
                        "contributing": len(contributors[(*key, day)]),
                        "expected": len(expected_products[(*key, day)]) or None,
                    }
                    for day in grid
                ]
                if "product_id" not in settings.group_by
                else [],
                "excluded": bool(missing and settings.missing_policy == "exclude"),
            }
        )
        if missing and settings.missing_policy == "exclude":
            continue
        for day in grid:
            is_observed = day in evidence[key]
            quantity = observed.get(day) if is_observed else None
            if not is_observed and settings.missing_policy == "zero":
                quantity = Decimal(0)
            if quantity is not None and quantity < 0:
                if settings.negative_policy == "error":
                    raise ValueError(f"Negative demand for {identity} on {day}.")
                if settings.negative_policy == "clip":
                    quantity = Decimal(0)
            amount = amounts.get((*key, day), {})
            result.append(
                {
                    "date": day,
                    **identity,
                    "quantity": quantity,
                    "observed": is_observed,
                    **({name: amount.get(name) for name in ("currency", *money_fields)} if money_fields else {}),
                }
            )
    observed_count = sum(len(evidence[key]) for key in observations)
    expected_count = len(grid) * len(observations)
    overall = {
        "series_count": len(diagnostics),
        "observed_periods": observed_count,
        "expected_periods": expected_count,
        "coverage": observed_count / expected_count if expected_count else None,
    }
    return DemandResult(
        {"fact_demand": frame_rows(result, ("quantity", *money_fields))},
        {"series": diagnostics, "frequency": settings.frequency, "overall": overall},
    )


def analyze_grain(
    history: pl.DataFrame,
    settings: GrainSettings,
    *,
    dimensions: dict[str, pl.DataFrame] | None = None,
    coverage: pl.DataFrame | None = None,
) -> DemandResult:
    """Report observed, zero and missing periods for one comparable grain."""
    return prepare_demand(history, settings, dimensions=dimensions, coverage=coverage)


def table_date(value: Value) -> date:
    """Read a date in the selected calculation row."""
    if not isinstance(value, date):
        raise TypeError(f"Expected a calculation date, got {value!r}.")
    return value


def adjust_events(history: pl.DataFrame, events: pl.DataFrame, settings: EventSettings) -> DemandResult:
    """Calculate original-grain baseline and incremental demand in source units."""
    index: defaultdict[Key, list[Row]] = defaultdict(list)
    for event in events.iter_rows(named=True):
        index[tuple(event[name] for name in settings.group_by)].append(event)
    output = []
    order: dict[Value, int] = {value: index for index, value in enumerate(settings.ordered_event_ids or [])}
    grouped = _dates(history).with_columns(
        pl.col("date").map_elements(lambda day: period_start(day, settings.frequency), return_dtype=pl.Date)
    )
    columns = [*settings.group_by, "unit", "date"]
    grouped = (
        grouped.group_by(columns)
        .agg(
            pl.col("quantity").sum(),
            pl.col("observed").any() if "observed" in grouped.columns else pl.lit(True).alias("observed"),
        )
        .sort(columns)
    )
    for row in grouped.iter_rows(named=True):
        day = row["date"]
        until = advance(day, settings.frequency)
        matched = [
            event
            for event in index[tuple(row[name] for name in settings.group_by)]
            if table_date(event["start_date"]) < until and table_date(event["end_date"]) >= day
        ]
        if len(matched) > 1 and any(event["event_id"] not in order for event in matched):
            raise ValueError(f"Overlapping demand events on {day} require an explicit order.")
        observed = baseline = Decimal(str(row["quantity"]))
        for event in sorted(matched, key=lambda item: order.get(item["event_id"], 0)):
            value = Decimal(str(event["value"]))
            if event["adjustment_type"] in {"percent", "percent_uplift"}:
                if value <= -100:
                    raise ValueError("Percent uplift must exceed -100 percent.")
                baseline /= 1 + value / 100
            elif event["adjustment_type"] in {"incremental_quantity", "additive"}:
                baseline -= value
            else:
                raise ValueError(f"Unsupported demand event type {event['adjustment_type']}.")
        output.append(
            {
                **row,
                "observed_quantity": observed,
                "adjustment_quantity": observed - baseline,
                "baseline_quantity": baseline,
                "observed": row.get("observed", True),
            }
        )
    return DemandResult(
        {"fact_baseline_demand": frame_rows(output, ("observed_quantity", "adjustment_quantity", "baseline_quantity"))}
    )


def series_statistics(values: list[float], season: int) -> Row:
    """Calculate trend, seasonal correlation and prior-window deviations."""
    slope, correlation = None, None
    if len(values) >= 2:
        center = (len(values) - 1) / 2
        slope = sum((index - center) * value for index, value in enumerate(values)) / sum(
            (index - center) ** 2 for index in range(len(values))
        )
    if len(values) >= 2 * season:
        left, right = values[:-season], values[season:]
        left_mean, right_mean = mean(left), mean(right)
        covariance = sum((x - left_mean) * (y - right_mean) for x, y in zip(left, right, strict=True))
        left_ss = sum((x - left_mean) ** 2 for x in left)
        right_ss = sum((x - right_mean) ** 2 for x in right)
        if left_ss and right_ss:
            correlation = covariance / (left_ss * right_ss) ** 0.5
    deviations = {}
    for window in (3, 6):
        flags = []
        for index in range(window, len(values)):
            prior = values[index - window : index]
            deviation = values[index] - mean(prior)
            spread = stdev(prior)
            if (spread > 0 and abs(deviation) > 3 * spread) or (spread == 0 and deviation != 0):
                flags.append(
                    {
                        "period_index": index,
                        "deviation": deviation,
                        "reason": "standard_deviations" if spread else "changed_constant",
                    }
                )
        deviations[str(window)] = flags if len(values) > window else None
    return {"trend_slope": slope, "seasonal_correlation": correlation, "deviations": deviations}
