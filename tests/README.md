# Planning demo integration test

Run from the workspace root with uv and Python 3.12.

```sh
uv run pytest -m integration
```

The test calls the real planning API over HTTP. For a complete run, use a local integration stack with its worker, PostgreSQL, Redis and Garage running and the demo identities seeded. The default API URL is `http://127.0.0.1:8000`. The test creates a unique dataset and profile namespace and fresh job keys on each run. It uses the versions returned in that run and does not delete service data. Workflows A, B and C run in one pytest case. A failure stops the sequence. B and C both use A's accepted versions, and C also uses A's saved profile.

| Environment variable | Default |
|---|---|
| `PLANNING_API_URL` | `http://127.0.0.1:8000` |
| `PLANNING_CLIENT_ID` | `demo` |
| `PLANNING_TECHNICAL_REVIEWER_ID` | `technical` |
| `PLANNING_PLANNER_REVIEWER_ID` | `planner` |
| `PLANNING_HTTP_TIMEOUT_SECONDS` | `120` per HTTP request |
| `PLANNING_JOB_TIMEOUT_SECONDS` | `600` per job |

## Fixture files

The seed 42 fixture tree must already exist at the workspace root under `fixtures/`. Tests read the existing files.

| Use | Path under `fixtures/seed-42/` |
|---|---|
| Historical inputs and sell-out controls | `E10/baseline_history/` |
| Backdated incoming sale | `E11/incoming_delivery/fact_sales_out.csv` |
| Corrected incoming sales and controls | `clean/incoming_delivery/` |

To verify the supplied files, run `(cd fixtures && sha256sum -c --quiet SHA256SUMS)`. The expected SHA-256 of `fixtures/SHA256SUMS` is `95f27a6c5bceaaa09c081417790c8ad1dc16490530480762fbde902df8d030f2`.

## Monthly sell-out controls

The test requests controls for distributor, product and month combinations with coverage. It joins the fixture coverage and allocation intervals on customer and product. An overlap on any day in the month qualifies that distributor and product. This selects 4,260 baseline controls and 264 incoming controls.

Covered months with no sell-out lines contribute explicit observed zero rows to the monthly reconciliation. This applies to 11 baseline and two incoming controls. Every requested control must match a row and pass with zero difference. The test excludes the 348 baseline and 24 incoming controls outside coverage because the absence of sales rows outside coverage does not establish an observed zero.

## HTTP contract choices

The tests use the `/v1` routes in the planning specification. For fields left open by that specification, the test phase defines these choices for the backend phase to implement or resolve.

- Synchronous responses expose operation fields in `data`. Creation responses use HTTP 201. A dataset creation or change publication returns `dataset_id` and `version_id`. The dataset version list exposes `current_version_id`. Rows and issues use `data.rows` and `data.next_cursor`.
- A proposed mapping returns `data.mapping`, and its preview carries the dataset name and any ordered transformations. Previews expose `preview_id`, `preview_hash` and `impact`. Validation exposes `blocked_rules` and lists issues with business keys and offending values. Append validation passes the accepted history separately from the staged mapped delivery. The append preview pins the successful validation and accepted parent.
- Calculations and job result manifests expose named tables under `data.tables` with a `version_id` on each entry. Evaluation returns pooled sample count and volume in `diagnostics.overall`, and forecasting explains fallbacks in `diagnostics.series`. Daily allocation returns customer and distributor tables with a location in `facility_id`. It preserves parent quantities to eight decimal places.
- The simulation request selects the preceding close for opening inventory and applies a distributor safety stock override. Each simulation manifest exposes its four network KPIs under `diagnostics.network_totals`. Comparison returns each run's input versions and KPI values, the changed settings, and the candidate-minus-baseline deltas. The movement codes used in the ledger checks are `receipt`, `customer_shipment` and `transfer_dispatch`.
