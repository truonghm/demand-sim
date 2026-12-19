# Sprint 1 plan

## Goal

Build the local runtime for a single-user data onboarding agent. The agent will help a planner inspect client data and prepare it for demand planning. Sprint 1 verifies that the infrastructure behaves predictably with scripted model responses and synthetic data. Sprint 2 connects a real model, adds the business logic, and evaluates the agent.

The [planning backend](../../../planning-api/README.md) already runs in Docker Compose. Sprint 1 adds the Agent API, one long-lived agent worker, and a FastMCP server that exposes planning operations as Model Context Protocol (MCP) tools.

## Agent definition and service boundaries

The four new Python projects will join the existing uv workspace.

| Directory | Responsibility |
|---|---|
| `packages/common/` | Provides shared functions to configure agent and operational tracing and isolate agent traces from the calling service. |
| `packages/agent-core/` | Defines the Pydantic AI agent, its instructions, capabilities, dependencies, and tool configuration. |
| `agent-api/` | Contains the FastAPI service and the worker. They manage workflow execution, conversation storage, and requests for human input. |
| `planning-mcp/` | Runs FastMCP as a separate Docker Compose service. It implements the planning tools by calling the planning backend over HTTP. |

The worker in `agent-api` imports `agent-core`. The agent package can run independently of `agent-api`, so the Sprint 2 evaluation runner can call the agent directly. We will decide how to organize the code inside each package during implementation.

## Agent API

The Agent API accepts requests to start, resume, and cancel runs. A run is one execution of the agent in a DBOS workflow. DBOS is a durable workflow library that queues work and records execution progress in PostgreSQL. The API submits runs to the DBOS queue and sends cancellation requests to DBOS. The worker runs the agent with the Pydantic AI `DBOSDurability` capability.

To test human input, a dummy tool requests approval from the user. The worker saves the pending tool call and ends the workflow. When the user responds, the API starts a new workflow in the same conversation. If the worker stops during a run, DBOS recovers the original workflow on restart.

After [cancellation or permanent failure](storage-findings.md#cancellation-and-permanent-failure), the Agent API reports the final run status. The user can continue the conversation from its last saved state.

### Live streaming

The worker writes events to a persistent DBOS stream for each run. The Agent API sends these events to the client over an open HTTP connection using Server-Sent Events (SSE). A client can reconnect with the run ID and the offset (position) of the last event it received.

| Feature | Sprint |
|---|---|
| Live model output | Sprint 1 |
| Live tool execution events | Sprint 1 |
| DBOS persistent streams | Sprint 1 |
| SSE endpoint | Sprint 1 |
| Stream reconnection by offset | Sprint 1 |
| Testing through curl | Sprint 1 |
| Business-specific progress events | Sprint 2, if needed |
| AG-UI or equivalent frontend protocol | Deferred |
| Frontend integration | Deferred |

Sprint 1 uses a simple event format. The two deferred items are outside both sprints. The API also lets clients retrieve run status, pending approval requests, and final results without opening a stream.

See [Live streaming and recovery](storage-findings.md#live-streaming) for how the worker and API handle interruptions.

## Storage

The Pydantic AI Harness library stores conversation history in PostgreSQL through `PostgresConversationStore`. DBOS stores checkpoints for recovery. The agent application links each conversation to its runs and pending requests. See [Agent storage and workflow recovery](storage-findings.md) for the proposed conversation lifecycle.

## Tool implementation

To inspect client data, the agent calls an MCP tool on `planning-mcp`. The server sends the corresponding HTTP request to `planning-api`. The planning backend reads client files from Garage, its object store. The worker needs no direct access to Garage.

### Open questions

We will resolve these questions during implementation.

- Should we generate tools from the planning backend's OpenAPI specification or write them individually?
- How do we handle tool results containing thousands of rows?
- How do we prevent a retried tool call from applying the same change twice during DBOS recovery?
- How do we track asynchronous jobs, such as forecasts, after the planning API returns a job ID?

## Model configuration

Use Pydantic AI's `FunctionModel` for all Sprint 1 runs, including interactive development and automated tests. A local function specifies the model's tool calls, streamed responses, and failures. The agent executes the tools through the normal runtime.

Do not call a real language model or request a model API key in Sprint 1. Let `agent-core` accept a model through configuration so Sprint 2 can use OpenRouter with the same runtime.

## Testing

Write integration tests for the [four end-to-end workflows](testing.md) before implementing the behavior they cover. Exercise the running services through the Agent API. Check observable outcomes. Unit tests, separate endpoint tests, and agent quality evaluations are outside Sprint 1.

| Workflow | Question | Primary capabilities |
|---|---|---|
| A. Inspect client data | Can a user inspect synthetic client data through the agent? | Agent execution, MCP, streaming, persistence, tracing |
| B. Request human approval | Can a conversation continue after approval or rejection? | Deferred tool calls, saved decisions, conversation continuity |
| C. Recover interrupted execution | Can a run survive a client disconnect and a worker restart? | Workflow recovery and stream reconnection |
| D. Cancel or fail a run | Can the user continue after an unsuccessful run? | Cancellation, permanent failure, conversation state |

## Proposed development setup

See [Local development and testing](../dev.md) for synthetic data, test commands, and Phoenix debugging.

- Use Swagger UI or `curl` to test the Agent API, DBOS queue, and worker together.
- Use `curl -N` to check that model output and tool events arrive before the run ends. Disconnect and reconnect by offset to check that the client can read events it missed.
- Mount the agent source directory read-only in the worker. Use [Compose Watch](https://docs.docker.com/reference/compose-file/develop/) with `action: restart` to reload edited code. Do not edit the code during recovery tests.

## Observability

Run Phoenix and Jaeger in Docker Compose. Use OpenTelemetry for both tracing pipelines. Phoenix receives agent traces for debugging and later online evaluation. Jaeger shows service activity such as API requests and workflow execution. The demo accepts incomplete traces in Jaeger.

See [Observability for the data onboarding agent](observability.md) for the trace structure, component responsibilities, and checks during implementation.

## Completion criteria

### Local runtime and agent behavior

- [ ] All Sprint 1 services run locally through Docker Compose.
- [ ] A user can start a conversation and receive an agent response.
- [ ] The agent can inspect synthetic client data through MCP.

### Live streaming and approval

- [ ] A client using `curl -N` receives model output and tool execution events before the run ends.
- [ ] The run continues when the client disconnects. The client can reconnect with the same run ID and last received offset to read missed events starting at the next offset.
- [ ] The Agent API returns run status, pending approval requests, and final results without an SSE connection.
- [ ] When a dummy tool requests approval, the current run and stream end. The user's decision starts a new run with its own stream in the same conversation.

### Persistence, recovery, and cancellation

- [ ] Conversation history persists across runs and worker restarts.
- [ ] After a worker restart, DBOS recovers an interrupted workflow with the same run ID.
- [ ] A user can cancel a run. On cancellation or permanent failure, the stream closes and the Agent API reports the final status. The conversation accepts new input from its last successfully saved state.

### Observability

- [ ] Phoenix groups traces by conversation. The traces for each run show the inputs, model and tool interactions, and outcome described in [the observability plan](observability.md#what-an-evaluator-needs-in-phoenix). Reconnecting to the stream does not start a new agent trace.
- [ ] Jaeger receives operational traces. Gaps in those traces are acceptable for the demo.

## Deferred to Sprint 2

[Sprint 2](../sprint-2/sprint-2-plan.md) covers real model integration through OpenRouter, the agent's business logic, the approval flow for changes to planning data, the evaluation runner, and application-specific error handling.
