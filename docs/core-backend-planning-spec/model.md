# Planning data model

## Conventions

A dataset version contains one table. Keys are unique within that version. A run pins one version per input role. Validate references against the versions selected together.

In the lists below, parentheses enclose the key. Fields after the dash are required unless marked `?`. IDs and codes are strings and keep leading zeros. Names, labels and enum values are strings. Dates are local business dates. Days and counts are integers. Flags are booleans. Quantities, factors, percentages and money use decimal(28,8) in storage. Use float64 for model fitting and metrics. Round monetary totals once to currency precision using half-up rounding. Serialize exact decimals as strings in JSON.

`date` identifies the start of a day, Monday week, month, quarter or year. Store frequency in version metadata. Convert period-end labels to period starts only under a recorded mapping. Stock snapshots represent the close of the labeled period. Do not sum stock across dates. Effective dates are inclusive, with a null end meaning open-ended. Select at most one record per business key and date.

## Entities and reference data

- `dim_product(product_id)` - product_name, base_unit, is_active, brand?, category?, subcategory?, product_range?, shelf_life_days?, incubation_days?, weight_kg?, volume_m3?. Weight and volume are per base unit.
- `dim_facility(facility_id)` - facility_name, facility_type, is_active, country?, region?, city?, district?, latitude?, longitude?, channel?, sub_channel?, key_account?, ship_to_id?. Types are `factory`, `warehouse`, `distribution_center`, `distributor`, `customer`. Coordinates are decimal degrees.
- `dim_customer` and `dim_distributor` are filtered views of `dim_facility`. Alias the ID as `customer_id` or `distributor_id`. Origin, destination, supplier and ship-to IDs also reference facilities.
- `dim_calendar(date)` - week_start, month_start, quarter_start, year_start, iso_week, iso_year, year, month, day_of_week. Generate one row per day including the forecast horizon.
- `ref_unit(unit)` - name, kind. Kinds are count, mass and volume.
- `ref_currency(currency)` - name, decimal_places. Use three-letter currency codes.
- `ref_exchange_rate(from_currency, to_currency, effective_from)` - effective_to?, rate. Multiply source value by the positive rate.

## Relationships

- `map_supply_route(origin_id, destination_id, product_id)` - priority. Lower values take precedence. Disallow self-links and tied priorities for one destination and product.
- `map_distributor_allocation(customer_id, product_id, distributor_id, effective_from)` - effective_to?, share_pct. Shares are percentages from 0 through 100.
- `map_product_replacement(old_product_id, effective_from)` - new_product_id, effective_to?, quantity_factor. Multiply historical quantity by this positive factor to express it in the successor's base unit.
- `map_unit_conversion(product_id, unit)` - base_units_per_unit. Use a positive factor. For example, 12 units per carton and 40 cartons per pallet give 480 units per pallet.

## Observations

Use the following field groups to keep transaction definitions consistent.

- `amounts` expands to quantity, unit, gross_value?, net_value?, currency?. Currency is required with any monetary value.
- `fact_sales_out(sale_id, line_id)` - date, distributor_id, customer_id, product_id, amounts.
- `fact_sales_in(sale_id, line_id)` - date, supplier_id, distributor_id, product_id, amounts.
- `fact_demand(date, customer_id, product_id, unit)` - quantity, gross_value?, net_value?, currency?, observed. Aggregate transaction lines to this grain. A supplied summary can use this table directly.
- `fact_stock_snapshot(date, facility_id, product_id, unit)` - closing_quantity, closing_value?, currency?. Optional batch detail goes in `fact_stock_batch(date, facility_id, product_id, batch_id)` with quantity, unit, expiry_date?, available_date?. Require batch totals to match the snapshot.
- `fact_distributor_balance(date, distributor_id, product_id, unit)` - sales_in, sales_out, closing_quantity, sales_in_value?, sales_out_value?, closing_value?, currency?. Values are gross. Use a common valuation basis for comparisons.
- `fact_demand_event(event_id)` - customer_id, product_id, start_date, end_date, adjustment_type, value, description?. Types are incremental quantity per period or percent uplift.
- `fact_product_value(product_id, facility_id, value_type, unit, currency, effective_from)` - effective_to?, amount_per_unit. Types are gross price, net price and unit cost. Use codes `gross_price`, `net_price`, `unit_cost`.
- `fact_actual_cost(date, facility_id, product_id, cost_type, currency)` - amount. Cost types include storage, handling, transport and procurement.
- `fact_open_order(order_id, line_id)` - origin_id, destination_id, product_id, quantity, unit, due_date, status. Accept `ordered`, `processing` or `in_transit`. Count each line once.

For monthly sales summaries without transaction IDs, use the declared period, parties, product and unit as the uniqueness check before aggregation. Preserve source row IDs for traceability. Do not manufacture unique transaction IDs to conceal duplicate summaries.

## Settings

- `cfg_inventory_policy(facility_id, product_id, effective_from)` - effective_to?, replenishment_method, safety_stock_days, coverage_days, review_period_days, minimum_order_quantity, order_multiple. Methods are `continuous`, `periodic`, `none`. Quantities use base units.
- `cfg_shipping(origin_id, destination_id, product_id, effective_from)` - effective_to?, transit_days, order_processing_days, shipment_processing_days.
- `cfg_distributor_stock_target(distributor_id, product_id, effective_from)` - effective_to?, target_stock_days.
- `cfg_planned_cost(facility_id, product_id, cost_type, currency, effective_from)` - effective_to?, amount_per_base_unit.
- `cfg_transport_cost(origin_id, destination_id, product_id, currency, effective_from)` - effective_to?, cost_per_base_unit.
- `cfg_storage_cost(facility_id, product_id, currency, effective_from)` - effective_to?, cost_per_unit_day, handling_per_received_unit.
- `cfg_planning_grain(grain_id)` - group_by (ordered list of dimension columns), frequency, target_column, unit.
- `cfg_forecast(config_id)` and `cfg_simulation(config_id)` store the typed settings in [forecasting](forecasting.md) and [simulation](simulation.md). Store revisions with the profile.

## Calculated tables

Prefix each result key with `run_id`. Persist the selected group columns as ordinary typed fields. `series` below expands to those columns plus unit. `stock_key` expands to date, facility_id, product_id and unit.

- `fact_baseline_demand(date, series)` - observed_quantity, adjustment_quantity, baseline_quantity, observed.
- `fact_forecast(date, series)` - forecast_quantity, method_used, optional lower and upper bounds per requested level.
- `fact_forecast_accuracy(cutoff, series, method)` - horizon, sample_count, mae, rmse, mape?, smape, wmape?. Return overall scores separately.
- `fact_inventory_projection(stock_key)` - opening, receipts, expired, shipped, closing, outstanding, stock_position, projected_available, stock_value?, currency?.
- `fact_replenishment_order(order_id)` - date, origin_id, destination_id, product_id, unit, quantity, due_date, status.
- `fact_distributor_projection(date, distributor_id, product_id, unit)` - opening, target_closing, requested_in, delivered_in, requested_out, actual_out, closing.
- `fact_demand_fulfillment(stock_key)` - requested, fulfilled_today, backlog_filled, lost, backlog_end.
- `fact_inventory_movement(movement_id)` - date, facility_id, product_id, unit, movement_type, signed_quantity, batch_id?, order_id?.
- `fact_simulation_summary(facility_id, product_id, unit)` - requested, shipped, lost, fill_rate?, average_closing, stockout_days, expired, total_cost?, currency?. Return cost breakdown and network totals separately.
