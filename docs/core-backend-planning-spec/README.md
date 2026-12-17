# Supply chain planning backend

Build a Python backend that turns client files into validated planning data, forecasts demand, and projects stock and orders. A planner should be able to trace a change from a source row to its effect on totals and compare two planning scenarios using the same inputs.

Start the backend as a new project. Use synthetic data throughout. Implement real file readers, calculations, storage and jobs.

## Reading and build order

| Milestone | Specification | Exit condition |
|---|---|---|
| Test design | [End-to-end testing](testing.md) | The workflow sequence is written and fails on missing behavior. |
| Foundation | [Runtime and jobs](runtime.md), [data model](model.md), [HTTP contracts](api.md) | A worker can read a versioned table by ID. |
| Input | [File intake and mapping](intake.md) | CSV, Excel and Access readers produce typed rows. |
| Quality | [Validation and reconciliation](quality.md) | A user can inspect a change, approve it, apply it and explain the difference in totals. |
| Demand | [Forecasting](forecasting.md) | Run a holdout and produce a daily forecast at product and location level. |
| Supply | [Simulation](simulation.md) | A daily stock ledger explains orders, receipts, shortages and costs. |
| Integration | [Business acceptance criteria](acceptance.md) | Prepare the baseline, compare policies and append the corrected delivery through HTTP. |

## Backend testing

The [testing plan](testing.md) defines the input files, workflow order and expected outputs. Prepare the [seed 42 CSV fixtures](../../packages/demand-data-synth/README.md) before starting the tests. Each run uses the same read-only files and starts with fresh test state.

- Set up the [Python workspace](runtime.md#python-workspace) and write the end-to-end HTTP sequence before implementing backend business logic. Confirm it fails on missing behavior.
- Exercise the real API, worker, storage, forecasting and replenishment calculations. Mark the sequence as `integration` and run it with `uv run pytest -m integration`.
- Derive expected results independently of the backend. Never regenerate expectations from backend output.
- Exclude unit tests, separate endpoint tests, coverage thresholds and performance targets.

## Scope and priorities

- Implement every main path. Where a feature is marked optional, the caller can omit it. Support these paths independently so that a run only needs data relevant to its calculations.
- Keep cost detail, promotions, allocation estimates, shelf life, constrained supply and historical stock reconstruction independent. A quantity-only forecast needs none of them.
- Model the flow from supplier to stocking location to customer. A route specifies the source. No route optimization, manufacturing schedules or vehicle scheduling are required.
- Deliver installable packages, FastAPI OpenAPI documentation with examples, migrations, a Compose configuration including Garage, tests and a short local run guide. Document the fixture directory and how to prepare it. Include one command each to start the stack, seed a clean demo, run tests and reproduce the sample comparison.
- Keep the package interfaces callable from a Python process with data frames alone. The same calculations must serve HTTP requests and offline experiments.

## Decisions shared by all components

Use the [model](model.md) for field names, keys and units. The [API](api.md) defines transport and version references. Component documents own the calculation rules. Treat all example IDs as aliases for generated IDs. Dates use ISO 8601. Quantities in examples are individual units unless specified otherwise. Report missing inputs and the affected operation. Never invent a conversion, zero sale, route, price or stock balance.
