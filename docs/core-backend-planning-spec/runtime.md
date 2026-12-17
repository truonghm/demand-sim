# Runtime and jobs

## Python workspace

- Use uv for project setup and dependency management. Initialize the workspace and each member with uv. For example, run `uv init forecasting --lib` from the intended parent directory. Check the workspace syntax and target member for each operation.
- Use `uv add` for every dependency. Never edit dependency lists in `pyproject.toml` by hand. Add package dependencies to the member that uses them.
- Add `prek`, `pyrefly`, `pytest`, `pytest-cov`, `ruff` and `python-dotenv` as development dependencies at the workspace root.
- Merge the [workspace template](templates/pyproject.workspace.toml) into the root `pyproject.toml` and the [package template](templates/pyproject.package.toml) into each member's `pyproject.toml`. Adapt the sample import names and interpreter path to the member and shared environment. Make member Ruff settings extend the root configuration.
- Use Ruff for formatting and linting and Pyrefly for type checking. Reserve these tools for one final pass by the primary implementer. Delegated contributors must never run either tool. Run the [HTTP workflow sequence](testing.md) throughout backend development.

## Project layout

Use a uv workspace with Python 3.12, a committed lockfile and three installable distributions.

- `packages/forecasting` exports `forecasting`. It owns demand preparation, forecasting, evaluation and allocation.
- `packages/simulation` exports `simulation`. It owns inventory, distributor projections, orders and performance measures.
- `api` exports `planning_api`. It owns the FastAPI application, Pydantic request and response models, data operations, persistence and worker entry points under `planning_api.workers`.

Neither calculation package imports the application or the other package. Accept Polars frames and typed settings. Return named result objects with frames and diagnostics. Use pandas at the StatsForecast boundary as needed. Use type annotations and document public functions, units and error conditions.

## Processes and storage

Run FastAPI, an RQ worker listening on `forecast` and `simulation`, Redis, PostgreSQL and a single Garage node in Compose. Persist PostgreSQL and Garage data across restarts. Include MDB Tools in the API image. At startup, run migrations, initialize the Garage bucket and access key if absent, and seed one demo client. Scope every resource to the selected client.

The API and worker access the same objects through the S3 API. Configure service URLs, the S3 endpoint, region, bucket and credentials through environment variables. Only Garage needs access to its storage volume.

- PostgreSQL holds metadata and job state. Use UUID primary keys, UTC timestamps and migrations. Add `client_id` and `created_at` to each top-level record.
- Garage holds the original uploads and all table data. Store the original bytes once per client and SHA-256 digest. Keep the filename and source coordinates for each import. Write raw, mapped and computed tables as immutable Parquet objects under generated, client-specific keys.
- The latest version of Polars has strong SQL support. Use Polars by default for SQL queries, scans, joins, totals and data frame operations. DuckDB is optional. Use it only for specific operations where the implementer verifies that Polars falls short. Bind values and resolve identifiers against the stored schema.
- Redis carries job IDs. Workers load the exact inputs recorded at submission. Keep results in persistent storage after Redis restarts.

## Publishing data

The application manages versions. Give each new table version a unique object key. Upload the object and verify its schema and checksum before committing its reference in PostgreSQL. For an approved change, recheck the parent version and update the current version in the same transaction. Calculations publish separate results and leave the input versions unchanged.

Readers resolve version IDs through committed metadata. If publication fails, keep the previous version available and remove only unreferenced objects from the failed attempt. Never overwrite a published object or depend on bucket versioning.

## Metadata records

Use foreign keys for references. Use versioned JSON objects for operation settings and manifests. Validate each with Pydantic before saving.

| Record | Minimum fields beyond ID and timestamps |
|---|---|
| dataset | name, table_name, current_version_id |
| dataset_version | dataset_id, parent_id, source_version_ids, schema_version, object_key, sha256, row_count, column_types, operation, settings, profile_revision |
| import | original_name, sha256, object_key, format, available_parts, read_settings |
| schema_definition | table_name, revision, fields, keys, relationships |
| client_profile | name, revision, source_signatures, mappings, transformations, rule_set, grain, units, notes, example_row_refs, approvals |
| data_profile | version_id, grain, statistics, examples |
| validation_rule | code, revision, scope, parameters, severity, category |
| validation_result | input_versions, rule_revisions, counts, issues_object_key |
| change_preview | input_versions, operation, settings_hash, output_hash, impact, approvals, applied_version_id |
| control_total | table_name, measure, filters, period, unit, currency, expected, tolerance |
| reconciliation_result | version_id, control_id, actual, delta, passed |
| job | kind, status, request_hash, idempotency_key, inputs, settings, attempt, heartbeat_at, started_at, finished_at, error |
| job_result | job_id, table_name, version_id, diagnostics |

Store column mappings and transformations as ordered, typed entries in immutable profile revisions. Save an explicit revision when editing. Keep reusable decisions separate from approval of a specific preview. Derive open items from unresolved issues with scope, effect and required input.

## Job lifecycle

1. Validate the request and pin input versions, profile revision, settings, package versions and any random seed. Insert a `queued` job and an outbox event in one transaction. Dispatch committed events to RQ and retry undispatched events on restart.
2. Use the job ID as `run_id`. An atomic claim changes `queued` to `running`. Ignore duplicate deliveries. Record a heartbeat and enforce a configurable timeout.
3. Upload each attempt's outputs to unique Garage keys. Verify all tables before publishing. Confirm the attempt is still current and commit all result references and `succeeded` in one PostgreSQL transaction.
4. On failure record a code, message, affected series or table and retryability. Requeue transient failures once. Detect abandoned attempts using the heartbeat and reject late writes by attempt number.
5. For repeated submissions with the same client, operation and idempotency key, return the original job for an identical request. Return 409 for different content. A deliberate rerun uses a new key.

A completed run may include warnings. A missing required series blocks simulation unless the caller explicitly selects a complete subset. Record the selection in the run manifest.
