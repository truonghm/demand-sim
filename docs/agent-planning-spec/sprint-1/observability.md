# Observability for the data onboarding agent

## Sprint 1 goal

Sprint 1 verifies that Phoenix records complete traces of the local data onboarding agent. Pydantic AI's `FunctionModel` supplies scripted tool calls and responses. The agent runs the tools and streams events through the same infrastructure used for interactive development.

The [Sprint 1 workflows](testing.md) check what Phoenix records. Evaluation of the agent's decisions and response quality begins in Sprint 2. The traces will also support later online evaluation, which checks agent behavior during actual use.

The demo uses OpenTelemetry to record what the agent and its services do. A **span** records one operation, such as a tool call. A **trace** groups related spans under a root span. The parent of each child span shows which operation started it.

Phoenix and Jaeger run in Docker Compose. Each receives spans through a separate tracing pipeline.

- **Agent tracing** sends agent runs, model requests, and tool calls to Phoenix. Evaluators need a complete record of how these operations relate to each other.
- **Operational tracing** sends service activity such as API requests, workflow execution, and network calls to Jaeger. The demo accepts incomplete or disconnected traces in Jaeger.

## What an evaluator needs in Phoenix

One agent run is the unit of evaluation. A run starts when the agent receives a message or a human review decision. It ends when the agent returns a response, requests human input, fails, or is cancelled.

Each run normally produces one trace. Recovery can produce more than one. The agent run is the root span. Model requests and tool calls appear beneath it. The trace must let an evaluator answer these questions.

- What input did the agent receive? Which agent version and configuration handled it?
- Which tools did the agent call, with what arguments? What did each tool return, or how did it fail?
- What did the model receive and return on each request? Which tool results did it see?
- What response or request for human input did the agent return? If the run failed or stopped, where did it stop?

For example, a tool might return thousands of rows while the agent sends only a summary to the model. The evaluator needs to distinguish the tool result from the summary the model received.

**Open question for implementation.** How much of a large tool result should Phoenix store? The trace must still show what the model received.

## Conversations, approvals, and recovery

Pydantic AI is the framework used to build the agent. The Agent API queues one DBOS workflow per run. The worker executes it. DBOS records workflow progress so it can recover interrupted work. Each execution of the same workflow is an attempt at the same run.

Use the conversation identifier (`conversation_id`) as the Phoenix session ID to group related traces. Record the run identifier (`run_id`) as trace metadata. The worker also uses it as the DBOS workflow ID.

| Event | Effect on evaluation |
|---|---|
| The agent requests approval. | The run ends. The trace includes the request for approval. |
| The user approves or rejects the request. | A new run starts a new trace in the same Phoenix session. |
| DBOS recovers an interrupted workflow. | Recovery keeps the same `run_id`. If recovery produces separate traces, they represent attempts at the same run. Later evaluations should count these attempts as one run. |

## Responsibilities

| Component | Responsibility |
|---|---|
| `packages/common/` | Provides shared functions to configure both tracing pipelines and to isolate the agent trace from the calling service. |
| `packages/agent-core/` | Defines the agent trace structure and evaluation metadata. Uses Pydantic AI's built-in instrumentation to record agent runs, model requests, and tool calls. |
| Agent API and worker in `agent-api/` | The API initializes operational tracing. The worker initializes both pipelines. Each records its own service operations. |
| `planning-mcp/` | Initializes operational tracing for the service that exposes planning tools through the Model Context Protocol (MCP). |
| Standalone evaluation runner (Sprint 2) | Initializes only agent tracing and calls `agent-core` directly. It uses the same trace structure and field meanings as the worker without starting the Agent API. |

## Tracing decisions

An OpenTelemetry tracer provider controls how the application records and exports spans. Use the global provider for Jaeger. Pass a separate provider explicitly to Pydantic AI. On the agent provider, use the OpenInference span processor to translate Pydantic AI span attributes into the fields Phoenix uses.

The tracing context identifies the active span. New spans normally inherit it as their parent, even when the spans use different providers. If the agent inherits a workflow span as its parent, Phoenix receives an agent span whose parent exists only in Jaeger.

At the outermost agent call, save the caller's tracing context and start an independent root span. Keep the root span open throughout asynchronous work. Let nested calls inherit their active parent. Restore the caller's context when the run ends, including on failure or cancellation.

For example, Phoenix must show an MCP tool call under the agent run. Jaeger may show the underlying HTTP request with a parent visible only in Phoenix. The demo accepts this gap. Switching back to the operational context for each service call is deferred.

## Live streaming in Sprint 1

The worker writes model output and tool execution events to a persistent DBOS stream. The Agent API delivers these events to clients using Server-Sent Events (SSE).

The Phoenix root span follows the agent run. Keep it open while the agent produces events and close it when the run ends, including on failure or cancellation. A client disconnect leaves the run active. Reconnecting to read missed events does not start another agent trace.

## Checks during implementation

- **Startup.** Configure the global provider before DBOS starts. Check that importing agent code before startup does not permanently disable tracing. Check that missing setup produces a warning and that intentionally disabled tracing stays silent.
- **Phoenix integration.** Verify that OpenInference translates the selected Pydantic AI tracing format correctly. Check that the agent, scripted model requests, and tool calls appear as related spans. Compare the recorded messages, arguments, results, and failures with the test scenario. Check for duplicate spans from automatic instrumentation.
- **Streaming.** Disconnect and reconnect while the agent is working. Check that Phoenix still shows the model requests and tool calls made while the client was disconnected.
- **Recovery.** Restart the worker during a run. Check for missing or repeated spans when DBOS replays work and verify that traces from the same run share its `run_id`.

## Later work

In Sprint 2, verify tracing with a real model through OpenRouter. Check provider-specific data such as actual token usage and cost where available. Compare traces from the standalone runner and the worker. Code Mode lets model-generated Python call tools. Check that evaluators can inspect each of those calls in Phoenix.
