# End-to-end testing for the planning demo

Run the planner's workflows through the [HTTP API](api.md) in order, A then B then C. Use the real worker, storage and calculations. Check only what a caller can observe in responses, reports and published results. The actions below describe how to obtain those results. They do not require assertions after each request.

| Workflow | Business question | Primary capabilities |
|---|---|---|
| A. Prepare planning data | Can I trust the data I am about to use? | Import, mapping, validation, correction, approval and reconciliation |
| B. Forecast and compare replenishment policies | How much should I order, and what happens if I change my inventory policy? | Aggregation, forecasting, allocation, simulation and comparison |
| C. Process the next delivery | Can I safely incorporate the next quarter's data using the existing configuration? | Saved profiles, incremental validation, historical continuity and reconciliation |

Write the sequence before implementing backend business logic. Mark it as `integration` and run it with `uv run pytest -m integration`. Stop at the first failure. Fix the missing behavior and rerun from A. Keep unit tests, separate endpoint tests, performance targets and forecast accuracy thresholds outside this plan.

Keep the input files, planning settings and expected business outcomes fixed. Focus assertions on the final results a planner sees. If an intermediate response changes, adapt how the test passes its data to the next request. Resolve [unspecified API details](api.md#implementation-decisions) during implementation. If two requirements imply different business outcomes for the same inputs, flag the conflict before changing an expectation.

## Shared fixtures and comparison rules

The [seed 42 CSV files](../../packages/demand-data-synth/README.md) listed below must already exist. The backend tests read these files and never generate them.

Start each run with a fresh test state. A prepares the accepted baseline once. Pass its dataset version IDs and profile revision to B and C in memory. No state from an earlier test run is required.

| Workflow | Input |
|---|---|
| A | E10 `baseline_history` and the planner's approved 65/35 split |
| B | A's corrected baseline, including the December 31 stock snapshot and open orders |
| C | A's accepted history and profile, then E11 `incoming_delivery`, then clean `incoming_delivery` |

Keep `ground_truth.json` outside the uploaded data. Use the control CSVs for expected totals. Use the figures below as fixed references for this fixture revision. If the generator changes, review the affected values against the source CSVs before updating them. Express expected values and relationships directly in the tests. Full expected output CSVs are unnecessary. Never derive expected values from a previous backend run.

Compare counts, identifiers, dates and whole units exactly. Compare decimal quantities at the declared precision. Allow an absolute difference of 0.000001 for unrounded floating-point metrics. Match rows by business keys. Follow pagination when a check needs the complete result. Use the returned job result tables for asynchronous operations.

### Seed 42 reference data

These figures describe the files. Only the expected outputs in each workflow determine whether the test passes.

| Dimension | Generated data |
|---|---:|
| Products | 24 |
| Customers | 62 |
| Distributors | 4 |
| Warehouses | 1 |
| Factories | 1 |
| Cities | 3 |
| Customer-product combinations | 1,069 |
| Distributor allocation records | 1,565 |
| Supply routes | 120 |
| Historical days | 1,461 |
| Historical sales transactions | 202,861 |
| Historical sales volume in base units | 6,877,978 |
| Historical promotion events | 928 |
| Historical replenishment decisions | 30,642 |
| Historical stock snapshots | 175,320 |
| Open orders at December 2025 close | 39 |
| Incoming sales transactions | 12,874 |
| Incoming sales volume in base units | 427,500 |

All 14,976 historical controls and 936 incoming controls reconciled successfully. Continuity checks passed.

## Workflow A — Prepare planning data

A beverage company supplies historical sales, product and facility records, distributor allocations and supply settings. The planner needs a reconciled dataset. One customer-product allocation leaves 5% of demand unassigned.

| Customer | Product | Distributor | Clean share | Incorrect share |
|---|---|---|---:|---:|
| LOC-001 | SKU-002 | A | 65% | 60% |
| LOC-001 | SKU-002 | B | 35% | 35% |
| | | **Total** | **100%** | **95%** |

Both individual percentages are valid. The planner confirms the intended split because the total alone cannot identify which share to change.

### Actions

1. Import and profile the E10 baseline. Use the product, facility, calendar and unit tables, unit conversions, sell-out lines, coverage, distributor allocations, supply routes, shipping settings, inventory policies, stock snapshots and open orders. Map the source columns and convert sell-out quantities to base units. Count only sell-out as demand. Within a covered day, no sales lines means zero fulfilled sales.
2. Validate the mapped data. Preview changing distributor A's share from 60% to 65% for LOC-001 and SKU-002. Leave B's share unchanged.
3. Record technical approval and attempt to apply the preview. Then record planner confirmation for the same preview and apply it.
4. Revalidate, reconcile monthly sell-out against `control_sales_out.csv` and save the approved client profile.

### Expected outputs

| Result | Expected value |
|---|---|
| Validation report | E10 for LOC-001 and SKU-002. The active shares total 95%. |
| Correction preview | One allocation row changes. The new total is 100%. |
| Apply with technical approval alone | HTTP 403. The published allocation version stays unchanged. |
| Apply after both approvals | The new version contains 65% for A and 35% for B. No blocking issues remain for the selected inputs. |
| Historical sell-out | 202,861 transaction lines and 6,877,978 base units. The allocation correction changes sales by zero units. |
| Normalized sale | Sale `REQ-2022-01-01-0001`, line 1, contains 36 base units for SKU-007 from 6 cartons of 6 units each. |
| Monthly sell-out reconciliation | Every requested control passes with zero difference. |
| Saved profile | The returned revision includes the approved mappings and unit conversion settings. |

## Workflow B — Forecast and compare replenishment policies

The planner wants to compare two distributor safety stock policies for Q1 2026. Use the same set of products for the historical comparison, forecast and simulations. This is a scoped comparison of SKU-001 through SKU-020. These products have continuous history over the full period.

| Products | Historical availability |
|---|---|
| SKU-001 through SKU-020 | Complete history |
| SKU-021 | Launched April 2023 |
| SKU-022 | Launched July 2024 |
| SKU-023 | Discontinued September 2023 |
| SKU-024 | Discontinued September 2024 |

### Settings

| Parameter | Value |
|---|---|
| Historical training window | January 2022 to December 2024 |
| Historical evaluation window | January to December 2025 |
| Candidate grain A | Product, month |
| Candidate grain B | Product, city, month |
| Evaluation grain | Product, month |
| Forecast method | AutoARIMA with a seasonal period of 12 months and naive fallback |
| Benchmark | Naive |
| Final forecast history | January 2022 to December 2025 |
| Final forecast grain | Product, month |
| Forecast horizon | January to March 2026 |
| Simulation horizon | January 1 through March 31, 2026 (90 days) |
| Shortage handling | Lost sales |
| Baseline distributor safety stock | 4 days |
| Alternative distributor safety stock | 8 days |
| Other policy settings | Unchanged |

### Actions

1. Prepare monthly demand from normalized customer sales. Evaluate both grains over 2025. Sum city predictions by product and month before comparing them with product-level observations.
2. Forecast Q1 2026 at the selected product grain. Allocate each monthly quantity to customers using 2025 sales shares and uniformly across calendar days. Use the supplied customer-product shares to distribute demand to distributors. Apply the [allocation rules](forecasting.md#allocate-a-forecast) at the declared precision.
3. Use December 31 closing stock and open orders for the selected products. Run both simulations with the same daily demand, opening conditions, routes and dates. Change only distributor safety stock days. Request the comparison report.

### Expected outputs

#### Grain comparison and forecast

| Result | Expected value |
|---|---|
| Evaluation scope for each grain | 240 product-month observations and 1,757,199 base units for 2025 |
| Naive benchmark for SKU-001 at product grain | Mean absolute error of 9,866 / 12, approximately 822.166667 units |
| Q1 forecast | 60 distinct product-month rows covering each selected product in January, February and March 2026. All quantities are finite and nonnegative. |
| Forecast method | The returned `method_used` identifies AutoARIMA or the configured fallback. The diagnostics explain any fallback. |

The naive benchmark repeats the December 2024 quantity of 6,290 units for SKU-001. Its absolute errors against the 12 monthly sales totals in 2025 sum to 9,866 units. Neither grain nor method needs to outperform another. Do not require exact AutoARIMA predictions or inspect model calls.

#### Allocation and simulation

| Result | Expected value |
|---|---|
| Daily allocation | For each product and month, daily customer totals and daily distributor totals each sum to the parent forecast at the declared precision. |
| Opening inventory for distributor A, SKU-001 | Both projections start with 489 physical units on January 1. |
| Outstanding order `ORD-2025-12-31-A-SKU-001` | Each run reports one receipt of 648 units on January 2. |
| Daily inventory projections | Closing stock stays nonnegative and equals opening stock plus receipts minus customer shipments and transfer dispatches. Expiry is disabled. |
| Policy comparison | Distributor safety stock changes from 4 to 8 days. The reported changes in ordered units, average stock, fill rate and missed sales equal the 8-day result minus the 4-day result. |

Either policy can produce the better result. The historical simulation supplies opening conditions. Its later actual orders and stock balances are not expected values for the forecast-driven simulations.

## Workflow C — Process the next delivery

The planner receives Q1 2026 sales. One transaction is dated before the latest loaded month for the same customer, product and normalized unit. Its transaction key remains unique.

| Field | Value |
|---|---|
| Customer | LOC-001 |
| Product | SKU-001 |
| Latest historical sale | 2025-12-20 |
| Correct incoming date | 2026-01-01 |
| Incorrect incoming date | 2022-01-19 |
| Quantity | 4 cartons |
| Normalized quantity | 48 units |

### Actions

1. Use the accepted sales version and profile revision from A.
2. Use the profile to map the E11 incoming `fact_sales_out.csv`. Validate each transaction in append mode at monthly frequency by customer, product and normalized base unit.
3. Submit the clean Q1 `fact_sales_out.csv` as the corrected file. Validate it and reconcile monthly sell-out against the incoming `control_sales_out.csv`. Apply the [change and approval protocol](quality.md#change-and-approval-protocol) to append it to the accepted baseline.
4. Retrieve the original and combined sales results.

### Expected outputs

| Result | Expected value |
|---|---|
| E11 report | One backdated sale, `REQ-2026-01-01-0001`, line 1, dated 2022-01-19 for LOC-001 and SKU-001. No duplicate transaction key. |
| Accepted sales after the invalid delivery | The current version remains the original baseline. |
| Corrected delivery | No E11 issue. All requested incoming controls pass with zero difference. |
| Original version after append | 202,861 sales lines and 6,877,978 base units through December 2025. |
| Q1 contribution | 12,874 sales lines and 427,500 base units. |
| Combined version | 215,735 unique sales lines and 7,305,478 base units through March 2026. The corrected sale appears once on January 1, 2026. |

The workflow ends when the accepted history is ready for planning. It does not require replacing a historical period or forecasting beyond March 2026.
