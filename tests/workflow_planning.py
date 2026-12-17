"""Workflow B for forecasting and comparing replenishment policies over HTTP."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from math import isfinite

import pytest

from tests.fixtures_data import FORECAST_MONTHS, SELECTED_PRODUCTS
from tests.planning_http import Json, PlanningHttp
from tests.workflows_data import ALLOCATION, SALES, Baseline

MODEL = {"frequency": "month", "method": "auto_arima", "season_length": 12, "fallback": "naive"}
SIMULATION_START = "2026-01-01"
SIMULATION_DAYS = 90
PRECISION = 8
QUANTUM = Decimal("0.00000001")
type Cell = tuple[str, str, str, str]


def result_version(manifest: Json, table: str) -> str:
    """Resolve a named table to its published result version."""
    return manifest["tables"][table]["version_id"]


def evaluate(api: PlanningHttp, history: str, group_by: list[str]) -> None:
    """Check comparable held-out observations and the product naive benchmark."""
    _, result = api.job(
        "/v1/forecasts/evaluate",
        {"history": history},
        {
            **MODEL, "group_by": group_by, "horizon": 12, "evaluation_group_by": ["product_id"],
            "training_start": "2022-01-01", "training_end": "2024-12-31",
            "evaluation_start": "2025-01-01", "evaluation_end": "2025-12-31", "benchmark": "naive",
        },
    )
    overall = result["diagnostics"]["overall"]
    assert overall["sample_count"] == 240
    assert Decimal(overall["evaluated_volume"]) == 1_757_199
    if group_by == ["product_id"]:
        scores = list(api.rows(result_version(result, "fact_forecast_accuracy"), product_id="SKU-001", method="naive"))
        assert len(scores) == 1
        assert scores[0]["sample_count"] == 12
        assert float(scores[0]["mae"]) == pytest.approx(9_866 / 12, abs=0.000001, rel=0)


def allocate(api: PlanningHttp, forecast: str, versions: Json, expected: dict[tuple[str, str], Decimal]) -> str:
    """Check both daily allocations preserve each monthly forecast quantity."""
    allocated = api.post(
        "/v1/demand/disaggregate",
        {
            "inputs": {
                "fact_forecast": forecast, "history": versions[SALES], ALLOCATION: versions[ALLOCATION],
                "dim_calendar": versions["dim_calendar"],
            },
            "settings": {
                "weight_start": "2025-01-01", "weight_end": "2025-12-31",
                "customer_weight": "historical_volume", "day_weight": "uniform",
                "start_date": SIMULATION_START, "end_date": "2026-03-31", "precision": PRECISION,
            },
        },
    )
    days = {
        (date.fromisoformat(SIMULATION_START) + timedelta(days=offset)).isoformat()
        for offset in range(SIMULATION_DAYS)
    }
    for table in ("daily_customer_demand", "daily_distributor_demand"):
        totals: defaultdict[tuple[str, str], Decimal] = defaultdict(Decimal)
        keys = set()
        for row in api.rows(result_version(allocated, table)):
            key = row["date"], row["facility_id"], row["product_id"], row["unit"]
            assert key not in keys, (table, key)
            keys.add(key)
            assert row["date"] in days and row["unit"] == "unit", row
            month = row["date"][:7] + "-01"
            quantity = Decimal(row["quantity"])
            assert quantity.is_finite() and quantity >= 0 and quantity == quantity.quantize(QUANTUM), row
            totals[row["product_id"], month] += quantity
        assert dict(totals) == expected, table
    return result_version(allocated, "daily_distributor_demand")


def check_ledger(api: PlanningHttp, result: Json) -> None:
    """Verify physical stock and the outstanding January order in one simulation."""
    movements: defaultdict[Cell, defaultdict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    open_order_receipts = []
    for row in api.rows(result_version(result, "fact_inventory_movement")):
        key = row["date"], row["facility_id"], row["product_id"], row["unit"]
        quantity = Decimal(row["signed_quantity"])
        movements[key][row["movement_type"]] += quantity
        if row.get("order_id") == "ORD-2025-12-31-A-SKU-001" and row["movement_type"] == "receipt":
            open_order_receipts.append((key, quantity))
    assert open_order_receipts == [(("2026-01-02", "A", "SKU-001", "unit"), Decimal(648))]

    opening_key = (SIMULATION_START, "A", "SKU-001", "unit")
    anchor_found = False
    days_by_series: defaultdict[tuple[str, str, str], set[str]] = defaultdict(set)
    for row in api.rows(result_version(result, "fact_inventory_projection")):
        key = row["date"], row["facility_id"], row["product_id"], row["unit"]
        series = key[1:]
        assert row["product_id"] in SELECTED_PRODUCTS and row["unit"] == "unit", row
        assert row["date"] not in days_by_series[series], key
        days_by_series[series].add(row["date"])
        opening, receipts, closing = (Decimal(row[field]) for field in ("opening", "receipts", "closing"))
        if key == opening_key:
            assert opening == 489
            anchor_found = True
        activity = movements.pop(key, {})
        assert Decimal(row["expired"]) == 0
        assert receipts == activity.get("receipt", 0), key
        assert closing >= 0, key
        assert closing == opening + receipts + activity.get("customer_shipment", 0) + activity.get("transfer_dispatch", 0), key
    assert anchor_found, "Missing January 1 opening inventory for distributor A and SKU-001"
    assert not movements, "Inventory movements without corresponding projection rows"
    horizon = {
        (date.fromisoformat(SIMULATION_START) + timedelta(days=offset)).isoformat()
        for offset in range(SIMULATION_DAYS)
    }
    stocking_series = {
        (facility, product, "unit")
        for facility in ("A", "B", "C", "D", "WH")
        for product in SELECTED_PRODUCTS
    }
    assert stocking_series <= days_by_series.keys()
    for series, days in days_by_series.items():
        assert days == horizon, series


def compare(
    api: PlanningHttp,
    inputs: Json,
    baseline: tuple[str, Json],
    candidate: tuple[str, Json],
) -> None:
    """Check comparison figures against the two independent simulation results."""
    baseline_id, baseline_metrics = baseline
    candidate_id, candidate_metrics = candidate
    result = api.post(
        "/v1/simulations/compare",
        {"inputs": {}, "settings": {"baseline_run_id": baseline_id, "candidate_run_id": candidate_id}},
    )
    assert result["changed_settings"] == {"distributor_safety_stock_days": {"baseline": 4, "candidate": 8}}
    assert result["baseline"]["inputs"] == inputs
    assert result["candidate"]["inputs"] == inputs
    for metric in ("ordered_units", "average_stock", "fill_rate", "missed_sales"):
        expected_baseline = Decimal(str(baseline_metrics[metric]))
        expected_candidate = Decimal(str(candidate_metrics[metric]))
        reported_baseline = Decimal(str(result["baseline"]["metrics"][metric]))
        reported_candidate = Decimal(str(result["candidate"]["metrics"][metric]))
        delta = Decimal(str(result["deltas"][metric]))
        tolerance = Decimal("0.000001") if metric in {"fill_rate", "average_stock"} else Decimal(0)
        assert abs(reported_baseline - expected_baseline) <= tolerance, ("baseline", metric)
        assert abs(reported_candidate - expected_candidate) <= tolerance, ("candidate", metric)
        assert abs(delta - (expected_candidate - expected_baseline)) <= tolerance, metric


def forecast_and_compare(api: PlanningHttp, baseline: Baseline) -> None:
    """Compare grains, allocate the final forecast and compare two policies."""
    versions = baseline.versions
    monthly = {}
    for group_by in (["product_id"], ["product_id", "city"]):
        aggregated = api.post(
            "/v1/grains/aggregate",
            {
                "inputs": {
                    "history": versions[SALES], "dim_facility": versions["dim_facility"],
                    "dim_calendar": versions["dim_calendar"], "coverage": versions["coverage"],
                },
                "settings": {
                    "group_by": group_by, "frequency": "month", "product_ids": SELECTED_PRODUCTS,
                    "start_date": "2022-01-01", "end_date": "2025-12-31",
                },
            },
        )
        history = result_version(aggregated, "fact_demand")
        monthly[tuple(group_by)] = history
        evaluate(api, history, group_by)

    _, forecast_result = api.job(
        "/v1/forecasts",
        {"history": monthly[("product_id",)]},
        {**MODEL, "group_by": ["product_id"], "horizon": 3},
    )
    forecast = result_version(forecast_result, "fact_forecast")
    rows = list(api.rows(forecast))
    expected_keys = {(product, month) for product in SELECTED_PRODUCTS for month in FORECAST_MONTHS}
    assert len(rows) == 60
    assert {(row["product_id"], row["date"]) for row in rows} == expected_keys
    quantities = {}
    for row in rows:
        product, month = row["product_id"], row["date"]
        quantity = Decimal(str(row["forecast_quantity"]))
        assert isfinite(quantity) and quantity >= 0 and row["unit"] == "unit", row
        quantities[product, month] = quantity.quantize(QUANTUM, rounding=ROUND_HALF_UP)
        assert row["method_used"] in {"auto_arima", "naive"}
        if row["method_used"] == "naive":
            diagnostics = forecast_result["diagnostics"]["series"]
            assert any(item["product_id"] == product and item["fallback_reason"] for item in diagnostics), row

    daily = allocate(api, forecast, versions, quantities)
    simulation_inputs = {
        table: versions[table] for table in (
            "fact_stock_snapshot", "fact_open_order", "cfg_inventory_policy",
            "cfg_shipping", "map_supply_route", "dim_facility",
        )
    }
    simulation_inputs["daily_demand"] = daily
    scenarios: list[tuple[str, Json]] = []
    for safety_days in (4, 8):
        run, result = api.job(
            "/v1/simulations",
            simulation_inputs,
            {
                "start_date": SIMULATION_START, "days": SIMULATION_DAYS, "demand_source": "forecast",
                "product_ids": SELECTED_PRODUCTS, "shortage_mode": "lost_sales", "expiry_enabled": False,
                "include_costs": False, "distributor_safety_stock_days": safety_days,
            },
        )
        check_ledger(api, result)
        scenarios.append((run, result["diagnostics"]["network_totals"]))
    baseline_scenario, candidate_scenario = scenarios
    compare(api, simulation_inputs, baseline_scenario, candidate_scenario)
