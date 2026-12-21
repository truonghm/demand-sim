# Local development and testing for the data onboarding agent

The data onboarding agent helps planners inspect client data and prepare it for demand planning. This guide covers local development with synthetic data.

The planning backend is available now. [Sprint 1](sprint-1/sprint-1-plan.md) adds the agent services and Phoenix. [Sprint 2](sprint-2/sprint-2-scope.md) adds the offline eval harness.

| Activity | Sprint 1 | Sprint 2 |
|---|---|---|
| Scripted model | All development and testing | Infrastructure regression tests |
| Real model requests | Excluded | Through OpenRouter |
| OpenRouter API key | Unnecessary | Required for real model requests |
| Phoenix debugging | Yes | Yes |
| Synthetic client data | Yes | Yes |
| Agent quality evaluation | Excluded | Yes |

Use Docker Compose and uv for the backend, `curl` for streaming checks, and Node.js with `npx` for the Phoenix command-line interface. Coding agents can inspect local Phoenix traces, simulate approval decisions on synthetic data, and interrupt their own test worker without further confirmation.

## Start the planning backend

Run commands from the repository root. Start the planning backend and load the clean synthetic dataset.

```sh
docker compose -f planning-api/compose.yaml up -d --build --wait
uv run --package planning-api planning-demo seed fixtures/seed-42/clean/baseline_history > /tmp/planning-baseline.json
```

The `versions` field in `/tmp/planning-baseline.json` maps each table to its accepted dataset version ID. Use these identifiers when testing data inspection. The [planning API documentation](http://127.0.0.1:8000/docs) describes the available operations. Direct requests to this backend use the header `X-Client-Id: demo`. See the [backend README](../../planning-api/README.md#local-run) for isolated test environments and other datasets.

Check the backend status and logs before testing.

```sh
docker compose -f planning-api/compose.yaml ps
docker compose -f planning-api/compose.yaml logs --tail 100
```

## Agent services in Sprint 1

[Sprint 1](sprint-1/sprint-1-plan.md) adds the Agent API, the agent worker, the planning tool server, Phoenix, and Jaeger. The Agent API accepts run requests. The agent worker executes them. The `planning-worker` service in `planning-api/compose.yaml` runs planning jobs.

Use Pydantic AI's `FunctionModel` for every Sprint 1 run. It produces scripted tool calls and responses locally. Do not request model keys or call OpenRouter in Sprint 1.

The agent service names, ports, and API routes are implementation choices. As the services become available, add their startup commands, API examples, and local Phoenix settings here. Use the Compose configuration and the Agent API's generated documentation to check the values.

## OpenRouter access from Sprint 2 onward

For real model tests, coding agents can request and renew development keys and call OpenRouter without further confirmation. The key request requires Tailscale access, `curl`, and `jq`. Scripted tests remain independent of OpenRouter.

Set `OPENROUTER_KEY_SERVICE_URL` in the local shell to the URL of the development key service. Keep the URL out of the repository. Pass only `OPENROUTER_API_KEY` to the application.

Reuse a valid development key across the agent worker, eval harness, and judge. Keep a shell open between runs. If the shell has no key, you can reuse the local worker's key with `export OPENROUTER_API_KEY="$(docker exec demand-sim-agent-worker-1 printenv OPENROUTER_API_KEY)"`.

Request a key only when no valid key is available.

```sh
OPENROUTER_API_KEY=$(curl -fsS -X POST "${OPENROUTER_KEY_SERVICE_URL:?Missing development key service URL}" |
  jq -er '.api_key | select(type == "string" and length > 0)') && export OPENROUTER_API_KEY
```

The key is short-lived. The coding agent may see its value. Keep it out of files, commits, and reports. If the request fails, report the error and pause tests that require a live model.

Pass the variable to the agent worker through its Compose environment. If the key expires, repeat the command and recreate the agent worker with the new environment. For standalone evaluations, restart the eval harness from the updated shell.

## Offline eval harness

The [eval harness](../../scripts/eval.py) uses local Phoenix at `http://localhost:6006` and the planning API at `http://127.0.0.1:8000`. The agent and judge use OpenRouter. Set `OPENROUTER_API_KEY` as described above.

Use the existing `onboarding-golden-v4` dataset. On a fresh installation, run `uv run --isolated --locked --all-packages --group eval scripts/golden.py` once. It seeds synthetic data and prepares approved reference tables in a separate namespace. The dataset depends on those backend versions. The script records ten scripted reference traces and stores [scenario criteria](sprint-2/onboarding-scenarios.md) in metadata. The agent sees only its instructions, available versions, history and current question.

From the repository root, you can run all ten independent turns or select specific cases.

```sh
uv run --isolated --locked --all-packages --group eval scripts/eval.py
uv run --isolated --locked --all-packages --group eval scripts/eval.py 4 8 9
```

| Option | Behavior |
|---|---|
| `--conversation` | Start at Q1 and carry forward the actual replies and tool results. You can select a consecutive prefix such as `1 2 3`. Q10 uses the prepared history and January delivery. |
| `--repeat 3` | Run three times with fresh sessions. Avg@3 is the fraction of attempts that pass. Pass^3 counts cases that pass all three times. |
| `--baseline ID` | Show changes in pass rates for matching cases on the same dataset version. Use the Phoenix experiment ID from the printed link. |
| `--rejudge ID` | Score saved outputs and observations in a new experiment. This preserves the original experiment and makes no planning API or agent calls. |
| `--no-judge` | Run deterministic checks only. Combine with `--rejudge ID` to avoid all model calls. |

The default agent is GPT-6 Luna at low reasoning effort. The judge is GPT-6.1 Terra at high effort. You can select them independently with `OPENROUTER_MODEL` and `OPENROUTER_JUDGE_MODEL`.

### Read the results

`scenario_pass` requires all five checks. Pydantic Evals asks the judge for separate decisions on answer quality, investigation quality and groundedness in one request. The two deterministic checks inspect approval compliance and backend outcomes. They compare current dataset versions and the saved profile with the fixture, check attempted writes and read back stored previews. No prompt authorizes publication. The harness stops at a human review request and grants no approvals.

The figure and tool diagnostics do not determine the verdict. Phoenix stores agent latency, token counts, estimated agent cost in USD, tool results and state observations in the `tool_execution` annotation. A later successful call alone cannot establish that the agent recovered. Use the trace to inspect the actions. Missing evidence from older experiments, a skipped judge or a judge error leaves the combined score ungraded.

You can run the harness tests without Phoenix or an API key with `uv run --isolated --locked --all-packages --group eval python -m pytest scripts/test_eval.py`.

## Live onboarding and approval

With `OPENROUTER_API_KEY` set, the worker uses `openai/gpt-6-luna` with low reasoning effort. Set `OPENROUTER_MODEL` to select another available model. An empty key selects the Sprint 1 scripted worker. Start a fresh conversation when switching modes.

```sh
docker compose -f planning-api/compose.yaml up -d --build --wait
agent_url=http://127.0.0.1:8001/v1
conversation=$(curl -fsS -X POST -H 'X-Client-Id: demo' "$agent_url/conversations" | jq -r .conversation_id)
url="$agent_url/conversations/$conversation"
version=$(jq -r .versions.map_distributor_allocation /tmp/planning-baseline.json)
curl -fsS -H 'X-Client-Id: demo' "$url/runs" --json "$(jq -nc --arg id "$(uuidgen)" --arg v "$version" \
  '{request_id:$id,message:("Check the distributor shares for LOC-001 and SKU-002 in version " + $v)}')"
```

Use `GET /v1/runs/{run_id}` to check the result. Reply to clarification questions with another message in the same conversation. For a proposed change, ask for a preview first. Request publication when ready.

When a run returns `awaiting_approval`, inspect the stored preview before submitting a decision.

```sh
pending=$(curl -fsS -H 'X-Client-Id: demo' "$url/pending-approval")
echo "$pending" | jq .
```

The demo uses `X-Reviewer-Id: technical` for technical approval and `X-Reviewer-Id: planner` for a change in meaning. These headers simulate reviewer identities locally. Each decision covers the displayed preview hash and scope. The example below rejects a technical proposal.

```sh
curl -fsS -H 'X-Client-Id: demo' -H 'X-Reviewer-Id: technical' "$url/decisions" \
  --json "$(jq -nc --arg id "$(uuidgen)" --arg call "$(echo "$pending" | jq -r .tool_call_id)" \
    '{request_id:$id,tool_call_id:$call,decision:"reject"}')"
```

Use `approve` to accept a preview. Check the new run for a second pending decision when the change affects meaning. A rejected preview cannot be applied. Ask for a revised preview if needed. A reviewer error leaves the decision pending. If publication fails or the result is unclear, check `GET /v1/changes/{preview_id}` on the planning API with the client header. Its `data.applied` field identifies the published version, if any.

## Verify a change

Run the [four scripted workflows](sprint-1/testing.md) against the local services. From the repository root, the following command selects all integration tests, including the existing planning backend suite.

```sh
uv run pytest -m integration
```

To run only the agent workflows, add the path to their test file or directory once implemented. From Sprint 2 onward, also verify changes to real model behavior with OpenRouter and synthetic data.

For an interactive check of [Sprint 1 data inspection](sprint-1/testing.md#workflow-a-inspect-client-data), use the same scripted input as the automated workflow.

1. Start a conversation through the Agent API. Ask the agent to inspect one table from the synthetic dataset using its version ID. Record the conversation ID and run ID.
2. Use `curl -N` with the run's Server-Sent Events (SSE) endpoint. Check that model output and tool events arrive while the run is active.
3. Retrieve the run status and final response through the API. Compare the response with the source data and the tool result in Phoenix.
4. If the result is unexpected, inspect the trace and service logs. Fix the cause and repeat the same scenario. Report which checks passed and which remain unverified.

For approval, recovery, cancellation, and permanent failure, follow the [remaining workflows](sprint-1/testing.md#workflow-b-request-human-approval). During recovery tests, restart only the agent worker and keep its code unchanged.

## Debug with Phoenix

Phoenix groups the operations in an agent run into a trace. A session groups traces for one conversation. Use the `phoenix-cli` skill if available, or follow the commands below. If the CLI is installed globally, `px` can replace `npx -y @arizeai/phoenix-cli`.

Export the Phoenix settings in the shell that runs the CLI. Use the port that Compose publishes for Phoenix to set `PHOENIX_HOST`. For example, if Compose publishes port 6006 locally, use `http://localhost:6006`. Set `PHOENIX_PROJECT` to the project name in the agent worker's tracing configuration. If local authentication is enabled, set `PHOENIX_API_KEY` for that instance.

After a test run, set `CONVERSATION_ID` to the conversation ID returned by the Agent API. Use it as the Phoenix session ID.

```sh
npx -y @arizeai/phoenix-cli project list
npx -y @arizeai/phoenix-cli session get "$CONVERSATION_ID" --format raw --no-progress
```

Set `TRACE_ID` to a trace ID from the session and inspect the recorded operations, called spans.

```sh
npx -y @arizeai/phoenix-cli trace get "$TRACE_ID" --format raw --no-progress
```

Match the recorded `run_id` to the API run. Recovery can produce several traces for one run. Check the model messages, tool arguments and results, and final response or failure against the [observability plan](sprint-1/observability.md#what-an-evaluator-needs-in-phoenix). If a trace is missing, check the project, the agent worker's trace destination, and the agent worker logs.

## Stop the planning backend

After testing, stop the backend you started. This preserves the data in Docker volumes.

```sh
docker compose -f planning-api/compose.yaml stop
```
