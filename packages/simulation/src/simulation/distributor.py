"""Period calculations for distributor stock and required inbound volume."""

from datetime import date
from decimal import Decimal
from typing import Literal

import polars as pl

from .inventory import ZERO, Settings, SimulationResult, frame, quantity


class DistributorSettings(Settings):
    """Configure period interpretation and the supply assumption."""

    supply_mode: Literal["unlimited", "constrained"] = "unlimited"
    frequency: Literal["month", "week", "day"] = "month"
    historical_daily_rate: Decimal | None = None


def _period_days(day: date, frequency: str) -> int:
    if frequency == "month":
        from calendar import monthrange

        return monthrange(day.year, day.month)[1]
    return 7 if frequency == "week" else 1


def project_distributor_stock(
    opening: pl.DataFrame,
    sales_out: pl.DataFrame,
    targets: pl.DataFrame,
    settings: DistributorSettings,
    *,
    receipts: pl.DataFrame | None = None,
) -> SimulationResult:
    """Project opening, required inbound, deliveries and sales for each period."""
    positions = {}
    for row in opening.sort("date").iter_rows(named=True):
        key = row["distributor_id"], row["product_id"], row["unit"]
        closing = quantity(row["closing_quantity"])
        if closing < 0:
            raise ValueError(f"Negative opening balance for {key}.")
        positions[key] = (row["date"], closing)
    output, warnings = [], []
    fixed = {}
    if receipts is not None:
        for row in receipts.iter_rows(named=True):
            key = row["date"], row["distributor_id"], row["product_id"], row["unit"]
            amount = quantity(row["quantity"])
            if amount < 0:
                raise ValueError(f"Negative distributor receipt for {key}.")
            fixed[key] = fixed.get(key, ZERO) + amount
    target_rows = targets.to_dicts()
    seen = set()
    for row in sales_out.sort("date", "distributor_id", "product_id").iter_rows(named=True):
        key = row["distributor_id"], row["product_id"], row["unit"]
        period = row["date"]
        if (*key, period) in seen:
            raise ValueError(f"Duplicate distributor demand for {key} in {period}.")
        seen.add((*key, period))
        if key not in positions or positions[key][0] >= period:
            raise ValueError(f"A preceding closing balance is required for {key} in {period}.")
        initial = positions[key][1]
        requested = quantity(row["sales_out"])
        if requested < 0 or settings.historical_daily_rate is not None and settings.historical_daily_rate < 0:
            raise ValueError(f"Distributor demand must be nonnegative for {key}.")
        matches = [
            target
            for target in target_rows
            if (target["distributor_id"], target["product_id"]) == key[:2]
            and target["effective_from"] <= period <= (target.get("effective_to") or date.max)
        ]
        if len(matches) != 1 or matches[0]["target_stock_days"] < 0:
            raise ValueError(f"A unique nonnegative stock target is required for {key} in {period}.")
        rate = settings.historical_daily_rate
        if rate is None:
            rate = requested / _period_days(period, settings.frequency)
        target = rate * matches[0]["target_stock_days"]
        raw = target + requested - initial
        if raw < 0:
            warnings.append(
                {"date": period, "distributor_id": key[0], "product_id": key[1], "code": "negative_required_in"}
            )
        required = max(ZERO, raw)
        if settings.supply_mode == "unlimited":
            delivered = required
        else:
            if (period, *key) not in fixed:
                raise ValueError(f"Select confirmed receipts for constrained distributor series {key} in {period}.")
            delivered = fixed[period, *key]
        actual = min(requested, initial + delivered)
        closing = initial + delivered - actual
        positions[key] = period, closing
        output.append(
            {
                "date": period,
                "distributor_id": key[0],
                "product_id": key[1],
                "unit": key[2],
                "opening": initial,
                "target_closing": target,
                "requested_in": required,
                "delivered_in": delivered,
                "requested_out": requested,
                "actual_out": actual,
                "closing": closing,
                "unmet_sales": requested - actual,
                "gap_to_target": target - closing,
            }
        )
    amounts = (
        "opening",
        "target_closing",
        "requested_in",
        "delivered_in",
        "requested_out",
        "actual_out",
        "closing",
        "unmet_sales",
        "gap_to_target",
    )
    return SimulationResult({"fact_distributor_projection": frame(output, amounts)}, {"warnings": warnings})
