"""Deterministic replenishment policies and daily physical stock ledger."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from graphlib import CycleError, TopologicalSorter
from typing import Literal, TypedDict

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

type Cell = str | int | float | bool | Decimal | date | None
type Value = Cell | Sequence[Value] | Mapping[str, Value] | Mapping[str | None, Decimal]
type Row = dict[str, Cell]
type Index = defaultdict[tuple[Cell, ...], list[Row]]
type Series = tuple[str, str, str]
ZERO = Decimal(0)
QUANTITY = pl.Decimal(28, 8)
QUANTUM = Decimal("0.00000001")


class Settings(BaseModel):
    """Shared strict calculation settings."""

    model_config = ConfigDict(extra="forbid")


class SimulationSettings(Settings):
    """Configure dates, demand, supply and available inventory features."""

    start_date: date
    days: int = Field(gt=0)
    demand_source: Literal["forecast", "history", "historical", "plan"] = "forecast"
    lookback_days: int = Field(28, gt=0)
    supply_mode: Literal["unlimited", "constrained"] = "unlimited"
    shortage_mode: Literal["lost_sales", "backorder"] = "lost_sales"
    expiry_enabled: bool = False
    include_costs: bool = False
    tail_policy: Literal["repeat_last", "error"] = "repeat_last"
    product_ids: list[str] | None = None
    facilities: list[str] | None = None
    distributor_safety_stock_days: int | None = Field(None, ge=0)


class ReplenishmentSettings(Settings):
    """Configure the policy for one order review."""

    lead_time: int = Field(ge=1)
    review_period_days: int = Field(1, ge=1)
    safety_stock_days: int = Field(ge=0)
    coverage_days: int = Field(ge=0)
    minimum_order_quantity: Decimal = Field(ZERO, ge=0)
    order_multiple: Decimal = Field(Decimal(1), gt=0)


@dataclass(frozen=True)
class SimulationResult:
    """Named planning tables and diagnostics for one calculation."""

    tables: dict[str, pl.DataFrame]
    diagnostics: dict[str, Value] = field(default_factory=dict)


@dataclass
class Batch:
    """Inventory counted physically and available on or after its release date."""

    quantity: Decimal
    available: date
    expiry: date | None = None
    batch_id: str | None = None


@dataclass
class Stock:
    """Mutable per-series stock state inside a single simulation."""

    batches: list[Batch] = field(default_factory=list)
    outstanding: Decimal = ZERO
    backlog: Decimal = ZERO

    @property
    def physical(self) -> Decimal:
        """Return physical inventory including incubating stock."""
        return sum((batch.quantity for batch in self.batches), ZERO)

    def usable(self, day: date) -> Decimal:
        """Return physical inventory available for fulfillment today."""
        return sum((batch.quantity for batch in self.batches if batch.available <= day), ZERO)

    def issue(self, requested: Decimal, day: date) -> list[Batch]:
        """Issue portions of the earliest expiring available batches."""
        remaining = requested
        portions = []
        for batch in sorted(
            self.batches, key=lambda batch: (batch.expiry or date.max, batch.available, batch.batch_id or "")
        ):
            if batch.available > day or remaining <= 0:
                continue
            issued = min(batch.quantity, remaining)
            batch.quantity -= issued
            remaining -= issued
            if issued:
                portions.append(Batch(issued, batch.available, batch.expiry, batch.batch_id))
        self.batches = [batch for batch in self.batches if batch.quantity]
        return portions


@dataclass(frozen=True)
class Receipt:
    """A confirmed quantity due at the start of a simulated day."""

    order_id: str
    line_id: str
    destination: Series
    quantity: Decimal
    batch: Batch | None = None
    source: str | None = None


def quantity(value: Cell) -> Decimal:
    """Convert a physical or monetary value to exact decimal arithmetic."""
    return Decimal(str(value))


def frame(rows: list[Row], decimals: tuple[str, ...] = ()) -> pl.DataFrame:
    """Convert ledger rows to a Polars table with exact quantity columns."""
    if not rows:
        return pl.DataFrame()
    for row in rows:
        for name in decimals:
            if row.get(name) is not None:
                row[name] = quantity(row[name]).quantize(QUANTUM, rounding=ROUND_HALF_UP)
    return pl.DataFrame(rows, infer_schema_length=None, schema_overrides={name: QUANTITY for name in decimals})


def calculate_safety_stock(mean_daily_demand: Decimal, safety_days: int) -> Decimal:
    """Return safety units for a nonnegative daily demand and number of days."""
    if mean_daily_demand < 0 or safety_days < 0:
        raise ValueError("Safety stock requires nonnegative daily demand and safety days.")
    return mean_daily_demand * safety_days


class StockCoverage(TypedDict):
    """Usable stock coverage and the reason for an undefined value."""

    coverage_days: Decimal | None
    coverage_reason: str | None


class Replenishment(StockCoverage):
    """Calculated measures for one replenishment decision."""

    protection_days: int
    stock_position: Decimal
    projected_available: Decimal
    safety_quantity: Decimal
    coverage_quantity: Decimal
    raw_quantity: Decimal
    order_quantity: Decimal


class Review(Replenishment):
    """A replenishment decision with its route and receipt date."""

    lead_time: int
    origin_id: str
    destination_id: str
    due_date: date


def calculate_stock_coverage(closing_usable: Decimal, mean_daily_demand: Decimal) -> StockCoverage:
    """Return days of usable stock or a reason when daily demand is zero."""
    if closing_usable < 0 or mean_daily_demand < 0:
        raise ValueError("Stock coverage requires nonnegative stock and daily demand.")
    return {
        "coverage_days": closing_usable / mean_daily_demand if mean_daily_demand else None,
        "coverage_reason": None if mean_daily_demand else "zero_demand",
    }


def calculate_service_level(requested: Decimal, same_day_fulfilled: Decimal) -> Decimal | None:
    """Return the same-day customer fill rate as a proportion."""
    if requested < 0 or not 0 <= same_day_fulfilled <= requested:
        raise ValueError("Same-day fulfillment must be between zero and requested demand.")
    return same_day_fulfilled / requested if requested else None


def calculate_replenishment(
    settings: ReplenishmentSettings,
    *,
    usable_closing: Decimal,
    backlog: Decimal = ZERO,
    incubating: Decimal = ZERO,
    outstanding: Decimal = ZERO,
    protection_demand: list[Decimal],
    coverage_demand: list[Decimal],
    historical_mean: Decimal | None = None,
) -> Replenishment:
    """Calculate order units and retain components of the stock position."""
    window = settings.lead_time + settings.review_period_days - 1
    if len(protection_demand) != window or len(coverage_demand) != settings.coverage_days:
        raise ValueError("The demand windows must match the effective replenishment policy.")
    projected = usable_closing - backlog - sum(protection_demand)
    position = projected + incubating + outstanding
    daily_rate = historical_mean if historical_mean is not None else sum(protection_demand, ZERO) / window
    safety = calculate_safety_stock(daily_rate, settings.safety_stock_days)
    coverage = historical_mean * settings.coverage_days if historical_mean is not None else sum(coverage_demand, ZERO)
    raw = max(ZERO, safety + coverage - position) if position <= safety else ZERO
    order = (
        (
            (max(raw, settings.minimum_order_quantity) / settings.order_multiple).to_integral_value(
                rounding=ROUND_CEILING
            )
            * settings.order_multiple
        )
        if raw
        else ZERO
    )
    return {
        "protection_days": window,
        "projected_available": projected,
        "stock_position": position,
        "safety_quantity": safety,
        "coverage_quantity": coverage,
        "raw_quantity": raw,
        "order_quantity": order,
        **calculate_stock_coverage(usable_closing, daily_rate),
    }


def _rows(frame: pl.DataFrame | None) -> list[Row]:
    if frame is None:
        return []
    rows = frame.to_dicts()
    for row in rows:
        for column in ("date", "due_date", "effective_from", "effective_to", "expiry_date", "available_date"):
            value = row.get(column)
            if isinstance(value, str):
                row[column] = date.fromisoformat(value)
    return rows


def _checked[T](value: Cell, expected: type[T]) -> T:
    if not isinstance(value, expected):
        raise ValueError(f"Expected {expected.__name__} in a simulation table, got {value!r}.")
    return value


def _optional[T](value: Cell, expected: type[T]) -> T | None:
    return None if value is None else _checked(value, expected)


def _series(row: Row, site: str = "facility_id") -> Series:
    return _checked(row[site], str), _checked(row["product_id"], str), _checked(row["unit"], str)


def _active(rows: list[Row], day: date) -> Row | None:
    active = [
        row
        for row in rows
        if _checked(row.get("effective_from") or date.min, date)
        <= day
        <= _checked(row.get("effective_to") or date.max, date)
    ]
    if len(active) > 1:
        raise ValueError(f"Multiple active policy or cost records on {day}.")
    return active[0] if active else None


def _identity(day: date, key: Series) -> Row:
    return dict(date=day, facility_id=key[0], product_id=key[1], unit=key[2])


def _index(tables: dict[str, pl.DataFrame], role: str, keys: tuple[str, ...]) -> Index:
    result: Index = defaultdict(list)
    for row in _rows(tables.get(role)):
        result[tuple(row[name] for name in keys)].append(row)
    return result


def simulate_supply_chain(
    opening: pl.DataFrame,
    daily_demand: pl.DataFrame,
    settings: SimulationSettings,
    *,
    references: dict[str, pl.DataFrame] | None = None,
) -> SimulationResult:
    """Simulate receipts, customer activity and peer transfers for each day."""
    tables = references or {}
    start = settings.start_date
    last = start + timedelta(days=settings.days - 1)
    preceding = start - timedelta(days=1)
    selected_products = set(settings.product_ids or [])
    selected_facilities = set(settings.facilities or [])
    states: dict[Series, Stock] = {}
    products = {row["product_id"]: row for row in _rows(tables.get("dim_product"))}
    facilities = {row["facility_id"]: row["facility_type"] for row in _rows(tables.get("dim_facility"))}
    batches = _index(tables, "fact_stock_batch", ("facility_id", "product_id", "unit"))
    for row in _rows(opening):
        facility, product, unit = row["facility_id"], row["product_id"], row["unit"]
        if row["date"] != preceding or (selected_products and product not in selected_products):
            continue
        if selected_facilities and facility not in selected_facilities:
            continue
        key = _series(row)
        amount = quantity(row["closing_quantity"])
        if amount < 0 or key in states:
            raise ValueError(f"Invalid or duplicate opening stock for {key}.")
        if products.get(product, {}).get("base_unit", unit) != unit:
            raise ValueError(f"Normalize opening stock for {key} to its base unit.")
        physical = [
            Batch(
                quantity(batch["quantity"]),
                _checked(batch.get("available_date") or start, date),
                _optional(batch.get("expiry_date"), date),
                _optional(batch.get("batch_id"), str),
            )
            for batch in batches[key]
            if batch["date"] == preceding
        ]
        if physical and sum(batch.quantity for batch in physical) != amount:
            raise ValueError(f"Batch amounts do not match the preceding close for {key}.")
        if not physical and amount:
            if settings.expiry_enabled:
                raise ValueError(f"Opening stock requires dated batch detail for {key}.")
            physical = [Batch(amount, start)]
        if settings.expiry_enabled and any(batch.expiry is None for batch in physical):
            raise ValueError(f"Opening stock has an unknown expiry for {key}.")
        states[key] = Stock(physical)
    if not states:
        raise ValueError("No opening stock matches the preceding close and selection.")
    demand: defaultdict[Series, dict[date, Decimal]] = defaultdict(dict)
    for row in _rows(daily_demand):
        if (
            selected_products
            and row["product_id"] not in selected_products
            or selected_facilities
            and row["facility_id"] not in selected_facilities
        ):
            continue
        key = _series(row)
        day = _checked(row["date"], date)
        if key not in states:
            if start <= day <= last:
                raise ValueError(f"Missing preceding closing stock for demand series {key}.")
            continue
        value = quantity(row["quantity"])
        if value < 0 or day in demand[key]:
            raise ValueError(f"Negative or duplicate demand on {row['date']} for {key}.")
        demand[key][day] = value
    horizon = [start + timedelta(days=index) for index in range(settings.days)]
    historic: dict[Series, Decimal] = {}
    historical = settings.demand_source in {"history", "historical"}
    for key, values in demand.items():
        if not values:
            continue
        if historical:
            expected = [start - timedelta(days=offset) for offset in range(1, settings.lookback_days + 1)]
            if any(day not in values for day in expected):
                raise ValueError(f"The historical lookback has missing demand for {key}.")
            historic[key] = sum((values[day] for day in expected), ZERO) / settings.lookback_days
        else:
            for day in horizon:
                if day not in values:
                    raise ValueError(f"Missing demand on {day} for {key}.")
    by_destination = _index(tables, "map_supply_route", ("destination_id", "product_id"))
    policies = _index(tables, "cfg_inventory_policy", ("facility_id", "product_id"))
    shipping = _index(tables, "cfg_shipping", ("origin_id", "destination_id", "product_id"))
    route_by_key: dict[Series, Series] = {}
    graph: TopologicalSorter[Series] = TopologicalSorter()
    upstream = set()
    for key in sorted(states):
        graph.add(key)
        facility, product, unit = key
        routes = sorted(by_destination[facility, product], key=lambda route: _checked(route["priority"], int))
        if not routes:
            if any(row["replenishment_method"] != "none" for row in policies[facility, product]):
                raise ValueError(f"No supply route for replenished series {key}.")
            continue
        route = routes[0]
        if len(routes) > 1 and routes[1]["priority"] == route["priority"]:
            raise ValueError(f"Ambiguous supply routes for {key}.")
        source = _checked(route["origin_id"], str), product, unit
        if source == key or (facilities and route["origin_id"] not in facilities):
            raise ValueError(f"Invalid route origin for {key}.")
        if source not in states and (not facilities or facilities.get(source[0]) != "factory"):
            raise ValueError(f"Missing selected stock for internal source {source}.")
        route_by_key[key] = source
        if source in states:
            graph.add(key, source)
            upstream.add(source)
    try:
        review_keys = list(reversed(tuple(graph.static_order())))
    except CycleError as error:
        raise ValueError("Selected supply routes contain a cycle.") from error
    for key in states:
        if not demand[key] and (key not in upstream or facilities.get(key[0]) in {"customer", "distributor"}):
            raise ValueError(f"No daily demand for selected end series {key}.")
    receipts: defaultdict[date, list[Receipt]] = defaultdict(list)
    orders: list[Row] = []
    open_keys = set()
    for row in _rows(tables.get("fact_open_order")):
        destination = row["destination_id"], row["product_id"], row["unit"]
        if destination not in states:
            continue
        key = _series(row, "destination_id")
        order_key = _checked(row["order_id"], str), _checked(row["line_id"], str)
        amount = quantity(row["quantity"])
        due = _checked(row["due_date"], date)
        if (
            order_key in open_keys
            or amount <= 0
            or due < start
            or row["status"] not in {"ordered", "processing", "in_transit"}
        ):
            raise ValueError(f"Invalid or duplicate opening order line {order_key}.")
        open_keys.add(order_key)
        states[key].outstanding += amount
        receipts[due].append(Receipt(*order_key, key, amount, source=_optional(row["origin_id"], str)))
        orders.append(
            {
                **row,
                "date": preceding,
                "opening_order": True,
                "confirmed_quantity": amount,
                "unconfirmed_quantity": ZERO,
            }
        )
    warnings: set[str] = set()
    downstream_requests: defaultdict[Series, dict[date, Decimal]] = defaultdict(dict)

    def planned(key: Series, day: date, downstream_rate: Decimal) -> Decimal:
        if historical:
            demand_today = historic.get(key, ZERO)
        elif not demand[key]:
            demand_today = ZERO
        elif day in demand[key]:
            demand_today = demand[key][day]
        elif day > max(demand[key]) and settings.tail_policy == "repeat_last":
            demand_today = demand[key][max(demand[key])]
            warnings.add("Repeated the last forecast value after an available demand window.")
        else:
            raise ValueError(f"Missing demand for {key} on {day}.")
        return demand_today + downstream_rate

    def arrival(receipt: Receipt, day: date) -> Batch:
        if receipt.batch is not None:
            return receipt.batch
        product = products.get(receipt.destination[1], {})
        shelf = None
        if settings.expiry_enabled:
            shelf = _optional(product.get("shelf_life_days"), int)
            if shelf is None or shelf <= 0:
                raise ValueError(f"Receipts require a positive declared shelf life for {receipt.destination}.")
        return Batch(
            receipt.quantity,
            day + timedelta(days=_checked(product.get("incubation_days") or 0, int)),
            day + timedelta(days=shelf) if shelf is not None else None,
            f"{receipt.order_id}:{receipt.line_id}",
        )

    ledger: list[Row] = []
    fulfillment: list[Row] = []
    movements: list[Row] = []
    decisions: list[Row] = []
    cost_index = _index(tables, "fact_product_value", ("facility_id", "product_id"))
    storage_index = _index(tables, "cfg_storage_cost", ("facility_id", "product_id"))
    charge_index = _index(tables, "cfg_planned_cost", ("facility_id", "product_id"))
    transport_index = _index(tables, "cfg_transport_cost", ("origin_id", "destination_id", "product_id"))
    currencies = {row["currency"]: row["decimal_places"] for row in _rows(tables.get("ref_currency"))}
    costs = []
    ordered_units = ZERO
    sequence = 0
    keys = sorted(states)

    def movement(day: date, key: Series, kind: str, amount: Decimal, **lineage: Cell) -> None:
        if amount:
            movements.append(
                {
                    "movement_id": len(movements) + 1,
                    **_identity(day, key),
                    "movement_type": kind,
                    "signed_quantity": amount,
                    **lineage,
                }
            )

    for day_index, day in enumerate(horizon):
        opened = {key: states[key].physical for key in keys}
        expired = dict.fromkeys(keys, ZERO)
        received = dict.fromkeys(keys, ZERO)
        external_received = dict.fromkeys(keys, ZERO)
        dispatched = dict.fromkeys(keys, ZERO)
        shipped = dict.fromkeys(keys, ZERO)
        review: dict[Series, Review] = {}
        for key in keys:
            if settings.expiry_enabled:
                state = states[key]
                expired_batches = [batch for batch in state.batches if batch.expiry and batch.expiry <= day]
                for batch in expired_batches:
                    expired[key] += batch.quantity
                    movement(day, key, "expiry", -batch.quantity, batch_id=batch.batch_id)
                state.batches = [batch for batch in state.batches if batch not in expired_batches]
        for receipt in sorted(receipts.pop(day, []), key=lambda item: (item.destination, item.order_id, item.line_id)):
            state = states[receipt.destination]
            state.outstanding -= receipt.quantity
            received[receipt.destination] += receipt.quantity
            if (receipt.source, receipt.destination[1], receipt.destination[2]) not in states:
                external_received[receipt.destination] += receipt.quantity
            batch = arrival(receipt, day)
            movement(
                day,
                receipt.destination,
                "receipt",
                receipt.quantity,
                order_id=receipt.order_id,
                batch_id=batch.batch_id,
            )
            if settings.expiry_enabled and batch.expiry and batch.expiry <= day:
                expired[receipt.destination] += receipt.quantity
                movement(
                    day,
                    receipt.destination,
                    "expiry",
                    -receipt.quantity,
                    order_id=receipt.order_id,
                    batch_id=batch.batch_id,
                )
            else:
                state.batches.append(batch)
        for key in keys:
            state = states[key]
            requested = historic.get(key, ZERO) if historical else demand[key].get(day, ZERO)
            backlog_batches = state.issue(state.backlog, day)
            backlog_filled = sum((batch.quantity for batch in backlog_batches), ZERO)
            state.backlog -= backlog_filled
            filled_batches = state.issue(requested, day)
            filled = sum((batch.quantity for batch in filled_batches), ZERO)
            shortage = requested - filled
            lost = shortage if settings.shortage_mode == "lost_sales" else ZERO
            if settings.shortage_mode == "backorder":
                state.backlog += shortage
            shipped[key] = filled + backlog_filled
            for batch in (*backlog_batches, *filled_batches):
                movement(day, key, "customer_shipment", -batch.quantity, batch_id=batch.batch_id)
            fulfillment.append(
                {
                    **_identity(day, key),
                    "requested": requested,
                    "fulfilled_today": filled,
                    "backlog_filled": backlog_filled,
                    "lost": lost,
                    "backlog_end": state.backlog,
                }
            )
        for key in review_keys:
            state = states[key]
            facility, product, _ = key
            policy = _active(policies[facility, product], day)
            if policy is None:
                if policies[facility, product] or (key in route_by_key and "cfg_inventory_policy" in tables):
                    raise ValueError(f"Missing effective inventory policy on {day} for {key}.")
                continue
            method = policy["replenishment_method"]
            if method == "none":
                continue
            interval = 1 if method == "continuous" else _checked(policy["review_period_days"], int)
            if interval <= 0:
                raise ValueError(f"Invalid review interval for {key}.")
            if day_index % interval:
                continue
            source = route_by_key.get(key)
            if source is None:
                raise ValueError(f"Missing supply source for {key}.")
            lane = _active(shipping[source[0], facility, product], day)
            if lane is None:
                raise ValueError(f"Missing effective shipping settings for {source[0]} to {facility}, {product}.")
            lead = sum(
                _checked(lane[name], int)
                for name in ("transit_days", "order_processing_days", "shipment_processing_days")
            )
            safety = _checked(policy["safety_stock_days"], int)
            if facilities.get(facility) == "distributor" and settings.distributor_safety_stock_days is not None:
                safety = settings.distributor_safety_stock_days
            policy_settings = ReplenishmentSettings.model_validate(
                dict(
                    lead_time=lead,
                    review_period_days=interval,
                    safety_stock_days=safety,
                    coverage_days=_checked(policy["coverage_days"], int),
                    minimum_order_quantity=quantity(policy["minimum_order_quantity"]),
                    order_multiple=quantity(policy["order_multiple"]),
                )
            )
            protection = lead + interval - 1
            usable = state.usable(day)
            # Future upstream requirements use the trailing daily rate of
            # order requests from downstream facilities.
            request_start = day - timedelta(days=settings.lookback_days - 1)
            review_days = min(settings.lookback_days, day_index + 1)
            downstream_rate = (
                sum((amount for when, amount in downstream_requests[key].items() if request_start <= when <= day), ZERO)
                / review_days
            )
            result = calculate_replenishment(
                policy_settings,
                usable_closing=usable,
                backlog=state.backlog,
                incubating=state.physical - usable,
                outstanding=state.outstanding,
                protection_demand=[
                    planned(key, day + timedelta(days=offset), downstream_rate) for offset in range(1, protection + 1)
                ],
                coverage_demand=[
                    planned(key, day + timedelta(days=offset), downstream_rate)
                    for offset in range(protection + 1, protection + 1 + policy_settings.coverage_days)
                ],
                historical_mean=planned(key, day, downstream_rate) if historical else None,
            )
            review[key] = {
                **result,
                "lead_time": lead,
                "origin_id": source[0],
                "destination_id": facility,
                "due_date": day + timedelta(days=lead),
            }
            if source in states:
                downstream_requests[source][day] = downstream_requests[source].get(day, ZERO) + result["order_quantity"]
        for key in keys:
            decision = review.get(key)
            if decision is None:
                continue
            decision_row: Row = {
                name: value
                for name, value in decision.items()
                if value is None or isinstance(value, str | int | float | Decimal | date)
            }
            decisions.append({**_identity(day, key), **decision_row})
            requested = decision["order_quantity"]
            if not requested:
                continue
            sequence += 1
            order_id = f"order-{sequence:09d}"
            source = route_by_key[key]
            due = decision["due_date"]
            if source in states:
                portions = states[source].issue(requested, day)
                confirmed = sum((batch.quantity for batch in portions), ZERO)
                dispatched[source] += confirmed
                for index, batch in enumerate(portions, 1):
                    movement(
                        day, source, "transfer_dispatch", -batch.quantity, order_id=order_id, batch_id=batch.batch_id
                    )
                    receipts[due].append(
                        Receipt(order_id, str(index), key, batch.quantity, batch=batch, source=source[0])
                    )
            else:
                confirmed = requested if settings.supply_mode == "unlimited" else ZERO
                if confirmed:
                    receipts[due].append(Receipt(order_id, "1", key, confirmed, source=source[0]))
            if settings.include_costs and confirmed:
                lane_cost = _active(transport_index[source[0], key[0], key[1]], day)
                generic = _active(
                    [item for item in charge_index[source[0], key[1]] if item["cost_type"] == "transport"], day
                )
                selected = lane_cost or generic
                rate = (
                    lane_cost["cost_per_base_unit"]
                    if lane_cost
                    else generic["amount_per_base_unit"]
                    if generic
                    else None
                )
                costs.append(
                    {
                        **_identity(day, source),
                        "cost_type": "transport",
                        "currency": selected["currency"] if selected else None,
                        "amount": confirmed * quantity(rate) if rate is not None else None,
                        "unpriced_quantity": ZERO if selected else confirmed,
                    }
                )
            if confirmed:
                states[key].outstanding += confirmed
            ordered_units += requested
            orders.append(
                {
                    **_identity(day, key),
                    "order_id": order_id,
                    "line_id": "1",
                    "origin_id": source[0],
                    "destination_id": key[0],
                    "quantity": requested,
                    "confirmed_quantity": confirmed,
                    "unconfirmed_quantity": requested - confirmed,
                    "due_date": due,
                    "opening_order": False,
                    "status": "confirmed" if confirmed == requested else "partial" if confirmed else "unconfirmed",
                }
            )
        for key in keys:
            state = states[key]
            close = state.physical
            if close < 0 or close != opened[key] + received[key] - expired[key] - shipped[key] - dispatched[key]:
                raise ArithmeticError(f"Physical stock failed reconciliation on {day} for {key}.")
            row = {
                **_identity(day, key),
                "opening": opened[key],
                "receipts": received[key],
                "expired": expired[key],
                "shipped": shipped[key],
                "transfer_dispatches": dispatched[key],
                "closing": close,
                "outstanding": state.outstanding,
                "usable_closing": state.usable(day),
                "stock_position": review[key]["stock_position"] if key in review else None,
                "projected_available": review[key]["projected_available"] if key in review else None,
            }
            if settings.include_costs:
                _costs(
                    key, day, row, external_received[key], costs, cost_index, storage_index, charge_index, currencies
                )
            ledger.append(row)
    return _result(
        ledger,
        fulfillment,
        orders,
        movements,
        decisions,
        costs,
        ordered_units,
        settings.days,
        warnings,
        receipts,
        currencies,
    )


def _costs(
    key: Series,
    day: date,
    row: Row,
    external_received: Decimal,
    costs: list[Row],
    value_index: Index,
    storage_index: Index,
    charge_index: Index,
    currencies: dict[Cell, Cell],
) -> None:
    pair = key[0], key[1]
    value = _active(
        [item for item in value_index[pair] if item["value_type"] == "unit_cost" and item["unit"] == key[2]], day
    )
    row["currency"] = value["currency"] if value else None
    row["stock_value"] = (
        (quantity(row["closing"]) * quantity(value["amount_per_unit"])).quantize(
            Decimal(1).scaleb(-_checked(currencies.get(value["currency"], 2), int)), rounding=ROUND_HALF_UP
        )
        if value
        else None
    )
    row["unpriced_quantity"] = ZERO if value else row["closing"]
    storage = _active(storage_index[pair], day)
    active_costs = {}
    for kind in ("storage", "handling", "procurement"):
        active_costs[kind] = _active([item for item in charge_index[pair] if item["cost_type"] == kind], day)
    for kind, basis, rate_column in (
        ("storage", "closing", "cost_per_unit_day"),
        ("handling", "receipts", "handling_per_received_unit"),
    ):
        basis_quantity = quantity(row[basis])
        if basis_quantity:
            generic = active_costs[kind]
            selected = storage or generic
            costs.append(
                {
                    **_identity(day, key),
                    "cost_type": kind,
                    "currency": selected["currency"] if selected else None,
                    "amount": basis_quantity
                    * quantity(storage[rate_column] if storage else selected["amount_per_base_unit"])
                    if selected
                    else None,
                    "unpriced_quantity": ZERO if selected else row[basis],
                }
            )
    procurement = active_costs["procurement"]
    if procurement and external_received:
        costs.append(
            {
                **_identity(day, key),
                "cost_type": "procurement",
                "currency": procurement["currency"],
                "amount": external_received * quantity(procurement["amount_per_base_unit"]),
                "unpriced_quantity": ZERO,
            }
        )


def _result(
    ledger: list[Row],
    fulfillment: list[Row],
    orders: list[Row],
    movements: list[Row],
    decisions: list[Row],
    costs: list[Row],
    ordered_units: Decimal,
    days: int,
    warnings: set[str],
    receipts: dict[date, list[Receipt]],
    currencies: dict[Cell, Cell],
) -> SimulationResult:
    totals: defaultdict[Series, defaultdict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for row, fill in zip(ledger, fulfillment, strict=True):
        key = _series(row)
        data = totals[key]
        data["requested"] += quantity(fill["requested"])
        data["fulfilled_today"] += quantity(fill["fulfilled_today"])
        data["shipped"] += quantity(row["shipped"])
        data["lost"] += quantity(fill["lost"])
        data["missed_sales"] += quantity(fill["requested"]) - quantity(fill["fulfilled_today"])
        data["stockout_days"] += int(quantity(fill["requested"]) > quantity(fill["fulfilled_today"]))
        data["closing_total"] += quantity(row["closing"])
        data["expired"] += quantity(row["expired"])
    summary: list[Row] = []
    for (facility, product, unit), data in sorted(totals.items()):
        summary.append(
            {
                "facility_id": facility,
                "product_id": product,
                "unit": unit,
                **data,
                "average_closing": data["closing_total"] / days,
                "fill_rate": calculate_service_level(data["requested"], data["fulfilled_today"]),
            }
        )
    requested = sum((data["requested"] for data in totals.values()), ZERO)
    filled = sum((data["fulfilled_today"] for data in totals.values()), ZERO)
    common_unit = len({row["unit"] for row in summary}) <= 1
    metrics: dict[str, Decimal | None] = {
        "ordered_units": ordered_units if common_unit else None,
        "average_stock": sum((data["closing_total"] for data in totals.values()), ZERO) / days if common_unit else None,
        "fill_rate": calculate_service_level(requested, filled) if common_unit else None,
        "missed_sales": requested - filled if common_unit else None,
        "costs": None,
    }
    if not common_unit:
        warnings.add("Network quantity totals are unavailable across different units.")
    cost_totals: defaultdict[str | None, Decimal] = defaultdict(Decimal)
    incomplete = False
    for row in costs:
        if row["amount"] is None:
            incomplete |= quantity(row["unpriced_quantity"]) > 0
        else:
            cost_totals[_optional(row["currency"], str)] += quantity(row["amount"])
    rounded_costs = {
        currency: amount.quantize(
            Decimal(1).scaleb(-_checked(currencies.get(currency, 2), int)), rounding=ROUND_HALF_UP
        )
        for currency, amount in cost_totals.items()
    }
    if len(rounded_costs) == 1 and not incomplete:
        metrics["costs"] = next(iter(rounded_costs.values()))
    tables = {
        "fact_inventory_projection": frame(
            ledger,
            (
                "opening",
                "receipts",
                "expired",
                "shipped",
                "transfer_dispatches",
                "closing",
                "outstanding",
                "usable_closing",
                "stock_position",
                "projected_available",
            ),
        ),
        "fact_inventory_movement": frame(movements, ("signed_quantity",)),
        "fact_replenishment_order": frame(orders, ("quantity", "confirmed_quantity", "unconfirmed_quantity")),
        "fact_demand_fulfillment": frame(
            fulfillment, ("requested", "fulfilled_today", "backlog_filled", "lost", "backlog_end")
        ),
        "fact_order_review": frame(
            decisions,
            (
                "stock_position",
                "projected_available",
                "safety_quantity",
                "coverage_quantity",
                "raw_quantity",
                "order_quantity",
                "coverage_days",
            ),
        ),
        "fact_simulation_summary": frame(
            summary,
            (
                "requested",
                "fulfilled_today",
                "shipped",
                "lost",
                "missed_sales",
                "closing_total",
                "expired",
                "average_closing",
                "fill_rate",
            ),
        ),
    }
    if costs:
        tables["fact_simulation_cost"] = frame(costs, ("amount", "unpriced_quantity"))
    return SimulationResult(
        tables,
        {
            "network_totals": metrics,
            "warnings": sorted(warnings),
            "cost_totals": rounded_costs,
            "costs_incomplete": incomplete,
            "pending_receipts": sum(map(len, receipts.values())),
        },
    )


def project_inventory(
    opening: pl.DataFrame,
    demand: pl.DataFrame,
    settings: SimulationSettings,
    *,
    receipts: pl.DataFrame | None = None,
    batches: pl.DataFrame | None = None,
    products: pl.DataFrame | None = None,
) -> SimulationResult:
    """Project physical inventory using fixed confirmed receipts."""
    references = {
        name: table
        for name, table in (
            ("fact_open_order", receipts),
            ("fact_stock_batch", batches),
            ("dim_product", products),
        )
        if table is not None
    }
    return simulate_supply_chain(opening, demand, settings, references=references)
