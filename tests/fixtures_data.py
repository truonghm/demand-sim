"""Read-only demo inputs and independent control values."""

import csv
from collections import defaultdict
from collections.abc import Iterator
from datetime import date
from pathlib import Path

from tests.planning_http import Json

SEED = Path(__file__).resolve().parents[1] / "fixtures" / "seed-42"
BASELINE = SEED / "E10" / "baseline_history"
INVALID_DELIVERY = SEED / "E11" / "incoming_delivery"
DELIVERY = SEED / "clean" / "incoming_delivery"
BASELINE_TABLES = (
    "dim_product", "dim_facility", "dim_calendar", "ref_unit", "map_unit_conversion",
    "coverage", "fact_sales_out", "map_distributor_allocation", "map_supply_route",
    "cfg_shipping", "cfg_inventory_policy", "fact_stock_snapshot", "fact_open_order",
)

SELECTED_PRODUCTS = tuple(f"SKU-{number:03}" for number in range(1, 21))
FORECAST_MONTHS = ("2026-01-01", "2026-02-01", "2026-03-01")
SALES_EXPECTATIONS = {
    "baseline": (202_861, 6_877_978, "2025-12"),
    "incoming": (12_874, 427_500, "2026-03"),
    "combined": (215_735, 7_305_478, "2026-03"),
}
COVERED_CONTROL_COUNTS = {BASELINE: 4_260, DELIVERY: 264}


def csv_rows(path: Path) -> Iterator[dict[str, str]]:
    """Read fixture records without changing the source file."""
    with path.open(encoding="utf-8", newline="") as source:
        yield from csv.DictReader(source)


def check_fixture_paths() -> None:
    """Read the required CSV headers before the first API call."""
    required = [BASELINE / f"{table}.csv" for table in BASELINE_TABLES]
    required.extend((
        BASELINE / "control_sales_out.csv", INVALID_DELIVERY / "fact_sales_out.csv",
        DELIVERY / "fact_sales_out.csv", DELIVERY / "control_sales_out.csv",
        DELIVERY / "coverage.csv", DELIVERY / "map_distributor_allocation.csv",
    ))
    for path in required:
        with path.open(encoding="utf-8", newline="") as source:
            assert next(csv.reader(source), None), f"Empty fixture {path}"


def covered_months(directory: Path) -> set[tuple[str, str, str]]:
    """Join fixture coverage and allocation on customer, product and active dates."""
    coverage = defaultdict(list)
    for row in csv_rows(directory / "coverage.csv"):
        key = row["customer_id"], row["product_id"]
        coverage[key].append((row["effective_from"], row["effective_to"] or date.max.isoformat()))

    covered = set()
    for row in csv_rows(directory / "map_distributor_allocation.csv"):
        key = row["customer_id"], row["product_id"]
        for start, end in coverage[key]:
            start = max(start, row["effective_from"])
            end = min(end, row["effective_to"] or date.max.isoformat())
            if start > end:
                continue
            year, month = int(start[:4]), int(start[5:7])
            last_month = int(end[:4]), int(end[5:7])
            while (year, month) <= last_month:
                covered.add((row["distributor_id"], row["product_id"], f"{year:04}-{month:02}"))
                year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return covered


def controls(directory: Path) -> Iterator[Json]:
    """Select independent control totals for months with observed coverage."""
    covered = covered_months(directory)
    for row in csv_rows(directory / "control_sales_out.csv"):
        if (row["distributor_id"], row["product_id"], row["date"][:7]) not in covered:
            continue
        yield {
            "table_name": "fact_sales_out",
            "measure": "quantity",
            "filters": {"distributor_id": row["distributor_id"], "product_id": row["product_id"]},
            "period": {"start_date": row["date"], "frequency": "month"},
            "unit": row["unit"],
            "expected": row["expected_quantity"],
            "tolerance": "0",
        }
