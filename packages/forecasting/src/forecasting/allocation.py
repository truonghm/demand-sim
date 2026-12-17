"""Conserving forecast allocation by historical volume or supplied weights."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Literal

import polars as pl
from pydantic import Field

from .demand import DemandResult, Frequency, Key, Row, Scalar, Settings, advance, frame_rows, period_start, table_date


class AllocationSettings(Settings):
    """Set the explicit allocation window, weights and output precision."""

    weight_start: date | None = None
    weight_end: date | None = None
    customer_weight: Literal["historical_volume", "supplied", "equal"] = "historical_volume"
    day_weight: Literal["uniform", "historical_weekday"] = "uniform"
    start_date: date
    end_date: date
    precision: int = Field(8, ge=0, le=8)
    frequency: Frequency = "month"
    parent_keys: list[str] = Field(default_factory=lambda: ["product_id"])
    child_key: str = "customer_id"
    policy_approved: bool = False


def apportion[K: Key](quantity: Decimal, shares: dict[K, Decimal], precision: int) -> dict[K, Decimal]:
    """Use largest remainders at the declared precision and stable key order."""
    quantum = Decimal(1).scaleb(-precision)
    rounded = quantity.quantize(quantum, rounding=ROUND_HALF_UP)
    total = sum(shares.values())
    if rounded < 0 or total <= 0 or any(value < 0 for value in shares.values()):
        raise ValueError("Allocation requires nonnegative quantities and positive total weight.")
    units = int(rounded / quantum)
    exact = {key: units * value / total for key, value in shares.items()}
    floors = {key: int(value.to_integral_value(rounding=ROUND_FLOOR)) for key, value in exact.items()}
    left = units - sum(floors.values())
    for key in sorted(exact, key=lambda key: (-(exact[key] - floors[key]), key))[:left]:
        floors[key] += 1
    output = {key: value * quantum for key, value in floors.items()}
    if sum(output.values()) != rounded:
        raise ArithmeticError("Allocated quantities did not preserve the parent quantity.")
    return output


def disaggregate(
    forecast: pl.DataFrame,
    settings: AllocationSettings,
    *,
    history: pl.DataFrame | None = None,
    weights: pl.DataFrame | None = None,
    distributor_allocation: pl.DataFrame | None = None,
) -> DemandResult:
    """Allocate each parent to daily child and optional distributor quantities."""
    if settings.end_date < settings.start_date:
        raise ValueError("The allocation date window is reversed.")
    if settings.customer_weight == "equal" and not settings.policy_approved:
        raise ValueError("Equal child weights need explicit approval.")
    parent_keys = [*settings.parent_keys, "unit"]
    child_weights: defaultdict[Key, defaultdict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    weekday_weights: defaultdict[Key, defaultdict[int, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    if history is not None:
        if settings.weight_start is None or settings.weight_end is None or settings.weight_end < settings.weight_start:
            raise ValueError("Historical weights require a valid explicit lookback window.")
        for row in history.iter_rows(named=True):
            observed = row["date"]
            if isinstance(observed, str):
                observed = date.fromisoformat(observed)
            if not settings.weight_start <= observed <= settings.weight_end:
                continue
            key = tuple(row[name] for name in parent_keys)
            child = row[settings.child_key]
            if settings.customer_weight == "equal":
                child_weights[key].setdefault(child, Decimal(0))
            if row["quantity"] <= 0:
                continue
            quantity = Decimal(str(row["quantity"]))
            child_weights[key][child] += quantity
            weekday_weights[(*key, child)][observed.weekday()] += quantity
    if weights is not None:
        child_weights.clear()
        for row in weights.iter_rows(named=True):
            key = tuple(row[name] for name in parent_keys)
            child_weights[key][row[settings.child_key]] += Decimal(str(row["share_pct"]))
    if settings.customer_weight == "supplied" and weights is None:
        raise ValueError("The supplied weight option requires a weights table.")
    allocations: defaultdict[tuple[str, str], list[Row]] = defaultdict(list)
    if distributor_allocation is not None:
        for row in distributor_allocation.iter_rows(named=True):
            allocations[row["customer_id"], row["product_id"]].append(row)
    customer_rows = []
    distributor_totals: defaultdict[Key, Decimal] = defaultdict(Decimal)
    parent_checks = []
    seen = set()
    for row in forecast.sort("date", *parent_keys).iter_rows(named=True):
        key = tuple(row[name] for name in parent_keys)
        day = row["date"]
        if isinstance(day, str):
            day = date.fromisoformat(day)
        if (*key, day) in seen:
            raise ValueError("The forecast contains a duplicate parent period.")
        seen.add((*key, day))
        if day != period_start(day, settings.frequency):
            raise ValueError(f"The forecast date {day} is not aligned to its frequency.")
        last = advance(day, settings.frequency) - timedelta(days=1)
        if last < settings.start_date or day > settings.end_date:
            continue
        lower, upper = max(day, settings.start_date), min(last, settings.end_date)
        days = [lower + timedelta(days=index) for index in range((upper - lower).days + 1)]
        available = child_weights[key]
        if settings.customer_weight == "equal":
            available = {child: Decimal(1) for child in available}
        weights_by_day = {}
        for child, value in available.items():
            daily = {
                current: (
                    weekday_weights[(*key, child)][current.weekday()]
                    if settings.day_weight == "historical_weekday"
                    else Decimal(1)
                )
                for current in days
            }
            denominator = sum(daily.values())
            if denominator <= 0:
                raise ValueError(f"Unavailable weekday weights for {key}, {child}.")
            weights_by_day.update({(current, child): value * weight / denominator for current, weight in daily.items()})
        quantity = Decimal(str(row["forecast_quantity"]))
        parts = apportion(quantity, weights_by_day, settings.precision)
        for (current, child), amount in parts.items():
            identity = {name: row[name] for name in parent_keys}
            customer_rows.append(
                {
                    "date": current,
                    "facility_id": child,
                    **identity,
                    "quantity": amount,
                    "parent_date": day,
                    "allocation_method": settings.customer_weight,
                }
            )
            if distributor_allocation is None:
                continue
            active = [
                mapping
                for mapping in allocations[child, row["product_id"]]
                if table_date(mapping["effective_from"])
                <= current
                <= table_date(mapping.get("effective_to") or date.max)
            ]
            shares: dict[tuple[Scalar], Decimal] = {}
            for mapping in active:
                distributor = mapping["distributor_id"]
                if distributor is not None and not isinstance(distributor, str | int | float | Decimal | date):
                    raise TypeError("Distributor allocation requires a scalar distributor identifier.")
                shares[distributor,] = Decimal(str(mapping["share_pct"]))
            if len(shares) != len(active) or not Decimal("99.99") <= sum(shares.values()) <= Decimal("100.01"):
                raise ValueError(
                    f"Invalid active distributor allocation for {child}, {row['product_id']} on {current}."
                )
            for (distributor,), allocated in apportion(amount, shares, settings.precision).items():
                distributor_totals[current, distributor, *key, day] += allocated
        parent_checks.append(
            {
                "date": day,
                **{name: row[name] for name in parent_keys},
                "quantity": sum(parts.values()),
                "delta": Decimal(0),
            }
        )
    tables = {"daily_customer_demand": frame_rows(customer_rows, ("quantity",))}
    if distributor_allocation is not None:
        distributor_rows = []
        for key, value in sorted(distributor_totals.items()):
            day, facility, *parent, original = key
            distributor_rows.append(
                {
                    "date": day,
                    "facility_id": facility,
                    **dict(zip(parent_keys, parent, strict=True)),
                    "quantity": value,
                    "parent_date": original,
                    "allocation_method": "distributor_share",
                }
            )
        tables["daily_distributor_demand"] = frame_rows(distributor_rows, ("quantity",))
    return DemandResult(tables, {"conservation": parent_checks})


def estimate_allocation(
    sales: pl.DataFrame,
    start_date: date,
    end_date: date,
) -> DemandResult:
    """Estimate distributor shares from positive covered sales volumes."""
    totals: defaultdict[Key, defaultdict[Key, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for row in sales.iter_rows(named=True):
        if start_date <= row["date"] <= end_date:
            current = totals[row["customer_id"], row["product_id"], row["unit"]]
            current[row["distributor_id"],] += max(Decimal(0), Decimal(str(row["quantity"])))
    output, open_items = [], []
    for (customer, product, unit), parts in sorted(totals.items()):
        if sum(parts.values()) <= 0:
            open_items.append(
                {
                    "customer_id": customer,
                    "product_id": product,
                    "unit": unit,
                    "required_input": "Positive sales or approved equal shares.",
                }
            )
            continue
        for (distributor,), share in apportion(Decimal(100), parts, 8).items():
            output.append(
                {
                    "customer_id": customer,
                    "product_id": product,
                    "unit": unit,
                    "distributor_id": distributor,
                    "share_pct": share,
                    "effective_from": end_date + timedelta(days=1),
                }
            )
    return DemandResult({"map_distributor_allocation": frame_rows(output, ("share_pct",))}, {"open_items": open_items})
