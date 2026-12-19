# Sprint 1 development summary

Sprint 1 runs the data onboarding agent against synthetic planning data. The Agent API queues runs in DBOS. The `agent-worker` runs Pydantic AI with a local `FunctionModel` and calls the planning API through `planning-mcp`. PostgreSQL stores workflow state, event streams, and conversation history. The separate `worker` service runs planning jobs. Phoenix receives agent traces, and Jaeger receives operational traces.

## Start a fresh stack

From the repository root, use Docker Compose, uv, Python 3.12, `curl`, `jq`, and `uuidgen`. Run the examples in the same shell. If a port is in use, change its value before starting the stack.

```sh
export COMPOSE_PROJECT_NAME="sprint1-dev-$(date +%s)"
export PLANNING_PORT=28000 AGENT_API_PORT=28001 PHOENIX_PORT=26006 JAEGER_PORT=26686
docker compose -f planning-api/compose.yaml up -d --build --wait

export PLANNING_API_URL="http://127.0.0.1:$PLANNING_PORT"
AGENT_URL="http://127.0.0.1:$AGENT_API_PORT"
RUN_DIR=$(mktemp -d)
uv run --locked --package planning-api planning-demo seed \
  fixtures/seed-42/clean/baseline_history > "$RUN_DIR/baseline.json"
VERSION_ID=$(jq -er '.versions.dim_product' "$RUN_DIR/baseline.json")
```

The project name isolates this stack's containers and volumes. The published ports bind to loopback. The planning and agent APIs serve Swagger UI at `$PLANNING_API_URL/docs` and `$AGENT_URL/docs`. The worker reaches MCP at `http://planning-mcp:8002/mcp` on the Compose network.

## Inspect a product and replay its stream

Agent API requests use `X-Client-Id: demo`. The `message` field is a JSON-encoded **string** with a `scenario` and a unique lowercase hexadecimal `token`. Supply a new `request_id` for each new submission. Reuse the same ID when retrying the same submission.

```sh
agent() { curl -fsS -H 'X-Client-Id: demo' "$@"; }
new_token() { uuidgen | tr -d '-' | tr '[:upper:]' '[:lower:]'; }
submit() {
  jq -nc --arg id "$(new_token)" --arg message "$1" \
    '{request_id: $id, message: $message}' |
    agent -H 'Content-Type: application/json' -d @- \
      "$AGENT_URL/v1/conversations/$CONVERSATION_ID/runs" |
    jq -er '.run_id'
}

CONVERSATION_ID=$(agent -H 'Content-Type: application/json' -d '{}' \
  "$AGENT_URL/v1/conversations" | jq -er '.conversation_id')
MESSAGE=$(jq -nc --arg token "$(new_token)" --arg version "$VERSION_ID" \
  '{scenario: "inspect", token: $token, version_id: $version, product_id: "SKU-001"}')
RUN_ID=$(submit "$MESSAGE")
agent -N "$AGENT_URL/v1/runs/$RUN_ID/events?after_offset=-1" | tee "$RUN_DIR/inspect.sse"
agent "$AGENT_URL/v1/runs/$RUN_ID" | jq .
```

The stream starts at offset `0`. Each persistent SSE frame contains an `id` (its offset), an `event` kind, and JSON `data`. Look for `tool_call`, `tool_result`, and `text_delta`. The script reads the product name from the returned row. The status response exposes `status` and the committed `output` independently of SSE. Compare the result with the `SKU-001` row in the synthetic `dim_product.csv` and expect the final text to end in ` (inspected)`.

If you disconnect during a run, it continues. Reconnect with the same run ID and the last fully received `id`. Delivery resumes at the next offset. This example uses the first offset from the saved stream to replay its later events:

```sh
LAST_OFFSET=$(awk '/^id: / {sub(/\r$/, "", $2); print $2; exit}' "$RUN_DIR/inspect.sse")
agent -N "$AGENT_URL/v1/runs/$RUN_ID/events?after_offset=$LAST_OFFSET"
```

If you send the `Last-Event-ID` header, it takes precedence over `after_offset`. A retried step can repeat event content at a new offset. Reconnecting does not start a run or a trace.

## Request and approve a dummy action

Continue in the same conversation. Only the `remember` message supplies the saved value.

```sh
REMEMBER_RUN=$(submit "$(jq -nc --arg token "$(new_token)" \
  '{scenario: "remember", token: $token, value: "synthetic-review-value"}')")
agent -N "$AGENT_URL/v1/runs/$REMEMBER_RUN/events"

APPROVAL_RUN=$(submit "$(jq -nc --arg token "$(new_token)" \
  '{scenario: "approval", token: $token}')")
agent -N "$AGENT_URL/v1/runs/$APPROVAL_RUN/events"
agent "$AGENT_URL/v1/runs/$APPROVAL_RUN" | jq .
PENDING=$(agent "$AGENT_URL/v1/conversations/$CONVERSATION_ID/pending-approval")
printf '%s\n' "$PENDING" | jq .
TOOL_CALL_ID=$(printf '%s\n' "$PENDING" | jq -er '.tool_call_id')

DECISION_RUN=$(jq -nc --arg id "$(new_token)" --arg call "$TOOL_CALL_ID" \
  '{request_id: $id, tool_call_id: $call, decision: "approve"}' |
  agent -H 'Content-Type: application/json' -d @- \
    "$AGENT_URL/v1/conversations/$CONVERSATION_ID/decisions" | jq -er '.run_id')
agent -N "$AGENT_URL/v1/runs/$DECISION_RUN/events"
agent "$AGENT_URL/v1/runs/$DECISION_RUN" | jq .
```

The approval request ends its stream with status `awaiting_approval`. The decision starts a new run in the same conversation. Expect `approved:synthetic-review-value` on success. To exercise rejection, start a new approval request and send `reject` for its tool call. The rejected action does not execute.

## Scripted inputs and interruption checks

| Scenario | Fields beyond `scenario` and `token` | Purpose |
|---|---|---|
| `inspect` | `version_id`, `product_id` | Inspect the seeded row through MCP. |
| `recall_inspection` | | Read the previous inspection result in the same conversation. |
| `remember` | `value` | Save a value in a successful turn. |
| `approval` | | Request a decision for a dummy action. |
| `recover` | | Call a tool and stream its result across a worker interruption. |
| `recall_recovery` | | Return the saved value and count completed recovery responses. |
| `cancel` | | Stream text before cancellation. |
| `fail` | | Stream text before raising a scripted failure. |
| `recall_after_interruption` | | Verify the last successful value remains available after cancellation or failure. |

Use the integration suite to hold a run at a known point for cancellation (`POST /v1/runs/{id}/cancel`) or recovery. The suite uses the test-only Compose overlay to mount a control directory for model gates and tool execution records. The normal stack omits these controls, so its scripts do not wait at the gates. If a `cancel` scenario succeeds before the cancel request arrives, it enters saved history and a later `recall_after_interruption` in that conversation fails. In recovery, DBOS resumes the interrupted run with the same run ID. After `cancelled` or `failed`, the stream closes and the conversation can continue from its last saved state.

## Run the integration tests

Run the four scripted agent workflows from the repository root:

```sh
uv run --locked pytest -m integration tests/test_agent_workflows.py
```

The suite manages its own disposable stack, publishes ports dynamically, and seeds fresh data. It checks live streaming, approval and rejection, worker recovery, cancellation and failure, and trace export. It stops at the first failure.

To include the planning demo integration test, run the full selection with the development stack running and `PLANNING_API_URL` set as above. The agent suite still starts its own stack.

```sh
uv run --locked pytest -m integration
```

See the [integration test README](../../../tests/README.md) for the route contract, test controls, and trace assertions.

## Inspect local traces

The worker sends agent spans to `PHOENIX_OTLP_TRACES_ENDPOINT=http://phoenix:6006/v1/traces` with `PHOENIX_PROJECT=demand-planning`. From the host, open Phoenix at `http://127.0.0.1:$PHOENIX_PORT` (default port `6006` without the example override). Local Phoenix authentication is disabled. Jaeger is at `http://127.0.0.1:$JAEGER_PORT` (default `16686`); look for the `agent-api` service.

In Phoenix, use the conversation ID as the session ID. The root span's `metadata.run_id` identifies the API run. Recovery can produce multiple traces with the same run ID. To find the inspection trace through the local REST API:

```sh
export PHOENIX_HOST="http://127.0.0.1:$PHOENIX_PORT"
export PHOENIX_PROJECT=demand-planning
SPANS_URL="$PHOENIX_HOST/v1/projects/$PHOENIX_PROJECT/spans"
curl -fsS "$SPANS_URL?span_kind=AGENT" |
  jq --arg session "$CONVERSATION_ID" --arg run "$RUN_ID" \
    '.data[] | select(.attributes["session.id"] == $session and
      .attributes["metadata.run_id"] == $run) | .context.trace_id'
```

In that trace, compare the input, model messages, tool arguments and result, and final response. If the trace has not arrived, allow time for export and check `docker compose -f planning-api/compose.yaml logs --tail 100 agent-worker phoenix`. Jaeger can have gaps between services.

## Stop the stack

Stop only the project you started. This preserves the data and Phoenix traces in Docker volumes. Jaeger loses its traces when it stops.

```sh
docker compose -f planning-api/compose.yaml stop
```
