# HTTP contracts

Mount all routes under `/v1`. Use FastAPI and typed Pydantic models with unknown fields rejected. Publish request and response examples through OpenAPI. Resolve `X-Client-Id` and `X-Reviewer-Id` against seeded demo identities. These headers are for local demonstrations only. Derive reviewer permissions from stored roles.

## Implementation decisions

The [testing plan](testing.md) defines the demo inputs and required business results. Where the route tables leave details open, choose the simplest design that supports those workflows. You can define request fields, register additional transformations or add supporting routes as needed. Document the resulting contract in OpenAPI.

For example, a caller must be able to correct one allocation after approval and append an accepted delivery while preserving the original sales version. The implementation can decide how to express each operation. Preserve the [approval and versioning rules](quality.md#change-and-approval-protocol) in either case.

## Shared shapes

- `inputs` maps role names to immutable version IDs. A role usually matches a table name. Use `source` for a raw part and `history` for an already prepared series. The endpoint validates each role's schema. Callers upload files and refer to data by ID. Resolve Garage object keys on the server. Never accept object keys or filesystem paths from a caller.
- `settings` is the operation-specific object defined in the component documents. A profile reference contains `profile_id` and `revision`. Explicit settings override saved defaults. Persist the resolved settings.
- Synchronous results return `id`, `status`, `data`, `warnings` and `open_items`. Tables return version ID, row count, schema and a preview. Use GET for paginated rows with `limit` (default 50, maximum 500), opaque `cursor`, and `next_cursor`. Filter by exact field values and inclusive date bounds. Enforce stable key order.
- Return 201 for creation, 200 for reads and calculations, 202 for queued work. Error bodies contain `code`, `message`, `field`, `details`, `retryable` and `request_id`. Use 403 for missing approvals or role, 404 for unknown resources, 409 for stale or conflicting versions, 413 for excessive size, 415 for unsupported format and 422 for invalid settings or input contracts. A completed validation with bad rows returns a report.

## Data and changes

| Method and route | Request | Result |
|---|---|---|
| POST /imports | Multipart file and optional read settings | Import ID and part manifest |
| POST /imports/preview | import_id, parts with ranges and read settings | Raw sample, source coordinates and parse warnings |
| POST /datasets | name, table_name, import_id, part, read_settings | Dataset and first immutable raw version |
| GET /datasets/{id}/versions | Optional cursor | Versions, parents and operation summaries |
| GET /versions/{id}/rows | Filters and cursor | Rows and schema |
| GET /schemas/{table} | Optional revision | Fields, keys and dependencies |
| POST /profiles | inputs, optional sample_size | Column statistics, samples and scope |
| POST /profiles/coverage | inputs, grain, start_date, end_date | Observed, missing and zero periods per series |
| POST /grains/analyze | inputs, candidate_grains, window | Comparable coverage, volume and exceptions |
| POST /mappings | inputs, target, optional profile reference | Proposed bindings and unmet dependencies |
| POST /mappings/preview | inputs, mapping | Change preview for a target dataset |
| POST /transformations/preview | inputs, target, steps | Ordered change preview and impact |
| POST /changes/{id}/decisions | decision, scope, notes, preview_hash | Recorded approval or rejection |
| POST /changes/{id}/apply | preview_hash, expected_parent_id or null for creation | Published version and impact |
| GET /validation-rules | Optional table | Rule definitions and current revisions |
| POST /validations | inputs or preview_id, rule_set, mode | Counts, examples, blocked rules and open items |
| GET /validations/{id}/issues | Optional code and cursor | Full paginated issue list |
| POST /control-totals | Control fields from the runtime spec | Saved control ID |
| POST /reconciliations | inputs, control_ids, internal_checks | Per-check actual, expected, delta and status |
| POST /client-profiles | Name and settings | First profile revision |
| POST /client-profiles/{id}/revisions | base_revision and changed settings | New immutable revision |
| GET /client-profiles/{id} | Optional revision | Resolved profile with recorded decisions |
| POST /client-profiles/{id}/compare | revision, incoming versions | Schema drift, new values and affected steps |

Use `approve` or `reject` for decisions and `technical` or `meaning` for scope. A rejection blocks apply. Provide `initial`, `append` and `replace_period` validation modes. Preview results include a `preview_hash` covering inputs, settings and output. Applying a mapping to a new table includes its dataset name in the preview.

## Planning

All calculation POSTs accept `inputs` and `settings`. A synchronous calculation publishes a derived result with its own run ID using the [storage and publication rules](runtime.md#publishing-data). It never changes the current input version. Persisted changes to planning inputs use the preview protocol.

| POST route | Required inputs | Result |
|---|---|---|
| /grains/aggregate | history and dimensions needed for grouping | Aggregated series with coverage |
| /demand/adjust | history, fact_demand_event | Baseline and adjustment quantities |
| /demand/disaggregate | fact_forecast and weights or history | Child series and conservation check |
| /allocations/estimate | fact_sales_out | Proposed distributor shares |
| /replenishments/calculate | Stock, demand, policy, shipping, route and optional open orders | Order calculation and intermediate quantities |
| /distributors/project | Opening, sales out, targets and optional receipts | Period balances and shortfalls |
| /forecasts | history and optional reference frames | Forecast job |
| /forecasts/evaluate | history and holdout settings | Evaluation job |
| /simulations | Opening, daily demand and selected supply inputs | Simulation job |
| /simulations/compare | baseline_run_id and candidate_run_id in settings | Settings differences and KPI deltas |

For simulation use roles `fact_stock_snapshot`, `daily_demand`, `cfg_inventory_policy`, `cfg_shipping`, `map_supply_route` and optional tables by model name. Daily demand fields are date, facility_id, product_id, unit and quantity. The allocation operation maps forecast_quantity to quantity after allocation. Use `fact_distributor_balance` for distributor history and `cfg_distributor_stock_target` for targets.

## Asynchronous example

Submit `POST /forecasts` with an `Idempotency-Key` header. The history version here includes brand and a single unit.

```json
{
  "inputs":{"history":"00000000-0000-4000-8000-000000000001"},
  "settings":{"group_by":["brand"],"frequency":"month","horizon":3,
              "method":"auto_arima","season_length":12}
}
```

Return 202 with a `Location` header pointing to the job.

```json
{
  "job_id":"00000000-0000-4000-8000-000000000002",
  "status":"queued",
  "results_url":"/v1/jobs/00000000-0000-4000-8000-000000000002/results"
}
```

Use `GET /jobs/{id}` for state, timing, warnings and failure details. Use `GET /jobs/{id}/results` for the completed manifest with named table version IDs and diagnostics. Return 409 until successful. Use the same contract for forecast evaluation and simulation. The [runtime](runtime.md) defines retries and idempotency.
