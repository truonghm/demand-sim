"""Prepare configured master data and deterministic customer demand."""

import csv
import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from random import Random

from . import config as cfg
from .tables import PartitionedSink, RowSink

DAY = timedelta(days=1)


def stream(seed: int, *keys: str) -> Random:
    """Derive a stream from independent, stable keys."""
    key = json.dumps((seed, *keys), separators=(",", ":")).encode()
    return Random(int.from_bytes(hashlib.sha256(key).digest()))


@dataclass(frozen=True)
class Product:
    """Demand and packaging attributes of one product."""

    id: str
    subcategory: str
    pattern: str
    launch: date
    last_selling: date
    popularity: float
    factors: tuple[int, ...]


@dataclass(frozen=True)
class Customer:
    """Delivery location and its demand attributes."""

    id: str
    province: cfg.Province
    channel: str
    size: float


@dataclass(frozen=True)
class Promotion:
    """Inclusive dates and source event ID for an uplift."""

    id: str
    start: date
    end: date


@dataclass
class Assortment:
    """Active product at a customer with independent demand and sourcing streams."""

    customer: Customer
    product: Product
    sources: tuple[str, ...]
    shares: tuple[int, ...]
    promotions: dict[tuple[int, int], Promotion]
    demand: Random
    sourcing: Random


@dataclass(frozen=True)
class Request:
    """A generated purchase request before distributor allocation."""

    assortment: Assortment
    unit: str
    quantity: int
    factor: int
    event_id: str | None


def products(sink: RowSink, seed: int) -> list[Product]:
    """Build stable SKU identities, lifecycle and packaging records."""
    patterns = iter(
        pattern
        for pattern, count in cfg.SKU_COUNTS_BY_DEMAND_PATTERN.items()
        for _ in range(count)
    )
    launches = iter(cfg.LAUNCH_DATES)
    ends = iter(cfg.LAST_SELLING_DATES)
    result: list[Product] = []
    for product_range in cfg.PRODUCT_RANGES:
        for volume in product_range.volumes_ml:
            product_id = f"SKU-{len(result) + 1:03}"
            pattern = next(patterns)
            rng = stream(seed, "product", product_id)
            product = Product(
                product_id, product_range.subcategory, pattern,
                next(launches) if pattern == "new" else cfg.START_DATE,
                next(ends) if pattern == "discontinued" else cfg.END_DATE,
                rng.uniform(*cfg.POPULARITY_RANGE),
                (1, rng.choice(cfg.UNITS_PER_MULTIPACK), rng.choice(cfg.UNITS_PER_CARTON)),
            )
            result.append(product)
            brand = f"Vimora {product_range.brand}"
            sink.add(
                "dim_product", product.id, f"{brand} {product_range.name} {volume} mL",
                "unit", int(product.last_selling >= cfg.END_DATE), brand, cfg.CATEGORY,
                product.subcategory, product_range.name, rng.choice(cfg.SHELF_LIFE_DAYS),
                rng.choice(cfg.CONTAINER_TYPES), volume, pattern, product.popularity,
            )
            sink.add("lifecycle", product.id, product.launch, product.last_selling)
            for unit, factor in zip(cfg.SELLING_UNITS, product.factors, strict=True):
                sink.add("map_unit_conversion", product.id, unit, factor)
    if next(patterns, None) is not None:
        raise ValueError("Demand pattern counts exceed the number of configured SKUs")
    for unit in cfg.SELLING_UNITS:
        sink.add("ref_unit", unit, unit.capitalize(), "count")
    return result


def facilities(sink: RowSink, seed: int) -> list[Customer]:
    """Build facilities, territories and customer accounts using current codes."""
    admin: dict[str, list[tuple[str, str]]] = {province: [] for province in cfg.Province}
    with cfg.VIETNAM_ADMIN_UNITS_PATH.open(encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            if row["province_code"] in admin:
                admin[row["province_code"]].append((row["province_name"], row["commune_code"]))

    def add_facility(
        id: str, kind: str, province: cfg.Province, ownership: str,
        group: cfg.CustomerGroup | None = None, size: float | None = None,
    ) -> None:
        """Append a facility with independent fictional naming and location keys."""
        city, commune = stream(seed, "commune", id).choice(admin[province])
        name = f"Vimora {kind} {stream(seed, 'name', id).randrange(10000):04}-{id}"
        sink.add(
            "dim_facility", id, name, kind, 1, "Vietnam", city,
            group.channel if group else None, group.subchannel if group else None,
            f"CHAIN-{group.chain}" if group and group.chain else id if group else None,
            id if group else None, province, commune, ownership, size,
        )

    add_facility("FAC", "factory", cfg.Province.DONG_NAI, "company-owned")
    add_facility("WH", "warehouse", cfg.Province.DONG_NAI, "company-owned")
    for distributor in cfg.DISTRIBUTORS:
        add_facility(distributor.code, "distributor", distributor.territories[0], distributor.ownership)
        for priority, province in enumerate(distributor.territories, 1):
            sink.add("distributor_territory", distributor.code, province, priority)

    result: list[Customer] = []
    for group in cfg.CUSTOMER_GROUPS:
        for province, count in zip(cfg.Province, group.locations, strict=True):
            for _ in range(count):
                customer_id = f"LOC-{len(result) + 1:03}"
                size = cfg.CHANNEL_SIZE[group.channel] * stream(seed, "size", customer_id).uniform(
                    *cfg.LOCATION_SIZE_RANGE,
                )
                add_facility(customer_id, "customer", province, "external", group, size)
                result.append(Customer(customer_id, province, group.channel, size))
    return result


def assortments(
    sink: PartitionedSink, seed: int, customers: list[Customer], catalog: list[Product],
) -> list[Assortment]:
    """Select assortments, assign territorial shares, and configure promotions."""
    result: list[Assortment] = []
    for customer in customers:
        eligible = sorted(
            (distributor for distributor in cfg.DISTRIBUTORS if customer.province in distributor.territories),
            key=lambda distributor: (distributor.territories.index(customer.province), distributor.code),
        )
        sources = tuple(distributor.code for distributor in eligible)
        for product in catalog:
            keys = (customer.id, product.id)
            rng = stream(seed, "assortment", *keys)
            preference = cfg.CHANNEL_PREFERENCE[customer.channel][product.subcategory]
            if rng.random() >= cfg.ASSORTMENT_PROBABILITY * preference:
                continue
            single, shared = cfg.DISTRIBUTORS_PER_LOCATION_SKU
            source_count = min(len(sources), shared if rng.random() < cfg.SHARED_SOURCE_PROBABILITY else single)
            primary_share = cfg.PRIMARY_SOURCE_SHARE
            shares = (primary_share, 100 - primary_share) if source_count == 2 else (100,)
            selected = sources[:source_count] if source_count == 2 else (rng.choice(sources),)
            sink.add("assortment", *keys)
            sink.add("coverage", *keys, product.launch, product.last_selling)
            for source, share in zip(selected, shares, strict=True):
                sink.add("map_distributor_allocation", *keys, source, product.launch, product.last_selling, share)
            promotions: dict[tuple[int, int], Promotion] = {}
            promo_rng = stream(seed, "promotion", *keys)
            for year in range(cfg.START_DATE.year, cfg.END_DATE.year + 1):
                for month in cfg.PROMOTION_MONTHS:
                    start = max(product.launch, date(year, month, 1))
                    end = min(product.last_selling, cfg.END_DATE, date(year, month, cfg.PROMOTION_DAYS))
                    if start <= end and promo_rng.random() < cfg.PROMOTION_PROBABILITY:
                        event = Promotion(f"PROMO-{customer.id}-{product.id}-{year}-{month:02}", start, end)
                        promotions[year, month] = event
                        target = sink if start < sink.incoming_start <= end else sink.for_date(start)
                        target.add(
                            "fact_demand_event", event.id, *keys, start, end,
                            "percent uplift", cfg.PROMOTION_UPLIFT_PCT, "Synthetic promotion",
                        )
            result.append(Assortment(
                customer, product, selected, shares, promotions,
                stream(seed, "demand", *keys), stream(seed, "sourcing", *keys),
            ))
    return result


def calendar(sink: PartitionedSink) -> Iterator[tuple[date, float]]:
    """Emit local calendar dates and their configured weekday and holiday effects."""
    tet = {
        day + timedelta(days=offset)
        for day in cfg.TET_DATES
        for offset in range(cfg.TET_WINDOW[0], cfg.TET_WINDOW[1] + 1)
    }
    today = cfg.START_DATE
    while today <= cfg.END_DATE:
        holiday = ""
        if today in tet:
            holiday = "Tet"
        elif (today.month, today.day) in cfg.OTHER_HOLIDAYS:
            holiday = "Public holiday"
        iso = today.isocalendar()
        partition = "holdout" if today >= cfg.HOLDOUT_START else "training"
        sink.for_date(today).add(
            "dim_calendar", today, today - DAY * today.weekday(), today.replace(day=1),
            date(today.year, 3 * ((today.month - 1) // 3) + 1, 1), date(today.year, 1, 1),
            iso.week, iso.year, today.year, today.month, today.isoweekday(), holiday,
            "incoming" if today >= sink.incoming_start else partition,
        )
        yield today, cfg.WEEKDAY_FACTORS[today.weekday()] * cfg.HOLIDAY_FACTORS[holiday]
        today += DAY


def requests(
    today: date, calendar_factor: float, listings: list[Assortment],
) -> Iterator[Request]:
    """Generate active customer requests before choosing a distributor."""
    years = (today - cfg.START_DATE).days / 365.25
    trend = {"growing": cfg.ANNUAL_GROWTH ** years, "declining": cfg.ANNUAL_DECLINE ** years}
    for listing in listings:
        product = listing.product
        if not product.launch <= today <= product.last_selling:
            continue
        customer = listing.customer
        preference = cfg.CHANNEL_PREFERENCE[customer.channel][product.subcategory]
        probability = cfg.BASE_ORDER_PROBABILITY * product.popularity * customer.size * preference * calendar_factor
        if product.pattern == "seasonal":
            probability *= cfg.SEASONAL_FACTORS[customer.province][today.month - 1]
        elif product.pattern == "intermittent":
            probability *= cfg.INTERMITTENT_FACTOR
        else:
            probability *= trend.get(product.pattern, 1.0)
        promotion = listing.promotions.get((today.year, today.month))
        event_id = None
        if promotion and promotion.start <= today <= promotion.end:
            probability *= 1 + cfg.PROMOTION_UPLIFT_PCT / 100
            event_id = promotion.id
        if listing.demand.random() < probability:
            index = listing.demand.choices(range(len(product.factors)), weights=cfg.SELLING_UNIT_WEIGHTS)[0]
            packs = max(1, round(listing.demand.randint(*cfg.ORDER_PACK_RANGE) * customer.size
                                 * product.popularity * preference))
            yield Request(listing, cfg.SELLING_UNITS[index], packs, product.factors[index], event_id)
