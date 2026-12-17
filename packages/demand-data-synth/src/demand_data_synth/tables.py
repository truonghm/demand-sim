"""Table schemas and the output interface for generated rows."""

from dataclasses import dataclass
from datetime import date
from typing import Protocol

type Cell = str | int | float | date | None
type Row = tuple[Cell, ...]

FIELDS = {
    "dim_product": "product_id product_name base_unit is_active brand category subcategory product_range shelf_life_days container_type volume_ml demand_pattern popularity",
    "dim_facility": "facility_id facility_name facility_type is_active country city channel sub_channel key_account ship_to_id province_code commune_code ownership customer_size",
    "dim_calendar": "date week_start month_start quarter_start year_start iso_week iso_year year month day_of_week holiday partition",
    "ref_unit": "unit name kind",
    "map_unit_conversion": "product_id unit base_units_per_unit",
    "assortment": "customer_id product_id",
    "coverage": "customer_id product_id effective_from effective_to",
    "lifecycle": "product_id launch_date last_selling_date",
    "distributor_territory": "distributor_id province_code priority",
    "map_distributor_allocation": "customer_id product_id distributor_id effective_from effective_to share_pct",
    "map_supply_route": "origin_id destination_id product_id priority",
    "cfg_shipping": "origin_id destination_id product_id effective_from effective_to transit_days order_processing_days shipment_processing_days",
    "cfg_inventory_policy": "facility_id product_id effective_from effective_to replenishment_method safety_stock_days coverage_days review_period_days minimum_order_quantity order_multiple initial_daily_demand initial_stock_days",
    "fact_demand_event": "event_id customer_id product_id start_date end_date adjustment_type value description",
    "customer_requests": "request_id date distributor_id customer_id product_id quantity unit requested_base_units fulfilled_base_units lost_base_units event_id",
    "fact_sales_out": "sale_id line_id date distributor_id customer_id product_id quantity unit request_id",
    "fact_sales_in": "sale_id line_id date supplier_id distributor_id product_id quantity unit order_id internal_transfer",
    "opening_stock": "date facility_id product_id unit opening_quantity",
    "fact_stock_snapshot": "date facility_id product_id unit closing_quantity",
    "fact_distributor_balance": "date distributor_id product_id unit sales_in sales_out closing_quantity",
    "daily_stock_ledger": "date facility_id product_id unit opening_quantity receipts customer_shipments transfer_dispatches closing_quantity outstanding",
    "order_decisions": "decision_id date origin_id destination_id product_id unit due_date history_days history_quantity closing_quantity outstanding protection_days position safety_quantity coverage_quantity raw_quantity order_quantity dispatched_quantity unfilled_quantity order_id",
    "dispatches": "order_id line_id date origin_id destination_id product_id quantity unit due_date",
    "receipts": "order_id line_id date origin_id destination_id product_id quantity unit",
    "fact_open_order": "order_id line_id origin_id destination_id product_id quantity unit due_date status",
    "control_sales_out": "date distributor_id product_id unit expected_quantity",
    "control_sales_in": "date distributor_id product_id unit expected_quantity",
    "control_stock": "date facility_id product_id unit expected_quantity",
    "run_settings": "setting value",
}


class RowSink(Protocol):
    """Receive rows in generation order."""

    def add(self, table: str, *values: Cell) -> None:
        """Accept one row in the field order defined by FIELDS."""
        ...


@dataclass(frozen=True)
class PartitionedSink:
    """Write shared reference rows to both periods and route dated rows by business date."""

    baseline: RowSink
    incoming: RowSink
    incoming_start: date

    def add(self, table: str, *values: Cell) -> None:
        """Write a shared reference row."""
        self.baseline.add(table, *values)
        self.incoming.add(table, *values)

    def for_date(self, day: date) -> RowSink:
        """Select the period containing the event or snapshot date."""
        return self.incoming if day >= self.incoming_start else self.baseline
