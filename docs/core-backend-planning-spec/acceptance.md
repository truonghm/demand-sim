# Planning acceptance criteria

The planner must be able to explain how source data affects demand, stock and orders. The [testing plan](testing.md) specifies the inputs and observable results for the following sequence. The component specifications define the calculations.

## Workflow A — Prepare planning data

- The planner can trace a normalized quantity to the source rows, original units and product conversion factors. Identifiers retain leading zeros.
- The planner can inspect the effect of proposed changes on rows and totals before approval. The saved profile contains the approved mapping and transformations.
- The planner can see the 95% allocation and preview the corrected 65/35 split. Technical approval alone leaves the allocation unchanged. Applying the correction also requires planner confirmation.
- The selected data passes all applicable blocking checks. Sales quantities agree exactly with independent controls for the same products, periods and units. Missing coverage remains distinguishable from observed zero sales.
- Customer sales count once toward demand. Receipts from suppliers and transfers between facilities remain separate from customer sales.

## Workflow B — Forecast and compare replenishment policies

Use the accepted baseline from A. Limit the comparison to the 20 products with complete history. Report forecast error for context. No accuracy threshold or ranking determines success.

### Compare planning grains

- The planner can compare at least two planning grains against the same held-out observations, evaluation grain and horizon. Training and allocation weights use only information available at the cutoff.
- The comparison shows forecast error, evaluated volume and sample count alongside a naive benchmark. The planner can see which series were excluded and why.
- The Q1 2026 forecast identifies the method used for each series and explains any fallback from AutoARIMA.
- The forecast at the selected grain can be allocated to daily product and location quantities. Each parent total is preserved at the declared precision.

### Compare replenishment policies

- The planner can trace an order from stock position and expected demand through the applicable policy, order multiple and lead time to the scheduled receipt.
- Daily closing stock reconciles with opening stock and recorded movements. Stock stays nonnegative. Outstanding orders remain visible until received, and each receipt counts once.
- The two runs use identical demand, opening stock, open orders, routes and dates. Only the declared policy settings change.
- The comparison shows how the policy change affects order quantities, average stock, fill rate and missed sales. The planner can trace a difference to the daily ledger.

## Workflow C — Process the next delivery

- The planner can reuse the profile from A and identify the backdated Q1 sale in the validation report. The invalid delivery leaves the accepted history unchanged.
- The corrected incoming file agrees with the Q1 sales controls. Appending it creates a new version that contains each transaction once.
- The planner can retrieve the original history through December 2025 and the combined history through March 2026. The workflow ends with the combined history ready for planning.
