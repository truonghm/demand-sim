# Clean beverage supply chain history and incoming delivery

From the `demand-data-synth` directory, run the generator with Python 3.12 and the existing uv lockfile.

```sh
uv run --locked --no-dev python -m demand_data_synth --seed 42 --output-dir ./onboarding-fixture
```

Generation requires a new or empty output directory. The command refuses to overwrite an existing dataset. Seed 42 is the default. The command writes two CSV datasets: `baseline_history` covers 2022-01-01 through 2025-12-31, and `incoming_delivery` covers 2026-01-01 through 2026-03-31. It checks the monthly controls in both datasets and verifies continuity between them. You can rerun those checks with the same command and `--reconcile-only`. Importing the package reads no files and generates no history.

## Streaming output

`simulation.generate(seed, sink)` uses a `PartitionedSink` with one buffered CSV writer per table in each period. It writes shared references to both folders and routes daily rows directly to the appropriate folder. The CLI stages both folders together beside the output directory. It publishes the pair in one rename after all writers close and reconciliation passes.

Each folder records its own start and end dates in `run_settings.csv`. Reconciliation checks the shared settings and seed, consecutive periods, calendar labels, unique sales transaction keys, and the match between December closing stock and January opening stock. It tracks dispatches through receipts and checks the remaining orders at both cutoffs.

For ordinary error scenarios, use `baseline_history`. For append-mode scenarios, use both datasets as the loaded history and incoming delivery. Use `csv_output.read_csv(directory, table)` to read one row at a time. Write each scenario to a separate directory to preserve the clean inputs.

## Dates and customers

The baseline history covers 2022-01-01 through 2025-12-31. The calendar marks 2022 through 2024 as training and 2025 as holdout. The calendar marks Q1 2026 as `incoming`. Use `coverage.csv` to expand an assortment to its inclusive selling dates. A covered date with no sell-out lines has zero fulfilled sales. `customer_requests.csv` distinguishes zero requests from requests that stock could not fill. Coverage dates and allocation dates include the incoming period. `lifecycle.csv` records the first and last selling dates within the generated window.

The location ID is the customer key and ship-to ID. Chain stores share a key account. Other locations use their own ID as the key account. The current province name in the packaged administrative units maps directly to the planning model's `city` field. The original province and commune codes are text, including leading zeros. All business names are fictional.

## Demand and replenishment

[Configuration](src/demand_data_synth/config.py) defines the territory, packaging, demand and inventory settings. `run_settings.csv` records the effective constants and seed. Weekday, season, Tet and other holiday factors modify purchase probability. The Tet festival windows and recurring promotion schedules are synthetic operating assumptions. The calendar identifies event days, and `fact_demand_event.csv` records promotion dates and percent uplift. Product and customer dimensions carry the popularity and size factors used for frequency and order size. Each request draws one selling unit and routes to one distributor using the configured shares as probabilities. The distributor fills whole packs from available stock. Unfilled units become lost sales.

The factory supplies all confirmed orders and carries no simulated inventory. The warehouse and distributors start with the initial daily rate times the configured initial stock days for products selling on day one. Later launches start with zero stock. The simulation runs continuously through 2026-03-31. Each day starts with scheduled receipts, followed by customer sales, distributor reviews, then warehouse reviews. The warehouse processes distributor reviews in stable distributor order. It dispatches available stock on the order date. Unconfirmed quantities end with that decision and can be ordered again at a later review. Distributor receipts create sell-in records. Both distributor ownership types create sell-out records for customer sales.

Review days start on day zero and repeat at each facility's configured interval. Reviews run within the SKU's selling dates. The rate uses the trailing 28 complete calendar days through the review day, including zero-demand days. Distributors use requested customer base units. The warehouse uses requested distributor order quantities. Before 28 days are available, reviews use the configured initial daily rate. A positive-rate estimate reduces the stock position by demand over the lead time plus review interval minus one day. Position equals closing stock plus firm inbound units minus that demand estimate. When position is at or below safety quantity, order enough to reach safety plus coverage. Apply the minimum and round up to the next multiple. The simulation uses exact ratios for comparisons and rounding. The decision CSV shows decimal approximations, with history days and units available to reconstruct the exact ratio. A zero history-day field denotes use of the initial rate.

## CSV files

| Files | Contents |
|---|---|
| `dim_*`, `ref_unit`, `map_unit_conversion` | Planning master data. Product extras describe packaging and demand. Facility extras record geographic codes, ownership and customer size. Calendar extras mark holidays and the holdout. |
| `assortment`, `distributor_territory`, `map_supply_route`, `map_distributor_allocation`, `cfg_*` | Sourcing, routes, lead times and policy assumptions. Allocation shares are percentages. |
| `fact_sales_out`, `fact_sales_in` | Positive transaction lines. Convert quantities with the SKU conversion table. Sell-out carries the customer request ID. Sell-in carries the order ID and an internal-transfer flag. Use sell-out to measure end demand. |
| `opening_stock`, `fact_stock_snapshot`, `fact_distributor_balance`, `fact_open_order` | Initial stock, daily closes and distributor flows, plus firm orders still in transit at each folder's cutoff. The December 31 snapshot supplies the opening orders for January. The March 31 snapshot supplies the opening orders for April. Stock uses whole base units. Monthly stock refers to the last daily close of the month. |
| `coverage`, `lifecycle`, `fact_demand_event`, `customer_requests`, `daily_stock_ledger`, `order_decisions`, `dispatches`, `receipts`, `run_settings` | Supporting evidence. Join dispatch, receipt and sell-in on order and line ID. Join stock to sales on date, distributor and product. Review rows with a blank order ID resulted in zero orders. |
| `control_sales_out`, `control_sales_in`, `control_stock` | Controls derived during generation. All quantities use base units and month-start labels. The CSV check requires complete daily balance evidence for monthly sales, including zero totals, and complete month-end snapshots for stock. Differences use actual minus expected. |

CSV uses ISO dates, integer flags (0 or 1) and empty fields for absent values. Rows follow deterministic generation order, with daily activity in chronological order within each table and cutoff orders sorted by due date.

## Error scenarios

From the `demand-data-synth` directory, run one scenario per command.

```sh
uv run --locked --no-dev python -m demand_data_synth.error_scenarios E11 \
  --clean-dir ./onboarding-fixture --output-dir ./scenarios/E11
```

Use a new output directory for each scenario. If the clean directory is absent, the command generates and verifies the clean pair there. Use `--seed` to set the seed for that first run. Later runs reuse the pair. An incomplete pair or a missing suitable row produces an error.

| Code | File | Injected error |
|---|---|---|
| E01 | `dim_product.csv` | Remove the `product_name` column. |
| E02 | `dim_product.csv` | Set one `shelf_life_days` to `abc`. |
| E03 | `dim_facility.csv` | Clear one `facility_name`. |
| E04 | `dim_calendar.csv` | Write one `week_start` as YYYY/MM/DD. |
| E05 | `dim_calendar.csv` | Set one `month` to 13. |
| E06 | `fact_sales_out.csv` | Copy another line's transaction key. |
| E07 | `fact_sales_out.csv` | Use an unknown product ID. |
| E08 | `fact_sales_out.csv` | Use the selling distributor ID as the customer ID. |
| E09 | `map_supply_route.csv` | Set one origin to its destination. |
| E10 | `map_distributor_allocation.csv` | Change one 65/35 allocation to 60/35. |
| E11 | `fact_sales_out.csv` | Move an incoming sale to a covered day in a month before the latest baseline month for its customer, product and base unit. |

Use the scenario's `baseline_history` folder for E01 through E10. For E11, load `baseline_history` first and append `incoming_delivery`. E11 keeps the transaction key. Each scenario includes the complete pair.

Keep `ground_truth.json` outside the validation inputs. It records the error code, CSV path, record references and before and after values. Record 1 is the header. For E01, the values describe the header change and the record range includes all rows. The command rejects a clean directory that contains `ground_truth.json` to prevent two errors in one scenario.

To reverse a scenario, locate `reversal.replace_with_clean_csv` relative to the clean directory. Check that its SHA-256 checksum matches `reversal.sha256`. If it matches, copy the clean CSV over the file at the same relative path in the scenario directory.

The scenario command preserves the supplied control CSVs. Changes to sales references or dates can cause downstream reconciliation discrepancies. Use the ground truth to identify the injected change.
