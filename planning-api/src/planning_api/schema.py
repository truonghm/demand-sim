"""Canonical table fields, keys and storage types."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

import polars as pl

from .storage import Document, Problem, Value


@dataclass(frozen=True)
class Table:
    """Columns required for a mapped planning input."""

    keys: tuple[str, ...]
    required: tuple[str, ...]
    optional: tuple[str, ...]

    def contract(self) -> Document:
        """Describe the public schema and declared table key."""
        return {
            "keys": self.keys,
            "fields": [
                {"name": name, "type": field_type(name), "required": name not in self.optional}
                for name in (*self.keys, *self.required, *self.optional)
            ],
        }


def _table(keys: str, required: str, optional: str = "") -> Table:
    return Table(tuple(keys.split()), tuple(required.split()), tuple(optional.split()))


_AMOUNT = "quantity unit"
_MONEY = "gross_value net_value currency"
TABLES = {
    "dim_product": _table(
        "product_id",
        "product_name base_unit is_active",
        "brand category subcategory product_range shelf_life_days incubation_days weight_kg volume_m3",
    ),
    "dim_facility": _table(
        "facility_id",
        "facility_name facility_type is_active",
        "country region city district latitude longitude channel sub_channel key_account ship_to_id",
    ),
    "dim_customer": _table(
        "customer_id", "facility_name is_active", "country region city district channel sub_channel ship_to_id"
    ),
    "dim_distributor": _table("distributor_id", "facility_name is_active", "country region city district ship_to_id"),
    "dim_calendar": _table(
        "date", "week_start month_start quarter_start year_start iso_week iso_year year month day_of_week"
    ),
    "ref_unit": _table("unit", "name kind"),
    "ref_currency": _table("currency", "name decimal_places"),
    "ref_exchange_rate": _table("from_currency to_currency effective_from", "rate", "effective_to"),
    "map_supply_route": _table("origin_id destination_id product_id", "priority"),
    "map_distributor_allocation": _table(
        "customer_id product_id distributor_id effective_from", "share_pct", "effective_to"
    ),
    "map_product_replacement": _table(
        "old_product_id effective_from", "new_product_id quantity_factor", "effective_to"
    ),
    "map_unit_conversion": _table("product_id unit", "base_units_per_unit"),
    "coverage": _table("customer_id product_id effective_from", "", "effective_to"),
    "fact_sales_out": _table("sale_id line_id", f"date distributor_id customer_id product_id {_AMOUNT}", _MONEY),
    "fact_sales_in": _table("sale_id line_id", f"date supplier_id distributor_id product_id {_AMOUNT}", _MONEY),
    "fact_demand": _table("date customer_id product_id unit", "quantity observed", _MONEY),
    "fact_stock_snapshot": _table("date facility_id product_id unit", "closing_quantity", "closing_value currency"),
    "fact_stock_batch": _table("date facility_id product_id batch_id", "quantity unit", "expiry_date available_date"),
    "fact_distributor_balance": _table(
        "date distributor_id product_id unit",
        "sales_in sales_out closing_quantity",
        "sales_in_value sales_out_value closing_value currency",
    ),
    "fact_demand_event": _table(
        "event_id", "customer_id product_id start_date end_date adjustment_type value", "description"
    ),
    "fact_product_value": _table(
        "product_id facility_id value_type unit currency effective_from", "amount_per_unit", "effective_to"
    ),
    "fact_actual_cost": _table("date facility_id product_id cost_type currency", "amount"),
    "fact_open_order": _table("order_id line_id", "origin_id destination_id product_id quantity unit due_date status"),
    "cfg_inventory_policy": _table(
        "facility_id product_id effective_from",
        "replenishment_method safety_stock_days coverage_days review_period_days minimum_order_quantity order_multiple",
        "effective_to",
    ),
    "cfg_shipping": _table(
        "origin_id destination_id product_id effective_from",
        "transit_days order_processing_days shipment_processing_days",
        "effective_to",
    ),
    "cfg_distributor_stock_target": _table(
        "distributor_id product_id effective_from", "target_stock_days", "effective_to"
    ),
    "cfg_planned_cost": _table(
        "facility_id product_id cost_type currency effective_from", "amount_per_base_unit", "effective_to"
    ),
    "cfg_transport_cost": _table(
        "origin_id destination_id product_id currency effective_from", "cost_per_base_unit", "effective_to"
    ),
    "cfg_storage_cost": _table(
        "facility_id product_id currency effective_from", "cost_per_unit_day handling_per_received_unit", "effective_to"
    ),
    "cfg_planning_grain": _table("grain_id", "group_by frequency target_column unit"),
    "cfg_forecast": _table("config_id", "settings", "revision"),
    "cfg_simulation": _table("config_id", "settings", "revision"),
    "fact_forecast": _table(
        "date product_id unit",
        "forecast_quantity",
        "method_used facility_id customer_id distributor_id brand category city",
    ),
    "daily_demand": _table("date facility_id product_id unit", "quantity"),
    "weights": _table("customer_id product_id unit", "share_pct"),
}

_DECIMALS = set(
    """
quantity gross_value net_value closing_quantity share_pct base_units_per_unit rate sales_in sales_out
sales_in_value sales_out_value closing_value value amount amount_per_unit amount_per_base_unit cost_per_base_unit
cost_per_unit_day handling_per_received_unit weight_kg volume_m3 latitude longitude quantity_factor
minimum_order_quantity order_multiple forecast_quantity
""".split()
)
_INTEGERS = set(
    """
year month iso_year iso_week day_of_week priority decimal_places shelf_life_days incubation_days
safety_stock_days coverage_days review_period_days transit_days order_processing_days shipment_processing_days
target_stock_days revision
""".split()
)
_DATES = set(
    """
date effective_from effective_to week_start month_start quarter_start year_start due_date available_date expiry_date
start_date end_date
""".split()
)
DTYPES = {
    "string": pl.String,
    "integer": pl.Int64,
    "decimal": pl.Decimal(28, 8),
    "date": pl.Date,
    "boolean": pl.Boolean,
    "json": pl.String,
    "string_list": pl.List(pl.String),
}


def field_type(name: str) -> Literal["string", "integer", "decimal", "date", "boolean", "json", "string_list"]:
    """Return the type declared for a canonical field."""
    if name in _DECIMALS or any(
        name.startswith(prefix) and name.removeprefix(prefix).isdigit() for prefix in ("lower_", "upper_")
    ):
        return "decimal"
    if name in _INTEGERS:
        return "integer"
    if name in _DATES:
        return "date"
    if name in {"is_active", "observed"}:
        return "boolean"
    if name == "group_by":
        return "string_list"
    if name == "settings":
        return "json"
    return "string"


def table_schema(name: str) -> Table:
    """Resolve a supported canonical table."""
    if name not in TABLES:
        raise Problem(422, "unknown_table", f"No canonical schema is registered for {name}.", "target")
    return TABLES[name]


def version_keys(name: str, declared: list[str] | tuple[str, ...] | None = None) -> tuple[str, ...]:
    """Resolve canonical fixed keys or an actual variable calculation grain."""
    canonical = table_schema(name).keys
    if not declared or name not in {"fact_forecast", "fact_demand"}:
        return canonical
    business = tuple(key for key in declared if key != "run_id")
    if len(set(business)) != len(business) or len(business) < 3 or not {"date", "unit"} <= set(business):
        raise Problem(422, "invalid_grain_keys", "Specify date, unit and distinct series dimensions.")
    return business


def parse(
    value: Value,
    kind: str,
    *,
    format: str | None = None,
    thousands: str | None = None,
    decimal: str = ".",
) -> str | date | bool | int | Decimal | list[str] | None:
    """Convert a raw field using explicitly declared formatting."""
    if value is None or value == "":
        return None
    text = str(value)
    if kind == "string":
        return text
    try:
        if kind in {"json", "string_list"}:
            import json

            parsed = json.loads(text)
            if kind == "json" and isinstance(parsed, dict):
                return json.dumps(parsed, sort_keys=True)
            if (
                kind == "string_list"
                and isinstance(parsed, list)
                and parsed
                and all(isinstance(item, str) for item in parsed)
            ):
                return parsed
            raise ValueError
        if kind == "date":
            return datetime.strptime(text, format).date() if format else date.fromisoformat(text)
        if kind == "boolean":
            if text.lower() in {"true", "1"}:
                return True
            if text.lower() in {"false", "0"}:
                return False
            raise ValueError
        if thousands:
            text = text.replace(thousands, "")
        text = text.replace(decimal, ".")
        if kind == "integer":
            return int(text)
        result = Decimal(text)
        if not result.is_finite():
            raise ValueError
        return result
    except (ValueError, InvalidOperation) as error:
        raise Problem(422, "invalid_cell", f"The value {value!r} cannot be parsed as {kind}.") from error


def schema_contract(name: str) -> Document:
    """Describe keys, field types and references for a durable schema revision."""
    table = table_schema(name)
    fields = {*table.keys, *table.required, *table.optional}
    subjects = {
        "product_id": "dim_product.product_id",
        "old_product_id": "dim_product.product_id",
        "new_product_id": "dim_product.product_id",
        "facility_id": "dim_facility.facility_id",
        "origin_id": "dim_facility.facility_id",
        "destination_id": "dim_facility.facility_id",
        "customer_id": "dim_facility.facility_id",
        "distributor_id": "dim_facility.facility_id",
        "ship_to_id": "dim_facility.facility_id",
        "supplier_id": "dim_facility.facility_id",
        "unit": "ref_unit.unit",
        "base_unit": "ref_unit.unit",
        "currency": "ref_currency.currency",
    }
    relationships = [
        {"field": column, "references": reference, "cardinality": "many_to_one"}
        for column, reference in subjects.items()
        if column in fields and reference.split(".")[0] != name
    ]
    return {
        "table": name,
        "revision": 1,
        **table.contract(),
        "relationships": relationships,
        "dependencies": sorted({item["references"].split(".")[0] for item in relationships}),
    }
