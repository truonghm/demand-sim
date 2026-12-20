FROM ghcr.io/astral-sh/uv:0.13.5 AS uv
FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ARG UV_PACKAGE
COPY pyproject.toml uv.lock .python-version ./
COPY agent-api/pyproject.toml agent-api/
COPY packages/agent-core/pyproject.toml packages/agent-core/
COPY packages/common/pyproject.toml packages/common/
COPY packages/forecasting/pyproject.toml packages/forecasting/
COPY packages/simulation/pyproject.toml packages/simulation/
COPY planning-api/pyproject.toml planning-api/
COPY planning-mcp/pyproject.toml planning-mcp/
RUN uv sync --locked --no-dev --package "$UV_PACKAGE" --no-install-workspace
COPY agent-api/src agent-api/src
COPY packages/agent-core/src packages/agent-core/src
COPY packages/common/src packages/common/src
COPY planning-mcp/src planning-mcp/src
RUN uv sync --locked --no-dev --package "$UV_PACKAGE"
