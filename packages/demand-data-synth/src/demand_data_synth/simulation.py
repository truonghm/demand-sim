"""Simulate baseline history and an incoming period using daily stock flows."""

import json
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction
from math import ceil

from . import config as cfg
from .scenario import DAY, assortments, calendar, facilities, products, requests
from .tables import PartitionedSink, RowSink

type StockKey = tuple[str, str]


@dataclass
class Stock:
    """Inventory and rolling demand for a stocked product."""

    policy: cfg.InventorySettings
    lead_days: int
    origin: str
    on_hand: int
    outstanding: int = 0
    demand: deque[int] = field(default_factory=lambda: deque(maxlen=cfg.LOOKBACK_DAYS))


@dataclass(frozen=True)
class Delivery:
    """Firm quantity dispatched for one replenishment order."""

    id: str
    origin: str
    destination: str
    product: str
    quantity: int
    due: date


def settings(sink: RowSink, seed: int, start: date, end: date) -> None:
    """Export the effective scenario constants in a machine-independent form."""
    sink.add("run_settings", "seed", seed)
    bounds = {"START_DATE": start, "END_DATE": end}
    for name, value in sorted(vars(cfg).items()):
        if name.isupper() and not name.startswith("_") and not name.endswith("_PATH"):
            sink.add("run_settings", name, json.dumps(bounds.get(name, value), default=str, sort_keys=True))


def review(
    sink: RowSink, today: date, key: StockKey, stock: Stock, network: dict[StockKey, Stock],
    queue: dict[date, list[Delivery]], dispatches: Counter[StockKey],
) -> int:
    """Review stock after daily demand and dispatch as much as the source can supply."""
    destination, product = key
    policy = stock.policy
    if len(stock.demand) == cfg.LOOKBACK_DAYS:
        days = len(stock.demand)
        total = sum(stock.demand)
    else:
        days, total = 0, 0
    rate = Fraction(total, days) if days else Fraction(policy.initial_daily_demand)
    protection = stock.lead_days + policy.review_period_days - 1
    position = stock.on_hand + stock.outstanding - rate * protection
    safety = rate * policy.safety_stock_days
    coverage = rate * policy.coverage_days
    raw = max(Fraction(0), safety + coverage - position) if position <= safety else Fraction(0)
    ordered = 0
    dispatched = 0
    order_id = None
    due = today + DAY * stock.lead_days
    decision_id = f"REV-{today}-{destination}-{product}"
    if raw:
        ordered = ceil(max(raw, policy.minimum_order_quantity) / policy.order_multiple) * policy.order_multiple
        order_id = f"ORD-{today}-{destination}-{product}"
        dispatched = ordered
        if stock.origin != "FAC":
            source_key = (stock.origin, product)
            source = network[source_key]
            dispatched = min(ordered, source.on_hand)
            source.on_hand -= dispatched
            dispatches[source_key] += dispatched
        if dispatched:
            queue[due].append(Delivery(order_id, stock.origin, destination, product, dispatched, due))
            stock.outstanding += dispatched
            sink.add(
                "dispatches", order_id, 1, today, stock.origin, destination, product, dispatched, "unit", due,
            )
    sink.add(
        "order_decisions", decision_id, today, stock.origin, destination, product, "unit", due, days, total,
        stock.on_hand, stock.outstanding - dispatched, protection,
        float(position), float(safety), float(coverage), float(raw),
        ordered, dispatched, ordered - dispatched, order_id,
    )
    return ordered


def generate(seed: int, sink: PartitionedSink) -> None:
    """Stream one continuous simulation through the incoming period to the sink."""
    settings(sink.baseline, seed, cfg.START_DATE, cfg.HISTORY_END_DATE)
    settings(sink.incoming, seed, cfg.INCOMING_START_DATE, cfg.END_DATE)
    catalog = products(sink, seed)
    customers = facilities(sink, seed)
    listings = assortments(sink, seed, customers, catalog)
    ownership = {distributor.code: distributor.ownership for distributor in cfg.DISTRIBUTORS}
    routes = [
        (distributor, "WH", lead, cfg.DISTRIBUTOR_POLICY)
        for distributor, lead in zip(ownership, cfg.DISTRIBUTOR_LEAD_DAYS, strict=True)
    ]
    routes.append(("WH", "FAC", cfg.FACTORY_LEAD_DAYS, cfg.WAREHOUSE_POLICY))
    network: dict[StockKey, Stock] = {}
    for destination, origin, lead, policy in routes:
        for product in catalog:
            opening = policy.initial_daily_demand * policy.initial_stock_days if product.launch == cfg.START_DATE else 0
            network[destination, product.id] = Stock(policy, lead, origin, opening)
            sink.baseline.add("opening_stock", cfg.START_DATE, destination, product.id, "unit", opening)
            sink.add("map_supply_route", origin, destination, product.id, 1)
            sink.add("cfg_shipping", origin, destination, product.id, cfg.START_DATE, None, lead, 0, 0)
            sink.add(
                "cfg_inventory_policy", destination, product.id, cfg.START_DATE, None, "periodic",
                policy.safety_stock_days, policy.coverage_days, policy.review_period_days,
                policy.minimum_order_quantity, policy.order_multiple, policy.initial_daily_demand,
                policy.initial_stock_days,
            )

    queue: dict[date, list[Delivery]] = defaultdict(list)
    monthly_in: Counter[StockKey] = Counter()
    monthly_out: Counter[StockKey] = Counter()
    lifecycle = {product.id: product for product in catalog}
    for today, calendar_factor in calendar(sink):
        daily = sink.for_date(today)
        opening = {key: stock.on_hand for key, stock in network.items()}
        if today == cfg.INCOMING_START_DATE:
            for (facility, product), quantity in opening.items():
                daily.add("opening_stock", today, facility, product, "unit", quantity)
        received: Counter[StockKey] = Counter()
        shipped: Counter[StockKey] = Counter()
        dispatches: Counter[StockKey] = Counter()
        distributor_demand: Counter[StockKey] = Counter()
        warehouse_demand: Counter[str] = Counter()

        for delivery in queue.pop(today, []):
            key = (delivery.destination, delivery.product)
            stock = network[key]
            stock.on_hand += delivery.quantity
            stock.outstanding -= delivery.quantity
            received[key] += delivery.quantity
            daily.add(
                "receipts", delivery.id, 1, today, delivery.origin, delivery.destination,
                delivery.product, delivery.quantity, "unit",
            )
            if delivery.destination in ownership:
                monthly_in[key] += delivery.quantity
                daily.add(
                    "fact_sales_in", delivery.id, 1, today, delivery.origin, delivery.destination,
                    delivery.product, delivery.quantity, "unit", delivery.id,
                    int(ownership[delivery.destination] == "company-owned"),
                )

        for index, request in enumerate(requests(today, calendar_factor, listings), 1):
            listing = request.assortment
            distributor = listing.sourcing.choices(listing.sources, weights=listing.shares)[0]
            customer = listing.customer.id
            product = listing.product.id
            key = (distributor, product)
            stock = network[key]
            requested = request.quantity * request.factor
            sold_packs = min(request.quantity, stock.on_hand // request.factor)
            sold = sold_packs * request.factor
            stock.on_hand -= sold
            distributor_demand[key] += requested
            shipped[key] += sold
            request_id = f"REQ-{today}-{index:04}"
            daily.add(
                "customer_requests", request_id, today, distributor, customer, product,
                request.quantity, request.unit, requested, sold, requested - sold, request.event_id,
            )
            if sold:
                monthly_out[key] += sold
                daily.add(
                    "fact_sales_out", request_id, 1, today, distributor, customer, product,
                    sold_packs, request.unit, request_id,
                )

        for key, stock in network.items():
            facility, product = key
            sku = lifecycle[product]
            if facility == "WH":
                stock.demand.append(warehouse_demand[product])
            else:
                stock.demand.append(distributor_demand[key])
            days_since_start = (today - cfg.START_DATE).days
            if sku.launch <= today <= sku.last_selling and days_since_start % stock.policy.review_period_days == 0:
                ordered = review(daily, today, key, stock, network, queue, dispatches)
                if facility in ownership:
                    warehouse_demand[product] += ordered

        for key, stock in network.items():
            facility, product = key
            daily.add("fact_stock_snapshot", today, facility, product, "unit", stock.on_hand)
            daily.add(
                "daily_stock_ledger", today, facility, product, "unit", opening[key], received[key],
                shipped[key], dispatches[key], stock.on_hand, stock.outstanding,
            )
            if facility in ownership:
                daily.add(
                    "fact_distributor_balance", today, facility, product, "unit",
                    received[key], shipped[key], stock.on_hand,
                )
            if (today + DAY).month != today.month:
                month = today.replace(day=1)
                daily.add("control_stock", month, facility, product, "unit", stock.on_hand)
                if facility in ownership:
                    daily.add("control_sales_out", month, facility, product, "unit", monthly_out.pop(key, 0))
                    daily.add("control_sales_in", month, facility, product, "unit", monthly_in.pop(key, 0))
        if today in (cfg.HISTORY_END_DATE, cfg.END_DATE):
            for due, deliveries in sorted(queue.items()):
                for delivery in deliveries:
                    daily.add(
                        "fact_open_order", delivery.id, 1, delivery.origin, delivery.destination,
                        delivery.product, delivery.quantity, "unit", due, "in_transit",
                    )
