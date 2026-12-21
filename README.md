# Run the data onboarding agent

Use Docker Compose v2.20 or later and [uv](https://docs.astral.sh/uv/). Run the commands from the repository root in the same Bash or Zsh terminal. Docker builds the frontend, so you do not need Node.js on the host.

> [!IMPORTANT]
> **An OpenRouter API key is required for live chat and evaluations.** Time constraints limited this demo to OpenRouter. Pydantic AI makes it straightforward to [add another model provider](https://pydantic.dev/docs/ai/models/overview/). Without a key, the worker runs scripted responses.

## Start all services

Paste your key at the prompt and press Enter. The terminal hides the key.

```sh
printf 'OpenRouter API key: '
read -rs OPENROUTER_API_KEY
export OPENROUTER_API_KEY
echo
mkdir -p frontend/.demo
docker compose up -d --build --wait
```

## Load synthetic data once

Generate the clean history and two error cases for the eval harness. Skip generation if these directories already exist.

```sh
data="$PWD/fixtures/seed-42"
mkdir -p "$data"
uv run --directory packages/demand-data-synth --locked --no-dev \
  python -m demand_data_synth --seed 42 --output-dir "$data/clean"
for scenario in E10 E11; do
  uv run --directory packages/demand-data-synth --locked --no-dev \
    python -m demand_data_synth.error_scenarios "$scenario" \
    --clean-dir "$data/clean" --output-dir "$data/$scenario"
done
```

Load the clean history into the planning database. Restart the frontend to load the table IDs for this database.

```sh
uv run --locked --no-dev --package planning-api planning-demo seed \
  fixtures/seed-42/clean/baseline_history > frontend/.demo/baseline.json &&
  docker compose restart frontend
```

Open [the chat](http://127.0.0.1:5173/). Under **Data versions**, select `dim_product` and ask "How many products are in each category?"

For human approvals, see the [reviewer setup](frontend/README.md#use-natural-language-and-review-previews). The default chat can display pending reviews. To enable decisions for one role, run `PLANNING_REVIEWER_ID=technical docker compose up -d --no-deps frontend`. Use `planner` for business decisions.

## Local services

| Service | Access |
| --- | --- |
| Chat | [Frontend](http://127.0.0.1:5173/) |
| Agent API | [Swagger](http://127.0.0.1:8001/docs) · [ReDoc](http://127.0.0.1:8001/redoc) · [OpenAPI](http://127.0.0.1:8001/openapi.json) |
| Planning API | [Swagger](http://127.0.0.1:8000/docs) · [ReDoc](http://127.0.0.1:8000/redoc) · [OpenAPI](http://127.0.0.1:8000/openapi.json) |
| Planning MCP | `http://planning-mcp:8002/mcp` inside Compose only. It uses streamable HTTP and has no Swagger UI. |
| Phoenix | [Agent traces, datasets and experiments](http://localhost:6006/) |
| Jaeger | [Service traces](http://127.0.0.1:16686/) |

Use `X-Client-Id: demo` for direct requests to either API. PostgreSQL and Garage are internal to Compose.

```sh
# Open PostgreSQL. Use \dt to list tables and \q to exit.
docker compose exec postgres psql -U planning -d planning

# Inspect the Garage object store and its planning bucket.
docker compose exec garage /garage status
docker compose exec garage /garage bucket info planning
```

## Run the eval harness

With the services running, create the ten reference cases once per fresh database and Phoenix installation.

```sh
uv run --isolated --locked --all-packages --group eval scripts/golden.py
```

Run all ten cases. The harness prints the Phoenix experiment link. Append `8` for a single case or `--repeat 3` to measure consistency.

```sh
uv run --isolated --locked --all-packages --group eval scripts/eval.py
```

## Inspect or stop the demo

```sh
docker compose ps
docker compose logs --tail 100 agent-worker agent-api frontend
docker compose stop
```

Use `docker compose start` to resume with the same data. After a key change, export the new key and run `docker compose up -d --no-deps --force-recreate agent-worker`.
