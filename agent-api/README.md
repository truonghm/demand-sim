# Local agent services

The agent services share [`planning-api/compose.yaml`](../planning-api/compose.yaml) with the planning backend. The existing `worker` runs planning jobs. `agent-worker` runs agent workflows. PostgreSQL stores durable workflow and conversation data in the `postgres` volume. Phoenix stores traces in the `phoenix` volume.

| Compose service | Host port variable | Default host port |
|---|---|---|
| `api` | `PLANNING_PORT` | 8000 |
| `agent-api` | `AGENT_API_PORT` | 8001 |
| `phoenix` | `PHOENIX_PORT` | 6006 |
| `jaeger` | `JAEGER_PORT` | 16686 |

Published ports bind to `127.0.0.1`. The planning tool server is available only on the Compose network at `http://planning-mcp:8002/mcp`.

Use a unique Compose project name and host ports to isolate a local run. Use synthetic data and scripted models. No model keys are required.

```sh
PLANNING_PORT=28000 AGENT_API_PORT=28001 PHOENIX_PORT=26006 JAEGER_PORT=26686 \
  docker compose -p planning-agent-dev -f planning-api/compose.yaml up -d --build --wait
```

The service code must provide `agent_api.app:app`, `python -m agent_api.worker`, and `python -m planning_mcp`. The MCP module must listen on `0.0.0.0:8002` with the streamable HTTP endpoint at `/mcp`. The workspace skeletons do not implement these entrypoints.

The worker mounts its source and the two shared packages read-only. Once the service code is in place, `docker compose -p planning-agent-dev -f planning-api/compose.yaml watch agent-worker` restarts the worker when that source changes. Use the same port variables as at startup. During recovery tests, keep the source unchanged.
