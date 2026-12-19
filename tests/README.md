# Integration tests

## Agent workflows

Run Sprint 1 workflows A through D with Docker Compose, uv and Python 3.12:

```sh
uv run --locked pytest -m integration tests/test_agent_workflows.py
```

Pytest stops at the first failure. The suite starts a uniquely named Compose project using `planning-api/compose.yaml` and `tests/agent-compose.yaml`. Docker assigns loopback ports. The suite seeds fresh data from `fixtures/seed-42/clean/baseline_history`, creates a new conversation per workflow, and removes its containers, volumes, and project-built images on exit. It does not use a running development stack. Each worker restart leaves the API, PostgreSQL, and the worker's test control directory in place. Workflow C uses `SIGKILL` to interrupt a model request and starts the same container.

The suite uses a 60-second timeout for SSE, run outcomes, and trace export. You can set `AGENT_TEST_TIMEOUT_SECONDS` to increase it. The suite queries the `demand-planning` Phoenix project, which is the project configured in Compose. The tests need no model credentials.

### Agent API contract for Sprint 1

The tests use `X-Client-Id: demo` and flat JSON responses. `request_id` is a new unique string for each submission. Run identifiers are stable across workflow recovery.

| Method and path | Request | Response |
|---|---|---|
| `POST /v1/conversations` | `{}` | `201`, `conversation_id` |
| `POST /v1/conversations/{id}/runs` | `request_id`, `message` (a string) | `202`, `conversation_id`, `run_id` |
| `GET /v1/runs/{id}` | | `200`, `conversation_id`, `run_id`, `status`, `output` |
| `GET /v1/runs/{id}/events?after_offset=N` | `N=-1` starts at offset 0 | `200`, `text/event-stream` |
| `GET /v1/conversations/{id}/pending-approval` | | `200`, `run_id`, `tool_call_id`, `arguments` |
| `POST /v1/conversations/{id}/decisions` | `request_id`, `tool_call_id`, `decision` (`approve` or `reject`) | `202`, `conversation_id`, `run_id` of the continuation |
| `POST /v1/runs/{id}/cancel` | `{}` | `202`, JSON acknowledgment |

Run status is `queued`, `running`, `succeeded`, `awaiting_approval`, `cancelled`, or `failed`. `output` is the committed text on success and `null` for the other terminal statuses.

For each persistent SSE frame, `id` is the decimal offset and `event` is the event kind. `data` is a JSON object. `text_delta` carries `text`. `tool_call` carries `tool_call_id` and `arguments`. `tool_result` carries `tool_call_id` and `result`. For inspection, `arguments` contains `version_id` and `product_id`; `result.rows` contains the matching record. Terminal streams close, including those for approval requests, cancellations, and failures. A reconnect starts at offset `N + 1`. Retried steps can write repeated content at new offsets.

### Scripted model and tool controls for S1-03

The Agent API treats `message` as text. The Sprint 1 `FunctionModel` interprets the text as JSON with `scenario` and `token` fields. The token is a unique lowercase hexadecimal string. Among the Compose services, only the agent worker can access the test control directory. The tests-only `AGENT_TEST_CONTROL_DIR` environment variable sets its path in the worker. Without that setting, the test gate and execution-record features are disabled.

| Scenario | Additional input | Model behavior |
|---|---|---|
| `inspect` | `version_id`, `product_id` | Request the MCP inspection tool using those identifiers. Read the product name from the returned row, stream that name, wait for `finish`, then stream ` (inspected)`. |
| `recall_inspection` | | Return the earlier product name from the saved messages. |
| `remember` | `value` | Return and save the supplied value in a successful turn. |
| `approval` | | Request the deferred dummy action with `{"token": "<token>"}`. On continuation, read the original saved value and the actual deferred tool result or denial. Return `approved:<value>` or `rejected:<value>` accordingly. |
| `recover` | | Call the recovery tool with the token. The tool returns `recover:<token>`. Stream that returned value, wait for `next`, stream `missed:<token>`, then wait for `finish` before ending. |
| `recall_recovery` | | Return `<remembered value>\|<count>`. Count occurrences of the completed recovery response in the model history. The test expects one complete response. |
| `cancel` | | Stream `active:<token>` and wait for `finish`. The test sends the cancellation before it releases the gate. |
| `fail` | | Stream `active:<token>`, wait for `finish`, then raise a permanent `RuntimeError` with the message `scripted failure:<token>`. |
| `recall_after_interruption` | | Read and return the remembered value. Signal failure instead if a `cancel` or `fail` turn appears in saved history. |

A gate is a file named `<token>.<gate>`. The model waits asynchronously for the file, with a bounded timeout that exceeds the suite's SSE timeout. The model does not delete or consume the file. A restarted worker can wait on the same gate or continue through an already released gate. A missing gate must hold the model after the preceding chunk reaches the event stream.

The recovery tool and approved dummy action each append and flush one JSON line containing the `token` field to `<token>.recover.jsonl` and `<token>.approval.jsonl`, respectively. The worker must record each actual invocation, including a repeat. Keep this record inside the tool body and outside the scripted model. Do not deduplicate the record by token. In workflow C the test closes its first SSE connection before releasing `next`. A second connection confirms that the missed chunk has a durable offset before the test kills the worker.

### Trace contract

The suite queries Phoenix through `/v1/projects/{project}/spans`. The root span has OpenInference kind `AGENT` and `session.id` equal to the conversation ID. The worker exports `run_id` in a JSON `metadata` attribute. Phoenix REST returns the flattened `metadata.run_id` attribute. The `LLM` and `TOOL` spans belong to that root.

The tests inspect OpenInference input, output, and tool attributes for the user message, tool arguments and result, model exchange, and final response. For cancellation and failure, the model span must show the text emitted before the run stopped. The failed run must also record the scripted exception on its agent or model span.

The recovery check compares the run IDs on exported root spans. `SIGKILL` can prevent the interrupted attempt from exporting its root, so the check cannot associate its orphaned spans with a run. After recovery, the follow-up trace acts as an export checkpoint for checking that an SSE replay does not create a new agent trace. The suite queries Jaeger for operational spans from the `agent-api` service.

## Planning demo integration test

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

### Fixture files

The seed 42 fixture tree must already exist at the workspace root under `fixtures/`. Tests read the existing files.

| Use | Path under `fixtures/seed-42/` |
|---|---|
| Historical inputs and sell-out controls | `E10/baseline_history/` |
| Backdated incoming sale | `E11/incoming_delivery/fact_sales_out.csv` |
| Corrected incoming sales and controls | `clean/incoming_delivery/` |

To verify the supplied files, run `(cd fixtures && sha256sum -c --quiet SHA256SUMS)`. The expected SHA-256 of `fixtures/SHA256SUMS` is `95f27a6c5bceaaa09c081417790c8ad1dc16490530480762fbde902df8d030f2`.

### Monthly sell-out controls

The test requests controls for distributor, product and month combinations with coverage. It joins the fixture coverage and allocation intervals on customer and product. An overlap on any day in the month qualifies that distributor and product. This selects 4,260 baseline controls and 264 incoming controls.

Covered months with no sell-out lines contribute explicit observed zero rows to the monthly reconciliation. This applies to 11 baseline and two incoming controls. Every requested control must match a row and pass with zero difference. The test excludes the 348 baseline and 24 incoming controls outside coverage because the absence of sales rows outside coverage does not establish an observed zero.

### HTTP contract choices

The tests use the `/v1` routes in the planning specification. For fields left open by that specification, the test phase defines these choices for the backend phase to implement or resolve.

- Synchronous responses expose operation fields in `data`. Creation responses use HTTP 201. A dataset creation or change publication returns `dataset_id` and `version_id`. The dataset version list exposes `current_version_id`. Rows and issues use `data.rows` and `data.next_cursor`.
- A proposed mapping returns `data.mapping`, and its preview carries the dataset name and any ordered transformations. Previews expose `preview_id`, `preview_hash` and `impact`. Validation exposes `blocked_rules` and lists issues with business keys and offending values. Append validation passes the accepted history separately from the staged mapped delivery. The append preview pins the successful validation and accepted parent.
- Calculations and job result manifests expose named tables under `data.tables` with a `version_id` on each entry. Evaluation returns pooled sample count and volume in `diagnostics.overall`, and forecasting explains fallbacks in `diagnostics.series`. Daily allocation returns customer and distributor tables with a location in `facility_id`. It preserves parent quantities to eight decimal places.
- The simulation request selects the preceding close for opening inventory and applies a distributor safety stock override. Each simulation manifest exposes its four network KPIs under `diagnostics.network_totals`. Comparison returns each run's input versions and KPI values, the changed settings, and the candidate-minus-baseline deltas. The movement codes used in the ledger checks are `receipt`, `customer_shipment` and `transfer_dispatch`.
