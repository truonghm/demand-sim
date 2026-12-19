"""Structural and relationship validation and independent control totals."""

import json
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

import polars as pl
from pydantic import Field, model_validator

from .changes import Inputs
from .schema import TABLES, Table, field_type, parse
from .schema import version_keys as resolve_version_keys
from .storage import Document, Problem, Store, Value, checked, mapping
from .transport import RequestModel

RULES = {
    "E01": ("format", "A required field is missing."),
    "E02": ("format", "A value is outside its declared type or domain."),
    "E03": ("format", "A required value is blank."),
    "E04": ("format", "A date is invalid."),
    "E05": ("format", "The month or year is outside the permitted range."),
    "E06": ("meaning", "A transaction or declared key repeats."),
    "E07": ("meaning", "The referenced product is missing."),
    "E08": ("meaning", "The facility is missing or has the wrong role."),
    "E09": ("meaning", "The supply route has invalid endpoints or priority."),
    "E10": ("meaning", "The active distributor shares must total 100 percent."),
    "E11": ("meaning", "An incoming period precedes the latest accepted period for the series."),
}


class Validation(RequestModel):
    """Select versions, check scope and historical mode."""

    inputs: Inputs = Field(default_factory=dict)
    preview_id: str | None = None
    rule_set: Literal["standard"] = "standard"
    mode: Literal["initial", "append", "replace_period"] = "initial"
    settings: Document = Field(default_factory=dict)


class Period(RequestModel):
    """A bounded interval or one named calendar period."""

    start_date: date
    end_date: date | None = None
    frequency: Literal["day", "week", "month", "quarter", "year"] = "day"


class Control(RequestModel):
    """An independently supplied control total."""

    table_name: str
    measure: str
    filters: dict[str, str] = Field(default_factory=dict)
    period: Period
    unit: str | None = None
    currency: str | None = None
    expected: Decimal
    tolerance: Decimal | None = Field(None, ge=0)

    @model_validator(mode="after")
    def require_measure_basis(self) -> "Control":
        """Require the unit or currency used by a comparable control."""
        quantities = {"quantity", "closing_quantity", "sales_in", "sales_out", "forecast_quantity"}
        money = {"gross_value", "net_value", "closing_value", "sales_in_value", "sales_out_value", "amount"}
        if self.measure in quantities:
            if not self.unit or self.currency:
                raise ValueError("Quantity controls require a unit.")
        elif self.measure in money:
            if not self.currency or self.unit:
                raise ValueError("Money controls require a currency.")
        else:
            raise ValueError("Select a registered quantity or monetary measure.")
        return self


class Reconciliation(RequestModel):
    """Select control and internal checks against pinned data."""

    inputs: Inputs
    control_ids: list[str] = Field(default_factory=list)
    internal_checks: list[str] = Field(default_factory=list)


def month_start(day: date) -> date:
    """Return the first day of the calendar month."""
    return day.replace(day=1)


def next_month(day: date, months: int = 1) -> date:
    """Add calendar months and return the first day."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, 1)


def end_date(period: Period) -> date:
    """Resolve the inclusive end of a control period."""
    if period.end_date:
        if period.end_date < period.start_date:
            raise Problem(422, "invalid_period", "The period ends before it starts.")
        return period.end_date
    day = period.start_date
    if period.frequency == "day":
        return day
    if period.frequency == "week":
        return day + timedelta(days=6)
    months = {"month": 1, "quarter": 3, "year": 12}[period.frequency]
    return next_month(day, months) - timedelta(days=1)


def issue(
    code: str,
    table: str,
    key: Document,
    value: Value,
    *,
    row: Document | None = None,
    column: str | None = None,
    **details: Value,
) -> Document:
    """Return a persistable validation issue with scope and source reference."""
    category, message = RULES[code]
    return {
        "code": code,
        "table": table,
        "category": category,
        "severity": "error",
        "key": key,
        "column": column,
        "bad_value": value,
        "affected_operation": "planning",
        "expected": message,
        "explanation": message,
        "suggested_resolution": "Review the source data and confirm a correction.",
        "source_row_refs": [{name: value for name, value in row.items() if name.startswith("_source_")}] if row else [],
        "count": 1,
        **details,
    }


def allocation_issues(rows: list[Document]) -> list[Document]:
    """Check each active share set at every effective boundary."""
    groups: defaultdict[tuple[Value, Value], list[Document]] = defaultdict(list)
    for row in rows:
        if row["effective_from"] and row["share_pct"] is not None:
            groups[row["customer_id"], row["product_id"]].append(row)
    issues = []
    for (customer, product), shares in groups.items():
        boundaries = {checked(row["effective_from"], date) for row in shares}
        boundaries.update(
            checked(row["effective_to"], date) + timedelta(days=1)
            for row in shares
            if isinstance(row.get("effective_to"), date) and checked(row["effective_to"], date) < date.max
        )
        for day in sorted(boundaries):
            active = [
                row
                for row in shares
                if checked(row["effective_from"], date) <= day <= checked(row.get("effective_to") or date.max, date)
            ]
            if not active:
                continue
            share_values = [row["share_pct"] for row in active]
            numeric_shares = [share for share in share_values if isinstance(share, Decimal | int | float)]
            if len(numeric_shares) != len(share_values):
                raise ValueError("Allocation shares must be numeric.")
            total = sum(numeric_shares)
            if (
                not Decimal("99.99") <= total <= Decimal("100.01")
                or any(not 0 <= value <= 100 for value in numeric_shares)
                or len({row["distributor_id"] for row in active}) != len(active)
            ):
                issues.append(
                    issue(
                        "E10",
                        "map_distributor_allocation",
                        {"customer_id": customer, "product_id": product},
                        total,
                        effective_date=day,
                        source_row_refs=[
                            {name: value for name, value in row.items() if name.startswith("_source_")}
                            for row in active
                        ],
                    )
                )
    return issues


def validate_frames(
    frames: dict[str, pl.DataFrame],
    request: Validation,
    *,
    raw_tables: set[str] | None = None,
    raw_dialects: Mapping[str, Mapping[str, Value]] | None = None,
    version_keys: dict[str, list[str] | None] | None = None,
    validation_scope: set[str] | None = None,
    require_references: bool = True,
) -> tuple[list[Document], list[Document]]:
    """Apply standard validation to the selected planning versions."""
    issues = []
    blocked: list[Document] = []
    raw_tables = raw_tables or set()
    typed = {name: frame for name, frame in frames.items() if name not in raw_tables}
    products = (
        set(typed["dim_product"]["product_id"])
        if "dim_product" in typed and "product_id" in typed["dim_product"].columns
        else None
    )
    units = set(typed["ref_unit"]["unit"]) if "ref_unit" in typed and "unit" in typed["ref_unit"].columns else None
    facilities = (
        {row["facility_id"]: row["facility_type"] for row in typed["dim_facility"].iter_rows(named=True)}
        if "dim_facility" in typed and {"facility_id", "facility_type"} <= set(typed["dim_facility"].columns)
        else None
    )
    for table, frame in frames.items():
        contract = TABLES.get(table)
        if contract is None or (validation_scope is not None and table not in validation_scope):
            continue
        declared = resolve_version_keys(table, (version_keys or {}).get(table))
        required = (*declared, *contract.required)
        missing = [name for name in required if name not in frame.columns]
        if missing:
            issues.extend(issue("E01", table, {}, None, column=name) for name in missing)
            continue
        if table in raw_tables:
            dialect = (raw_dialects or {}).get(table, {})
            for row in frame.iter_rows(named=True):
                key = {name: row[name] for name in declared}
                for column in required:
                    if row[column] in (None, ""):
                        issues.append(issue("E03", table, key, row[column], row=row, column=column))
                for column in relevant_columns(contract, frame):
                    if column not in required and row[column] in (None, ""):
                        continue
                    try:
                        parse(
                            row[column],
                            field_type(column),
                            thousands=checked(dialect["thousands"], str)
                            if dialect.get("thousands") is not None
                            else None,
                            decimal=checked(dialect.get("decimal", "."), str),
                        )
                    except Problem:
                        issues.append(
                            issue(
                                "E04" if field_type(column) == "date" else "E02",
                                table,
                                key,
                                row[column],
                                row=row,
                                column=column,
                            )
                        )
            continue
        keys = Counter(frame.select(declared).iter_rows())
        relevant = set(frame.columns)
        if require_references and products is None and "product_id" in relevant and table != "dim_product":
            blocked.append({"code": "E07", "table": table, "required_input": "dim_product"})
        roles = {
            "customer_id": "customer",
            "distributor_id": "distributor",
            "supplier_id": None,
            "origin_id": None,
            "destination_id": None,
            "facility_id": None,
        }
        role_columns = relevant.intersection(roles) if table != "dim_facility" else set()
        if require_references and facilities is None and role_columns:
            blocked.append(
                {
                    "code": "E09" if table == "map_supply_route" else "E08",
                    "table": table,
                    "required_input": "dim_facility",
                }
            )
        for row in frame.iter_rows(named=True):
            key = {name: row[name] for name in declared}
            failed = set()
            for failure in json.loads(row.get("_source_parse_failures") or "[]"):
                column = failure["column"]
                failed.add(column)
                issues.append(
                    issue(
                        "E04" if failure["type"] == "date" else "E02",
                        table,
                        key,
                        failure["bad_value"],
                        row=row,
                        column=column,
                    )
                )
            for column in required:
                if column == "quantity" and "observed" in row and row["observed"] is False:
                    continue
                if column not in failed and (row[column] is None or row[column] == ""):
                    issues.append(issue("E03", table, key, row[column], row=row, column=column))
            if keys[tuple(key.values())] > 1:
                issues.append(issue("E06", table, key, tuple(key.values()), row=row))
            if products is not None and row.get("product_id") and row["product_id"] not in products:
                issues.append(issue("E07", table, key, row["product_id"], row=row, column="product_id"))
            if units is not None:
                for column in ("unit", "base_unit"):
                    if row.get(column) is not None and row[column] not in units:
                        issues.append(issue("E02", table, key, row[column], row=row, column=column))
            if facilities is not None:
                for name in role_columns:
                    value = row[name]
                    if value and (value not in facilities or (roles[name] and roles[name] != facilities[value])):
                        issues.append(
                            issue(
                                "E09" if table == "map_supply_route" else "E08", table, key, value, row=row, column=name
                            )
                        )
            year = row.get("year")
            month = row.get("month")
            if (year is not None and not 1900 <= year <= 2100) or (month is not None and not 1 <= month <= 12):
                issues.append(issue("E05", table, key, {"year": year, "month": month}, row=row))
            for column in ("date", "effective_from", "effective_to", "due_date"):
                value = row.get(column)
                if isinstance(value, date) and not 1900 <= value.year <= 2100:
                    issues.append(issue("E05", table, key, value, row=row, column=column))
            for name, allowed in DOMAINS.items():
                value = row.get(name)
                if value is not None and value not in allowed:
                    issues.append(issue("E02", table, key, value, row=row, column=name))
            for name in POSITIVE_FIELDS:
                value = row.get(name)
                if value is not None and value <= 0:
                    issues.append(issue("E02", table, key, value, row=row, column=name))
            for name in NONNEGATIVE_FIELDS:
                value = row.get(name)
                if value is not None and value < 0:
                    issues.append(issue("E02", table, key, value, row=row, column=name))
            effective_from, effective_to = row.get("effective_from"), row.get("effective_to")
            if effective_from and effective_to and effective_from > effective_to:
                issues.append(issue("E02", table, key, effective_to, row=row, column="effective_to"))
            if not row.get("currency") and any(
                row.get(name) is not None for name in ("gross_value", "net_value", "closing_value")
            ):
                issues.append(issue("E03", table, key, None, row=row, column="currency"))
    if (
        (validation_scope is None or "map_supply_route" in validation_scope)
        and "map_supply_route" in typed
        and {"origin_id", "destination_id", "product_id", "priority"} <= set(typed["map_supply_route"].columns)
    ):
        routes = typed["map_supply_route"].to_dicts()
        counts = Counter((row["destination_id"], row["product_id"], row["priority"]) for row in routes)
        for row in routes:
            origin, destination, product = row["origin_id"], row["destination_id"], row["product_id"]
            if (
                origin == destination
                or (facilities and facilities.get(origin) == "customer")
                or (counts[destination, product, row["priority"]] > 1)
            ):
                issues.append(
                    issue(
                        "E09",
                        "map_supply_route",
                        {"origin_id": origin, "destination_id": destination, "product_id": product},
                        row["priority"],
                        row=row,
                    )
                )
    if (
        (validation_scope is None or "map_distributor_allocation" in validation_scope)
        and "map_distributor_allocation" in typed
        and {"effective_from", "customer_id", "product_id", "share_pct", "distributor_id"}
        <= set(typed["map_distributor_allocation"].columns)
    ):
        issues.extend(allocation_issues(typed["map_distributor_allocation"].to_dicts()))
    if request.mode in {"append", "replace_period"}:
        if "dim_product" not in typed or not {"product_id", "base_unit"} <= set(typed["dim_product"].columns):
            blocked.append({"code": "E02", "table": "fact_sales_out", "required_input": "mapped product base units"})
        elif {"history", "fact_sales_out"} <= typed.keys():
            issues.extend(delivery_unit_issues(typed["history"], typed["fact_sales_out"], typed["dim_product"]))
    if request.mode == "append":
        if (
            "history" not in typed
            or "fact_sales_out" not in typed
            or not {"customer_id", "product_id", "unit", "date", "sale_id", "line_id"}
            <= set(typed["fact_sales_out"].columns).intersection(typed["history"].columns)
        ):
            blocked.append({"code": "E11", "required_input": "history and fact_sales_out"})
        else:
            issues.extend(append_issues(frames["history"], frames["fact_sales_out"], request.settings))
    if request.mode == "replace_period":
        if not request.settings.get("start_date") or not request.settings.get("end_date") or "history" not in frames:
            blocked.append({"code": "E06", "required_input": "history and a declared replacement scope"})
        elif "fact_sales_out" in frames:
            start = date.fromisoformat(checked(request.settings["start_date"], str))
            end = date.fromisoformat(checked(request.settings["end_date"], str))
            if end < start:
                raise Problem(422, "invalid_replacement_scope", "The period ends before it starts.")
            predicate = mapping(request.settings.get("predicate", {}))
            outside_keys = {
                (row["sale_id"], row["line_id"])
                for row in frames["history"].iter_rows(named=True)
                if not (start <= row["date"] <= end and all(row[name] == value for name, value in predicate.items()))
            }
            for row in frames["fact_sales_out"].iter_rows(named=True):
                key = {"sale_id": row["sale_id"], "line_id": row["line_id"]}
                if tuple(key.values()) in outside_keys:
                    issues.append(issue("E06", "fact_sales_out", key, tuple(key.values()), row=row))
                if row["date"] and not (
                    start <= row["date"] <= end and all(row[name] == value for name, value in predicate.items())
                ):
                    issues.append(issue("E02", "fact_sales_out", key, row["date"], row=row, column="date"))
    return issues, blocked


def delivery_unit_issues(history: pl.DataFrame, incoming: pl.DataFrame, products: pl.DataFrame) -> list[Document]:
    """Check that both sides of a sales delivery use the selected product base units."""
    bases: defaultdict[str, list[str]] = defaultdict(list)
    for product, unit in products.select("product_id", "base_unit").iter_rows():
        bases[product].append(unit)
    failures = []
    for name, sales in (("history", history), ("fact_sales_out", incoming)):
        required = {"product_id", "unit", "sale_id", "line_id", "date"}
        if (
            not required <= set(sales.columns)
            or sales.schema["date"] != pl.Date
            or any(sales.schema[column] != pl.String for column in ("product_id", "unit", "sale_id", "line_id"))
        ):
            failures.append(
                issue(
                    "E02",
                    name,
                    {},
                    None,
                    column="unit",
                    required_condition="Map typed sales and confirm their normalized base units.",
                )
            )
            continue
        for row in sales.iter_rows(named=True):
            product_units = bases[row["product_id"]]
            if len(product_units) != 1 or not product_units[0] or row["unit"] != product_units[0]:
                failures.append(
                    issue(
                        "E02",
                        name,
                        {key: row[key] for key in ("sale_id", "line_id")},
                        row["unit"],
                        row=row,
                        column="unit",
                        required_condition="Use the mapped product base unit.",
                        base_unit=product_units[0] if len(product_units) == 1 else None,
                    )
                )
    return failures


def relevant_columns(contract: Table, frame: pl.DataFrame) -> list[str]:
    """Select fields with declared raw parsing types."""
    return [name for name in (*contract.keys, *contract.required, *contract.optional) if name in frame.columns]


DOMAINS = {
    "facility_type": {"factory", "warehouse", "distribution_center", "distributor", "customer"},
    "replenishment_method": {"none", "periodic", "continuous"},
    "status": {"ordered", "processing", "in_transit"},
    "kind": {"count", "mass", "volume"},
    "value_type": {"gross_price", "net_price", "unit_cost"},
}
POSITIVE_FIELDS = {"base_units_per_unit", "quantity_factor", "order_multiple", "review_period_days", "rate"}
NONNEGATIVE_FIELDS = {
    "safety_stock_days",
    "coverage_days",
    "minimum_order_quantity",
    "transit_days",
    "order_processing_days",
    "shipment_processing_days",
}


def append_issues(history: pl.DataFrame, incoming: pl.DataFrame, settings: Document) -> list[Document]:
    """Check transaction keys and compare each incoming period with accepted history."""
    grain = settings.get("group_by", ["customer_id", "product_id", "unit"])
    # Existing settings accept iterable grains, including strings and JSON objects.
    if isinstance(grain, str):
        candidates = list(grain)
    elif isinstance(grain, Mapping):
        candidates = list(grain)
    elif isinstance(grain, list):
        candidates = grain
    else:
        raise Problem(422, "invalid_append_grain", "Select a supported append grain.")
    columns = [name for name in candidates if isinstance(name, str)]
    frequency = settings.get("frequency", "month")
    if (
        len(columns) != len(candidates)
        or frequency not in {"day", "month", "week", "quarter", "year"}
        or any(column not in history.columns or column not in incoming.columns for column in columns)
    ):
        raise Problem(422, "invalid_append_grain", "Select a supported append grain.")

    def period(day: date) -> date:
        if frequency == "month":
            return month_start(day)
        if frequency == "week":
            return day - timedelta(days=day.weekday())
        if frequency == "quarter":
            return date(day.year, (day.month - 1) // 3 * 3 + 1, 1)
        if frequency == "year":
            return date(day.year, 1, 1)
        return day

    latest: dict[tuple[Value, ...], date] = {}
    keys = set()
    for row in history.iter_rows(named=True):
        series = tuple(row[name] for name in columns)
        if row["date"] is not None:
            latest[series] = max(latest.get(series, date.min), period(row["date"]))
        keys.add((row["sale_id"], row["line_id"]))
    issues = []
    for row in incoming.iter_rows(named=True):
        key = {name: row[name] for name in ("sale_id", "line_id")}
        series = {name: row[name] for name in columns}
        if tuple(key.values()) in keys:
            issues.append(issue("E06", "fact_sales_out", key, tuple(key.values()), row=row))
        if row["date"] and period(row["date"]) < latest.get(tuple(series.values()), date.min):
            issues.append(issue("E11", "fact_sales_out", key, row["date"], row=row, column="date", series=series))
    return issues


def coverage_windows(frames: dict[str, pl.DataFrame]) -> dict[tuple[str, str], list[tuple[date, date]]]:
    """Intersect customer coverage with effective distributor assignments."""
    windows: defaultdict[tuple[str, str], list[tuple[date, date]]] = defaultdict(list)
    if "coverage" not in frames or "map_distributor_allocation" not in frames:
        return windows
    coverage: defaultdict[tuple[str, str], list[tuple[date, date]]] = defaultdict(list)
    for row in frames["coverage"].iter_rows(named=True):
        coverage[row["customer_id"], row["product_id"]].append(
            (row["effective_from"], row.get("effective_to") or date.max)
        )
    for row in frames["map_distributor_allocation"].iter_rows(named=True):
        if row["share_pct"] <= 0:
            continue
        for start, end in coverage[row["customer_id"], row["product_id"]]:
            first = max(start, row["effective_from"])
            last = min(end, row.get("effective_to") or date.max)
            if first <= last:
                windows[row["distributor_id"], row["product_id"]].append((first, last))
    return windows


def _control_rows(
    frame: pl.DataFrame, controls: list[Control]
) -> dict[tuple[Value, ...], list[tuple[date | None, Decimal | int | float | str | None, Document]]]:
    """Index comparable records by the filter fields and unit or currency."""
    first = controls[0]
    names = tuple(sorted(first.filters))
    dimensions = (*names, *(("unit",) if first.unit else ()), *(("currency",) if first.currency else ()))
    if any(name not in frame.columns for name in (*dimensions, "date", first.measure)):
        return {}
    keys = tuple(name for name in TABLES[first.table_name].keys if name in frame.columns)
    index: defaultdict[tuple[Value, ...], list[tuple[date | None, Decimal | int | float | str | None, Document]]] = (
        defaultdict(list)
    )
    for row in frame.select(list(dict.fromkeys((*dimensions, "date", first.measure, *keys)))).iter_rows(named=True):
        index[tuple(row[name] for name in dimensions)].append(
            (row["date"], row[first.measure], {key: row[key] for key in keys})
        )
    return index


def reconcile(store: Store, request: Reconciliation) -> Document:
    """Compare supplied controls against transactions or covered observed zero periods."""
    frames = store.frames(request.inputs)
    normalization_products = request.inputs.get("dim_product")
    mismatched_sales = None
    if "fact_sales_out" in frames:
        sales_version = request.inputs["fact_sales_out"]
        pinned_inputs = store.version(sales_version)["manifest"]["inputs"]
        if normalization_products is None:
            normalization_products = pinned_inputs.get("dim_product")
        if normalization_products is not None:
            sales = frames["fact_sales_out"]
            bases = frames.get("dim_product")
            if bases is None:
                bases = store.frame(normalization_products)
            if not {"product_id", "base_unit"} <= set(bases.columns):
                raise Problem(422, "invalid_product_units", "Select mapped product base units for sales controls.")
            by_product = bases.group_by("product_id").agg(pl.col("base_unit").first(), pl.len().alias("_product_count"))
            mismatched_sales = sales.join(by_product, on="product_id", how="left").filter(
                pl.col("base_unit").is_null()
                | (pl.col("_product_count") != 1)
                | pl.col("unit").ne_missing(pl.col("base_unit"))
            )
            frames["dim_product"] = bases
    windows = coverage_windows(frames)
    currencies = (
        {row["currency"]: row["decimal_places"] for row in frames["ref_currency"].iter_rows(named=True)}
        if ("ref_currency" in frames)
        else {}
    )
    groups: defaultdict[tuple[str, str, tuple[str, ...], bool, bool], list[tuple[str, Control]]] = defaultdict(list)
    for identity in request.control_ids:
        data = store.record("control", identity)
        data.pop("schema_version")
        control = Control.model_validate(data)
        if control.table_name not in frames:
            raise Problem(422, "missing_control_table", f"Select a version for {control.table_name}.")
        groups[
            control.table_name,
            control.measure,
            tuple(sorted(control.filters)),
            bool(control.unit),
            bool(control.currency),
        ].append((identity, control))
    checks: list[Document] = []
    for group in groups.values():
        index = _control_rows(frames[group[0][1].table_name], [control for _, control in group])
        sample = group[0][1]
        scopes: defaultdict[tuple[str, ...], list[Document]] = defaultdict(list)
        scope_fields = [*sorted(sample.filters), *(["currency"] if sample.currency else [])]
        if (
            mismatched_sales is not None
            and sample.table_name == "fact_sales_out"
            and (set(scope_fields) <= set(mismatched_sales.columns))
        ):
            for row in mismatched_sales.iter_rows(named=True):
                scopes[tuple(row[name] for name in scope_fields)].append(row)
        for identity, control in group:
            first, last = control.period.start_date, end_date(control.period)
            filters = tuple(control.filters[name] for name in sorted(control.filters))
            mismatch_scope = (*filters, *((control.currency,) if control.currency else ()))
            failures = [
                issue(
                    "E02",
                    control.table_name,
                    {"sale_id": row["sale_id"], "line_id": row["line_id"]},
                    row["unit"],
                    row=row,
                    column="unit",
                    base_unit=row["base_unit"],
                )
                for row in scopes[mismatch_scope]
                if isinstance(row["date"], date) and first <= checked(row["date"], date) <= last
            ]
            if failures:
                raise Problem(
                    422,
                    "reconciliation_base_units",
                    "Normalize sales within the control scope to the selected product base units.",
                    details=failures[:20],
                )
            lookup = (
                *filters,
                *((control.unit,) if control.unit else ()),
                *((control.currency,) if control.currency else ()),
            )
            selected = [
                (day, value, keys) for day, value, keys in index.get(lookup, ()) if day and first <= day <= last
            ]
            if selected and control.measure in {"closing_quantity", "closing_value"}:
                close = max(day for day, _, _ in selected)
                selected = [(day, value, keys) for day, value, keys in selected if day == close]
            matched = [(value, keys) for _, value, keys in selected]
            if (
                not matched
                and control.table_name == "fact_sales_out"
                and control.measure == "quantity"
                and (set(control.filters) == {"distributor_id", "product_id"} and control.unit)
            ):
                bases = frames.get("dim_product")
                product = control.filters["product_id"]
                valid_unit = (
                    bases.filter(pl.col("product_id") == product)["base_unit"].to_list() == [control.unit]
                    if bases is not None
                    else control.unit in frames["fact_sales_out"]["unit"].unique().to_list()
                )
                if valid_unit and any(
                    start <= last and end >= first
                    for start, end in windows.get((control.filters["distributor_id"], product), ())
                ):
                    matched = [(Decimal(0), {**control.filters, "date": first.isoformat(), "observed_zero": True})]
            actual = (
                sum((Decimal(value) for value, _ in matched if value is not None), Decimal(0))
                if matched and all(value is not None for value, _ in matched)
                else None
            )
            delta = actual - control.expected if actual is not None else None
            if control.tolerance is not None:
                tolerance = control.tolerance
            elif control.currency and control.currency not in currencies:
                raise Problem(
                    422, "unknown_currency_precision", "Select currency precision or supply an explicit tolerance."
                )
            else:
                tolerance = Decimal(1).scaleb(-currencies[control.currency]) if control.currency else Decimal(0)
            state = "unresolved" if delta is None else "passed" if abs(delta) <= tolerance else "failed"
            checks.append(
                {
                    "control_id": identity,
                    "actual": actual,
                    "expected": control.expected,
                    "delta": delta,
                    "matching_row_count": len(matched),
                    "status": state,
                    "passed": state == "passed",
                    "contributing_keys": [keys for _, keys in matched],
                }
            )
    internal = internal_checks(frames, request.internal_checks)
    state = "no_controls" if not checks else "reconciled" if all(row["passed"] for row in checks) else "unreconciled"
    for table, version_id in request.inputs.items():
        if table in {control.table_name for group in groups.values() for _, control in group}:
            selected_ids = {
                identity for group in groups.values() for identity, item in group if item.table_name == table
            }
            details = [
                {name: str(value) if isinstance(value, Decimal) else value for name, value in check.items()}
                for check in checks
                if check["control_id"] in selected_ids
            ]
            key = store.publish(
                pl.DataFrame(
                    {
                        "control_id": [item["control_id"] for item in details],
                        "result": [json.dumps(item, default=str) for item in details],
                    }
                ),
                "reconciliation_result",
                "reconcile",
                inputs={table: version_id},
            )
            store.create_record(
                "reconciliation",
                {
                    "version_id": version_id,
                    "status": state,
                    "inputs": request.inputs,
                    "control_ids": sorted(selected_ids),
                    "checks_version_id": key["version_id"],
                    "normalization_product_version_id": normalization_products,
                },
            )
    return {"status": state, "checks": checks, "internal_checks": internal}


def internal_checks(frames: dict[str, pl.DataFrame], names: list[str]) -> list[Document]:
    """Run selected independent stock balance checks."""
    checks: list[Document] = []
    for name in names:
        if name == "allocation_conservation":
            parent = frames.get("fact_forecast")
            children = frames.get("daily_demand")
            if parent is None or children is None or "parent_date" not in children.columns:
                checks.append({"name": name, "status": "unresolved"})
                continue
            group = ["product_id", "unit", "date"]
            totals = children.group_by("product_id", "unit", "parent_date").agg(
                pl.col("quantity").sum().alias("actual")
            )
            rows = parent.join(totals.rename({"parent_date": "date"}), on=group, how="left", validate="1:1")
            findings = rows.filter(
                pl.col("actual").is_null() | (pl.col("actual") != pl.col("forecast_quantity"))
            ).to_dicts()
            checks.append({"name": name, "status": "failed" if findings else "passed", "findings": findings})
            continue
        if name != "distributor_stock" or "fact_distributor_balance" not in frames:
            checks.append({"name": name, "status": "unresolved"})
            continue
        frame = frames["fact_distributor_balance"]
        findings = []
        for series in frame.sort("date").partition_by(["distributor_id", "product_id", "unit"]):
            prior = None
            for index, row in enumerate(series.to_dicts()):
                closing = row["closing_quantity"]
                if index == 0:
                    prior = closing
                    continue
                if any(value is None for value in (prior, row["sales_in"], row["sales_out"])):
                    findings.append({"date": row["date"], "status": "unresolved"})
                else:
                    expected = prior + row["sales_in"] - row["sales_out"]
                    if closing is None:
                        findings.append(
                            {
                                "date": row["date"],
                                "status": "derived",
                                "closing_quantity": expected,
                                "opening": prior,
                                "sales_in": row["sales_in"],
                                "sales_out": row["sales_out"],
                            }
                        )
                        closing = expected
                    elif closing != expected:
                        findings.append({"date": row["date"], "status": "failed", "delta": closing - expected})
                prior = closing
        statuses = {item["status"] for item in findings}
        checks.append(
            {
                "name": name,
                "status": "failed" if "failed" in statuses else "unresolved" if "unresolved" in statuses else "passed",
                "findings": findings,
            }
        )
    return checks
