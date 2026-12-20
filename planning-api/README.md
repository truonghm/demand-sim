# Supply chain planning backend

The API stores original uploads and immutable Parquet versions in Garage. PostgreSQL stores metadata, profiles, approvals and durable run state. An RQ worker reads pinned inputs and publishes results through the same storage service.

## Local run

You need Docker Compose and uv. Run these commands from the workspace root.

```sh
docker compose -f planning-api/compose.yaml up -d --build --wait
```

The default Compose project is `demand-sim`. The `planning-api` service handles HTTP requests, and `planning-worker` runs planning jobs.

Open [API documentation](http://127.0.0.1:8000/docs) for the `/v1` routes and request schemas. Local requests use `X-Client-Id: demo`. Approval routes use `X-Reviewer-Id: technical` for technical approval and `X-Reviewer-Id: planner` for changes in meaning. The Compose credentials and identities are for local synthetic data.

The fixture suite uses `fixtures/seed-42/clean`, `fixtures/seed-42/E10` and `fixtures/seed-42/E11`. The prepared fixture inputs are read-only. Verify them with `(cd fixtures && sha256sum -c --quiet SHA256SUMS)`. For a new synthetic fixture directory, the generator and its preparation commands are in the [generator README](../packages/demand-data-synth/README.md).

Load the clean baseline and print a manifest of its accepted versions.

```sh
uv run --package planning-api planning-demo seed fixtures/seed-42/clean/baseline_history > /tmp/planning-baseline.json
```

Run the integration sequence, which prepares its own fresh dataset versions.

```sh
uv run pytest -m integration
```

Compare the two sample replenishment policies against the clean baseline.

```sh
uv run --package planning-api planning-demo compare /tmp/planning-baseline.json
```

Use `docker compose -f planning-api/compose.yaml stop` to stop services. PostgreSQL and Garage data remain in named volumes. A separate Compose project name and `PLANNING_PORT` provide a fresh stack without changing the previous project's state. Use `PLANNING_API_URL` when the API uses a different port.

## Forecast request

The history ID must identify a mapped version. The HTTP response includes a job ID, and the Location header points to the status route. After the worker publishes the result, its manifest gives the version of each result table.

```json
{
  "inputs": {"history": "00000000-0000-4000-8000-000000000001"},
  "settings": {
    "group_by": ["product_id"],
    "frequency": "month",
    "horizon": 3,
    "method": "auto_arima",
    "season_length": 12
  }
}
```

The forecast and simulation packages can also run within a Python process. They accept Polars frames and typed settings, and return named tables with diagnostic values. The API and worker use these same interfaces.

## Input derivations

Use a mapping preview with `mapping.derivation` to build a canonical table from selected versions. The OpenAPI schema lists the settings for each derivation. You can merge facility lists with explicit ID resolutions, summarize sales or accept an observed demand summary, combine distributor flows and closing balances, unpivot effective prices, and generate a calendar. The mapping preview records the source versions and approval. For an external forecast, declare the parent keys with date and unit. A direct daily plan uses the `daily_demand` schema.

Forecasts preserve the observed mask. Use the planner reviewer identity to confirm an explicit zero-fill, negative clipping or equal-share policy. The simulation derives upstream requirements from downstream requests and uses their trailing daily mean over the selected lookback to plan future upstream orders.
