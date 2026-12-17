# Simulation package

## Interface and assumptions

Expose `calculate_safety_stock`, `calculate_stock_coverage`, `calculate_replenishment`, `project_inventory`, `project_distributor_stock`, `simulate_supply_chain` and `calculate_service_level`. Each accepts typed settings and only the Polars frames it needs. Return named frames matching the [model](model.md) and diagnostics. Use deterministic daily steps with stable sort order and a receipt queue indexed by date.

```json
{
  "start_date":"2026-01-01", "days":90,
  "demand_source":"forecast", "lookback_days":28,
  "supply_mode":"unlimited", "shortage_mode":"lost_sales",
  "expiry_enabled":false, "include_costs":false,
  "tail_policy":"repeat_last"
}
```

Require start date and positive days. Other defaults are shown above. Inputs are opening stock at the preceding close, complete daily demand by facility and product, optional open orders, and effective policies, routes and shipping parameters for replenished products. Normalize to base units. Reject negative physical demand and negative opening stock. Report missing cells separately from zero. A projection with fixed receipts can run without replenishment settings.

Daily demand can come from a supplied plan, an allocated forecast or a repeated historical daily mean. Map customer demand to stocking facilities via the selected route or distributor shares. Keep direct distributor sales out as an alternative. Use one source for each product and destination. For a multi-level network, upstream requirements come from downstream orders. Never charge the same end sale twice.

## Review and order calculation

Review after today's shipments. Continuous review runs daily. Periodic review runs on day zero and every `review_period_days` thereafter. Method `none` skips new orders. Use nonnegative safety and coverage days and a positive review period and order multiple.

1. Select the highest-priority active route. Lead time `L` is transit plus order and shipment processing days. Require at least one day for a replenished route. An order placed at the close of day `t` is due at the start of `t + L`.
2. Let `R` be 1 for continuous review or the configured interval. The protection window `P = L + R - 1` covers the next P demand days. Estimate projected available stock as usable closing stock minus outstanding customer backlog minus demand over those days. Keep a negative projection as a deficit.
3. Add unexpired incubating stock and outstanding inbound quantities once to obtain stock position. Count an order in exactly one state. This simplified policy counts all firm inbound supply. Daily fulfillment still waits for actual availability.
4. For historical mode use mean daily demand over the configured complete lookback. Safety quantity is mean times safety days. Coverage quantity is mean times coverage days. In forecast mode use mean forecast over the protection window for safety and sum demand over the next coverage days immediately after that window for coverage. For dates beyond available forecasts use `repeat_last` with a warning or `error`. Interior gaps always fail.
5. If position exceeds safety quantity, order zero. Otherwise calculate `max(0, safety + coverage - position)`. For a positive result enforce the minimum and round up to an order multiple. Record the position, safety, coverage, raw quantity and rounded quantity for each decision.
6. Stock coverage in days is usable closing stock divided by mean daily demand. Return null with a zero-demand reason when the denominator is zero.

## Daily ledger

Process facilities in stable ID order within each stage. Use a directed acyclic network for multiple levels. Reject cycles and missing sources before starting.

1. Expire batches with expiry date on or before today, then receive due deliveries. Track incubation until the availability date. Use earliest expiry first for shipments. If expiry is enabled require batch dates or a declared shelf life from receipt. Closing physical stock includes incubating stock.
2. Fill previous backorders first, then today's customer requests. In `lost_sales` mode record unsatisfied demand as lost. In `backorder` mode carry it forward. Never let physical inventory go negative.
3. Calculate all review decisions from the same post-demand state. Unlimited external supply confirms the entire order. In `constrained` mode reserve and dispatch from usable source inventory in destination ID then order ID order. Decrease source stock once at dispatch. Schedule only dispatched quantities. Mark a shortfall as unconfirmed and allow the next review to reorder it. Internal routes always draw from source stock.
4. Record receipts, expiry, customer shipments and transfer dispatches as signed movements. Verify `closing = opening + receipts - expired - customer_shipments - transfer_dispatches`. Record pending inbound separately. Carry closing balances to tomorrow. Retain orders due after the run horizon.
5. Return projections, fulfillment, orders, movements, summaries and warnings. Report customer service separately from transfers. Fill rate equals total same-day fulfilled demand divided by total new demand, null for zero requests. Count days with unfilled new demand. Average closing stock is the arithmetic mean of daily closes.

When costing is enabled, use effective unit cost times closing quantity for stock value. Charge daily storage on closing quantity, handling on receipts and transport on dispatches. Apply selected planned variable costs once to their defined basis, such as procurement on external receipts. Keep inventory value separate from period expense. Report missing cost inputs as incomplete with the unpriced quantity. Only aggregate common currencies.

## Distributor projection

For each period and product, use the opening from the prior close. Compute average daily sales out as period demand divided by calendar days. Allow an explicitly supplied historical daily rate instead. Target close is the rate times target stock days.

- Raw required sales in equal target close plus requested sales out minus opening. Warn on a negative value and set requested inbound to zero.
- Unlimited mode delivers the request. Constrained mode uses confirmed receipts. Actual sales out are the smaller of requested sales out and opening plus delivered receipts.
- Closing stock equals opening plus delivered receipts minus actual sales out. Report unmet sales and the gap to target. Use this as a separate period calculation or feed requested inbound into a daily route. Never create a second order for the same need.

## Scenario comparison

Pin the same opening, demand, dates, units and routes. Change one or more declared settings, such as safety stock days. Return side-by-side inputs, changed settings and candidate minus baseline deltas for ordered units, fill rate, missed sales, average stock and costs. Label unavailable measures. Reject comparisons across incompatible horizons or units.
