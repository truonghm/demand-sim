FROM ghcr.io/astral-sh/uv:0.13.5 AS uv
FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends mdbtools && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
COPY agent-api/pyproject.toml agent-api/
COPY packages/agent-core/pyproject.toml packages/agent-core/
COPY packages/common/pyproject.toml packages/common/
COPY planning-api/pyproject.toml planning-api/README.md planning-api/
COPY planning-mcp/pyproject.toml planning-mcp/
COPY packages/forecasting/pyproject.toml packages/forecasting/README.md packages/forecasting/
COPY packages/simulation/pyproject.toml packages/simulation/README.md packages/simulation/
RUN uv sync --locked --no-dev --package planning-api --no-install-workspace
COPY planning-api/src planning-api/src
COPY packages/forecasting/src packages/forecasting/src
COPY packages/simulation/src packages/simulation/src
RUN uv sync --locked --no-dev --package planning-api
CMD ["uv", "run", "--no-sync", "uvicorn", "planning_api.app:app", "--host", "0.0.0.0", "--port", "8000"]
