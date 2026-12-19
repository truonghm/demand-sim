"""Derive canonical planning tables from independently selected inputs."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Literal

import polars as pl
from pydantic import Field

from .schema import DTYPES, field_type, parse, table_schema
from .storage import Document, Problem, Value, checked
from .transport import RequestModel


class FacilityMerge(RequestModel):
    """Merge approved facility roles with explicit source ID resolutions."""

    method: Literal["merge_facilities"]
    roles: dict[str, Literal["factory", "warehouse", "distribution_center", "distributor", "customer"]]
    id_resolution: dict[str, dict[str, str]] = Field(default_factory=dict)


class DemandSummary(RequestModel):
    """Derive observed customer demand from sales lines or a supplied summary."""

    method: Literal["summarize_demand"]
    source_role: Literal["fact_sales_out", "summary"] = "fact_sales_out"
    frequency: Literal["day", "week", "month", "quarter", "year"]
    observed: bool | None = None
    source_grain: list[str] = Field(default_factory=list)


class DistributorBalance(RequestModel):
    """Combine distributor flows and period stock snapshots."""

    method: Literal["distributor_balance"]
    frequency: Literal["day", "week", "month", "quarter", "year"]
    roles: dict[str, str] = Field(
        default_factory=lambda: {
            "sales_in": "fact_sales_in",
            "sales_out": "fact_sales_out",
            "snapshot": "fact_stock_snapshot",
        }
    )


class ProductValues(RequestModel):
    """Unpivot wide price and cost columns to effective value records."""

    method: Literal["unpivot_values"]
    value_columns: dict[Literal["gross_price", "net_price", "unit_cost"], str] = Field(min_length=1)


class Calendar(RequestModel):
    """Generate all calendar periods over a declared inclusive window."""

    method: Literal["calendar"]
    start_date: date
    end_date: date


type Derivation = Annotated[
    FacilityMerge | DemandSummary | DistributorBalance | ProductValues | Calendar,
    Field(discriminator="method"),
]


def calendar_days(start: date, end: date) -> pl.DataFrame:
    """Generate daily, Monday-week, monthly, quarterly and annual keys."""
    from forecasting.demand import period_start

    if end < start or (end - start).days > 36600:
        raise Problem(422, "calendar_window", "Select a chronological calendar window of at most 100 years.")
    rows = []
    for index in range((end - start).days + 1):
        day = start + timedelta(days=index)
        iso = day.isocalendar()
        rows.append(
            {
                "date": day,
                **{f"{label}_start": period_start(day, label) for label in ("week", "month", "quarter", "year")},
                "iso_week": iso.week,
                "iso_year": iso.year,
                "year": day.year,
                "month": day.month,
                "day_of_week": day.isoweekday(),
            }
        )
    return pl.DataFrame(rows)


def _require(frames: dict[str, pl.DataFrame], roles: dict[str, set[str]]) -> None:
    for role, names in roles.items():
        if role not in frames:
            raise Problem(422, "missing_derivation_input", f"Select the {role} input.", role)
        missing = names - set(frames[role].columns)
        if missing:
            raise Problem(422, "missing_derivation_columns", f"{role} is missing {', '.join(sorted(missing))}.", role)


def _typed(frame: pl.DataFrame, columns: list[str], *, overrides: dict[str, str] | None = None) -> pl.DataFrame:
    """Parse the selected business fields before joining, testing keys or aggregating."""
    changed = []
    fields = frame.schema
    for name in dict.fromkeys(columns):
        if name not in fields:
            continue
        kind = (overrides or {}).get(name, field_type(name))
        dtype = DTYPES[kind]
        if fields[name] == dtype:
            continue
        values = []
        for index, row in enumerate(frame.iter_rows(named=True), 1):
            try:
                values.append(parse(row[name], kind))
            except Problem as error:
                raise Problem(
                    422,
                    "invalid_derivation_cell",
                    f"{name} has a value that cannot be read as {kind}.",
                    name,
                    details=[
                        {
                            "code": "E04" if kind == "date" else "E02",
                            "source_row": row.get("_source_record", index),
                            "bad_value": row[name],
                        }
                    ],
                ) from error
        changed.append(pl.Series(name, values, dtype=dtype))
    return frame.with_columns(*changed)


def _unique_source(frame: pl.DataFrame, keys: tuple[str, ...], description: str) -> None:
    """Reject duplicate source keys with one finding per affected row."""
    repeated = frame.select(keys).is_duplicated()
    if repeated.any():
        details: list[Document] = [
            {
                "code": "E06",
                "severity": "error",
                "key": {name: row[name] for name in keys},
                "source_row_refs": [{name: value for name, value in row.items() if name.startswith("_source_")}],
            }
            for row in frame.filter(repeated).iter_rows(named=True)
        ]
        raise Problem(
            422, "duplicate_derivation_key", f"{description} has {len(details)} duplicate key rows.", details=details
        )


def _facility_merge(frames: dict[str, pl.DataFrame], settings: FacilityMerge) -> pl.DataFrame:
    merged = {}
    sources: defaultdict[str, list[Document]] = defaultdict(list)
    for role, facility_type in sorted(settings.roles.items()):
        source = frames.get(role)
        if source is None:
            raise Problem(422, "missing_facility_list", f"Select source role {role}.")
        id_column = next((name for name in ("facility_id", f"{facility_type}_id") if name in source.columns), None)
        if id_column is None or not {"facility_name", "is_active"} <= set(source.columns):
            raise Problem(
                422, "facility_bindings", f"Map the identifier, name and active flag for {role} before merging."
            )
        source = _typed(
            source, [id_column, *table_schema("dim_facility").required, *table_schema("dim_facility").optional]
        )
        for raw in source.iter_rows(named=True):
            original = raw[id_column]
            identity = settings.id_resolution.get(role, {}).get(original, original)
            canonical = {
                name: value for name, value in raw.items() if not name.startswith("_source_") and name != id_column
            }
            canonical.update(facility_id=identity, facility_type=facility_type)
            if identity in merged and merged[identity] != canonical:
                raise Problem(422, "conflicting_facility", f"Resolve the conflicting source ID {identity!r}.")
            merged[identity] = canonical
            sources[identity].append(
                {
                    "role": role,
                    "original_id": original,
                    "coordinates": {name: value for name, value in raw.items() if name.startswith("_source_")},
                }
            )
    return pl.DataFrame(
        [
            {**row, "_source_facilities": values}
            for identity, row in sorted(merged.items())
            if (values := sources[identity])
        ],
        infer_schema_length=None,
    )


def _summarize_demand(
    frames: dict[str, pl.DataFrame], settings: DemandSummary, source_grain: list[str]
) -> pl.DataFrame:
    from forecasting import GrainSettings, prepare_demand
    from forecasting.demand import period_start

    source = settings.source_role
    _require(frames, {source: {"date", "customer_id", "product_id", "unit", "quantity"}})
    keys = ("date", "customer_id", "product_id", "unit")
    if source_grain and settings.source_grain and source_grain != settings.source_grain:
        raise Problem(
            422, "inconsistent_source_grain", "Use the same declared source grain in the mapping and derivation."
        )
    declared = tuple(source_grain or settings.source_grain)
    parties = {"distributor_id", "facility_id", "supplier_id", "channel", "sub_channel", "ship_to_id"}
    if source == "summary" or not {"sale_id", "line_id"} <= set(frames[source].columns):
        if (
            len(set(declared)) != len(declared)
            or not set(keys) <= set(declared)
            or (set(declared) - (set(keys) | parties))
            or not set(declared) <= set(frames[source].columns)
        ):
            raise Problem(
                422,
                "invalid_summary_grain",
                "Declare period, customer, product, unit and any additional source party keys.",
            )
    frame = _typed(frames[source], [*keys, *declared, "quantity", "gross_value", "net_value", "currency", "observed"])
    if frame["date"].null_count():
        raise Problem(422, "missing_demand_date", "A demand summary requires dates.")
    aligned = frame.with_columns(
        pl.col("date").map_elements(lambda day: period_start(day, settings.frequency), return_dtype=pl.Date)
    )
    if source == "summary" or not {"sale_id", "line_id"} <= set(frame.columns):
        if aligned.select(declared).null_count().row(0) != (0,) * len(declared):
            raise Problem(422, "missing_summary_key", "Every declared demand summary key requires a value.")
        _unique_source(aligned, declared, "The declared demand summary grain")
    elif {"sale_id", "line_id"} <= set(frame.columns):
        _unique_source(frame, ("sale_id", "line_id"), "The transaction source")
    if source == "summary" and "observed" not in frame.columns:
        if settings.observed is None:
            raise Problem(422, "observed_assignment", "Confirm coverage semantics for summary demand.")
        frame = frame.with_columns(pl.lit(settings.observed, dtype=pl.Boolean).alias("observed"))
    result = prepare_demand(
        frame,
        GrainSettings(group_by=["customer_id", "product_id"], frequency=settings.frequency, negative_policy="keep"),
        dimensions=frames,
        coverage=frames.get("coverage"),
    )
    output = result.tables["fact_demand"]
    if any(name.startswith("_source_") for name in frame.columns):
        membership = (
            frame.with_columns(
                pl.col("date").map_elements(lambda day: period_start(day, settings.frequency), return_dtype=pl.Date)
            )
            .group_by("date", "customer_id", "product_id", "unit")
            .agg(pl.struct([name for name in frame.columns if name.startswith("_source_")]).alias("_source_membership"))
        )
        output = output.join(membership, on=["date", "customer_id", "product_id", "unit"], how="left", validate="1:1")
    return output


def _distributor_balance(frames: dict[str, pl.DataFrame], settings: DistributorBalance) -> pl.DataFrame:
    from forecasting.demand import period_start

    keys = ("date", "distributor_id", "product_id", "unit")
    roles = settings.roles
    _require(
        frames,
        {
            roles["sales_in"]: {*keys, "quantity"},
            roles["sales_out"]: {*keys, "quantity"},
            roles["snapshot"]: {"date", "facility_id", "product_id", "unit", "closing_quantity"},
        },
    )
    outputs = []
    for stream in ("sales_in", "sales_out", "snapshot"):
        source = _typed(
            frames[roles[stream]],
            [
                "date",
                "distributor_id",
                "facility_id",
                "product_id",
                "unit",
                "quantity",
                "closing_quantity",
                "gross_value",
                "closing_value",
                "currency",
            ],
        )
        if stream == "snapshot":
            source = source.rename({"facility_id": "distributor_id"}).sort("date")
        source = source.with_columns(
            pl.col("date").map_elements(lambda day: period_start(day, settings.frequency), return_dtype=pl.Date)
        )
        value = "closing_quantity" if stream == "snapshot" else "quantity"
        aggregate = (
            pl.col(value).last()
            if stream == "snapshot"
            else pl.when(pl.col(value).null_count() == 0).then(pl.col(value).sum()).otherwise(None)
        )
        amounts = [aggregate.alias(value if stream == "snapshot" else stream)]
        money = "closing_value" if stream == "snapshot" else "gross_value"
        if money in source.columns and "currency" in source.columns:
            money_value = (
                pl.col(money).last()
                if stream == "snapshot"
                else pl.when(pl.col(money).null_count() == 0).then(pl.col(money).sum()).otherwise(None)
            )
            currencies = source.group_by(keys).agg(pl.col("currency").drop_nulls().n_unique().alias("_currency_count"))
            if currencies.filter(pl.col("_currency_count") > 1).height:
                raise Problem(422, "mixed_currency", f"{stream} contains incompatible currencies.")
            amounts += [
                money_value.alias(money if stream == "snapshot" else f"{stream}_value"),
                pl.col("currency").drop_nulls().last().alias(f"_{stream}_currency"),
            ]
        outputs.append(source.group_by(keys).agg(*amounts))
    result = (
        outputs[0]
        .join(outputs[1], on=keys, how="full", coalesce=True, validate="1:1")
        .join(outputs[2], on=keys, how="full", coalesce=True, validate="1:1")
    )
    currencies = [name for name in result.columns if name.endswith("_currency")]
    if currencies:
        count = pl.concat_list(currencies).list.drop_nulls().list.n_unique()
        if result.filter(count > 1).height:
            raise Problem(422, "mixed_currency", "Normalize currencies across sales and balances before comparison.")
        result = result.with_columns(pl.coalesce(currencies).alias("currency")).drop(currencies)
    return result.with_columns(
        pl.col("sales_in").is_null().alias("missing_sales_in"),
        pl.col("sales_out").is_null().alias("missing_sales_out"),
        pl.col("closing_quantity").is_null().alias("missing_snapshot"),
    )


def derive(
    target: str,
    frames: dict[str, pl.DataFrame],
    settings: Derivation,
    *,
    source_grain: list[str] | None = None,
) -> pl.DataFrame:
    """Dispatch a canonical derivation and verify its declared output table."""
    if isinstance(settings, FacilityMerge):
        expected, output = "dim_facility", _facility_merge(frames, settings)
    elif isinstance(settings, DemandSummary):
        expected, output = "fact_demand", _summarize_demand(frames, settings, source_grain or [])
    elif isinstance(settings, DistributorBalance):
        expected, output = "fact_distributor_balance", _distributor_balance(frames, settings)
    elif isinstance(settings, Calendar):
        expected, output = "dim_calendar", calendar_days(settings.start_date, settings.end_date)
    else:
        expected = "fact_product_value"
        keys = ("product_id", "facility_id", "unit", "currency", "effective_from")
        _require(frames, {"source": {*keys, *settings.value_columns.values()}})
        source = frames["source"]
        source = _typed(
            source,
            [*keys, "effective_to", *settings.value_columns.values()],
            overrides={column: "decimal" for column in settings.value_columns.values()},
        )
        fields = (
            *keys,
            *(["effective_to"] if "effective_to" in source.columns else []),
            *[name for name in source.columns if name.startswith("_source_")],
        )
        output = pl.concat(
            [
                source.select(
                    *fields,
                    pl.lit(kind).alias("value_type"),
                    pl.col(column).cast(DTYPES["decimal"]).alias("amount_per_unit"),
                ).drop_nulls("amount_per_unit")
                for kind, column in settings.value_columns.items()
            ]
        )
    if target != expected:
        raise Problem(422, "derivation_target", f"Select {expected} as the target for {settings.method}.")
    missing = set(table_schema(target).keys) - set(output.columns)
    if missing:
        raise Problem(422, "derivation_keys", f"The derivation could not produce {', '.join(sorted(missing))}.")
    return output


def derive_amounts(frame: pl.DataFrame, frames: dict[str, pl.DataFrame], settings: Document) -> pl.DataFrame:
    """Use effective prices at the transaction date to derive quantities or value."""
    _require(
        frames,
        {
            "fact_product_value": {
                "product_id",
                "facility_id",
                "unit",
                "currency",
                "effective_from",
                "value_type",
                "amount_per_unit",
            }
        },
    )
    amount = checked(settings["amount_column"], str)
    facility = checked(settings.get("facility_column", "facility_id"), str)
    value_type = "gross_price" if amount == "gross_value" else "net_price"
    by_key: defaultdict[tuple[Value, ...], list[Document]] = defaultdict(list)
    canonical = _typed(
        frames["fact_product_value"],
        [
            "product_id",
            "facility_id",
            "unit",
            "currency",
            "value_type",
            "effective_from",
            "effective_to",
            "amount_per_unit",
        ],
    )
    for price in canonical.iter_rows(named=True):
        if price["value_type"] == value_type:
            key = tuple(price[name] for name in ("product_id", "facility_id", "unit", "currency"))
            by_key[key].append(price)
    rows = []
    for row in frame.iter_rows(named=True):
        key = tuple(row[name] for name in ("product_id", facility, "unit", "currency"))
        prices = [
            price
            for price in by_key[key]
            if checked(price["effective_from"], date)
            <= row["date"]
            <= checked(price.get("effective_to") or date.max, date)
        ]
        if len(prices) != 1:
            raise Problem(
                422, "missing_effective_price", f"One effective {value_type} is required for {key} on {row['date']}."
            )
        price = checked(prices[0]["amount_per_unit"], Decimal)
        if settings["operation"] == "quantity_from_value":
            if price <= 0 or row.get(amount) is None:
                raise Problem(
                    422, "invalid_price_basis", "Deriving quantity requires a positive price and known amount."
                )
            row["quantity"] = row[amount] / price
        else:
            if row.get("quantity") is None or price < 0:
                raise Problem(422, "invalid_price_basis", "Valuation requires a known quantity and nonnegative price.")
            row[amount] = row["quantity"] * price
        rows.append(
            {
                **row,
                "_source_price": Decimal(price),
                "_price_date": prices[0]["effective_from"],
                "_valuation_method": settings["operation"],
            }
        )
    return pl.DataFrame(
        rows,
        infer_schema_length=None,
        schema_overrides={
            "quantity": DTYPES["decimal"],
            amount: DTYPES["decimal"],
            "_source_price": DTYPES["decimal"],
        },
    )
