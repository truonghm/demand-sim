# Simulation

Use `simulate_supply_chain` with Polars frames and `SimulationSettings` to project daily stock and calculate orders. `project_inventory` supports fixed receipts, and `project_distributor_stock` calculates period balances and inbound requirements. Result objects expose ledger, movement, fulfillment, review and summary frames with diagnostics. Dates are local business dates and quantities use normalized base units.
