# Agent storage and workflow recovery

This document applies to the single-user local demo from [Sprint 1](sprint-1-plan.md). It summarizes the relevant library features and proposes how the demo stores its state in PostgreSQL and recovers interrupted work. In the demo, a worker container runs a Pydantic AI agent inside DBOS workflows.

- DBOS is a durable workflow library. It queues workflows and saves their progress in PostgreSQL, so that it can recover an interrupted workflow after a restart.
- The Agent API is the FastAPI service that Sprint 1 adds. It accepts requests to start, resume, and cancel agent runs, and it submits the runs to the DBOS queue.

## Recommended reading

| Documentation | What it covers |
|---|---|
| [Pydantic AI — Persistence](https://pydantic.dev/docs/ai/core-concepts/persistence/) | How conversation storage, execution recovery, checkpoints, and memory work together. |
| [Pydantic AI — Durable execution with DBOS](https://pydantic.dev/docs/ai/capabilities/durable_execution/dbos/) | Recovery, human approval, streaming, tool execution, and idempotency. |
| [DBOS — Pydantic AI integration](https://docs.dbos.dev/integrations/pydantic-ai) | DBOS architecture and agent integration examples. |
| [DBOS — Long-lived, stateful agents](https://docs.dbos.dev/ai/stateful-agents) | Persistent agent state, conversation history, and concurrent message handling. |
| [Harness — Conversation stores](https://pydantic.dev/docs/ai/harness/conversation-store/) | Conversation persistence in PostgreSQL. |
| [Harness — Memory](https://pydantic.dev/docs/ai/harness/memory/) | Persistent knowledge across conversations. |
| [Pydantic AI — Compaction](https://pydantic.dev/docs/ai/capabilities/compaction/) | Managing long-running conversations and context limits. |

The DBOS integration guide still uses `DBOSAgent`. The current Pydantic AI documentation recommends `DBOSDurability` and schedules `DBOSAgent` for removal in v3.
  
## Persistence mechanisms

This section compares the persistence mechanisms in Pydantic AI and Pydantic AI Harness. The last column shows the proposed choice for this project.

| Mechanism | Responsibility | Proposed choice |
|---|---|---|
| Durable execution | Recover an interrupted run. | DBOS |
| `StepPersistence` | Save intermediate snapshots for inspection, continuation, and branching. | Skip initially |
| `ConversationStore` | Continue a conversation across agent runs. | `PostgresConversationStore` |
| `Memory` | Retain knowledge across conversations. | `PostgresMemoryStore`, if needed |
| Compaction | Manage the context supplied to the model. | Built-in capability, deferred with context management (see [Sprint 2](../sprint-2/sprint-2-plan.md)) |

### Human approval

The [Pydantic AI DBOS guide](https://pydantic.dev/docs/ai/capabilities/durable_execution/dbos/) recommends ending the current workflow when the agent requests approval. Once the human responds, the application starts a new workflow with the saved conversation and approval results.

The diagram below is an example. It shows a future approval of a data transformation. In Sprint 1, a dummy tool tests the same approval flow without changes to planning data.

```text
Conversation A
│
├── DBOS workflow 1
│   ├── Investigate data
│   ├── Generate transformation
│   ├── Request approval
│   ├── Save conversation
│   └── Complete workflow
│
│   Human reviews the proposal
│
├── DBOS workflow 2
│   ├── Load conversation
│   ├── Receive approval results
│   ├── Apply transformation
│   ├── Validate output
│   └── Complete workflow
│
└── DBOS workflow 3
    └── Continue the conversation
```

DBOS also supports waiting within the same workflow with `recv_async`. This option requires the application to handle timeouts and application version compatibility during recovery.

### Live streaming

In Sprint 1, the worker writes live model output and tool execution events to a persistent DBOS stream for each run. The Agent API reads the stream and sends events to an HTTP client such as `curl` using Server-Sent Events (SSE). Frontend integration and the choice of a frontend protocol such as AG-UI are deferred beyond [Sprint 2](../sprint-2/sprint-2-plan.md).

Pydantic AI's ordinary `run_stream()` and `run_stream_events()` methods buffer model events inside DBOS workflows. To receive model output as the model generates it, configure the `event_stream_handler` on `DBOSDurability`. The worker can continue to call `agent.run()`.

```text
Pydantic AI agent
  │
  ▼
DBOSDurability event stream handler
  │
  ▼
DBOS persistent stream
  │
  ▼
Agent API / SSE
  │
  ▼
HTTP client (curl)
```

Each event has a position in the stream, called an offset. If a client disconnects, the run continues. The client can reconnect with the run ID and the last offset it received. The API resumes delivery from the next event.

DBOS can retry a step and write the same event at a new offset. Reconnecting by offset cannot prevent these duplicates. The saved conversation is the authoritative record of the final response. The API also exposes run status, pending approval requests, and final results independently of the stream.

[DBOS streaming integration](https://pydantic.dev/docs/ai/capabilities/durable_execution/dbos/) · [DBOS durable streams](https://docs.dbos.dev/python/tutorials/workflow-communication)

### Long-term memory

The [Memory capability](https://pydantic.dev/docs/ai/harness/memory/) provides:

- PostgreSQL storage.
- Memory namespaces.
- Tools for reading and updating memory.
- Automatic injection of selected memory into model context.
- Token limits for injected memory.

Each client can have a separate memory namespace. Agent memory can retain informal knowledge, investigation notes, and useful observations. The planning backend remains the source of approved business requirements and mappings.

## Proposed storage architecture

```text
PostgreSQL
│
├── DBOS
│   ├── Workflow queue
│   ├── Execution checkpoints
│   ├── Step results
│   └── Event streams
│
├── Pydantic AI Harness
│   ├── Conversation store
│   └── Memory store
│
├── Agent application
│   ├── Session metadata
│   ├── Conversation-to-client mapping
│   ├── Run metadata
│   └── Pending human interactions
│
└── Existing planning backend
    ├── Client profiles
    ├── Dataset versions
    ├── Approvals
    └── Planning jobs

Garage
├── Original files
├── Processed datasets
└── Agent-generated artifacts
```

Under PostgreSQL, each branch names the component that owns the data below it. Garage is the object store for files. Sprint 1 uses DBOS event streams. The memory store remains optional.

## Proposed conversation lifecycle

**One conversation can span multiple DBOS workflows.** For the demo, each user session has one conversation. Only one run can update it at a time.

The application keeps the same `conversation_id` across runs. Each run has a new `run_id`, which also serves as the [DBOS workflow ID](https://docs.dbos.dev/python/reference/client). Recovery reuses that ID. A new message or a completed review starts a new run.

### Start a run

1. The Agent API checks the client, conversation, and request ID. A repeated request returns the existing run.
2. In one PostgreSQL transaction, the API locks the conversation row, checks its state, and records the input and queued run. A competing request receives a conflict response.
3. The API submits the run ID to DBOS. If the API stops before it confirms submission, it resubmits the queued run with the same workflow ID on restart.
4. The worker loads the saved conversation and run input in a DBOS step. It passes the conversation to `agent.run()` with the new message or review results.
5. While the agent runs, the worker writes events to the run's DBOS stream.
6. The worker saves the resulting conversation and marks the run complete. The conversation becomes ready for another message or waits for review.

### Continue after review

When Pydantic AI returns `DeferredToolRequests`, the worker saves the tool call ID and proposed arguments for each deferred call. If the call proposes a change to planning data, the worker also saves the change ID and input version. The workflow and its stream end. The run after review has its own stream.

Once the human approves or rejects each call, the API starts a new workflow with `DeferredToolResults` keyed by the original tool call IDs. A revised proposal requires a new review. The [planning backend](../../../planning-api/src/planning_api/data_routes.py) checks approvals before it applies a change.

### Cancellation and permanent failure

When a run is cancelled or fails permanently, the run ends and its event stream closes. The Agent API reports whether the run was cancelled or failed.

The application preserves the last successfully saved conversation state. The user can send another message in the same conversation.

If the client disconnects, the run continues. The client can reconnect using the run ID and the last event offset it received.

### Recover from interruption

| Interruption | Proposed behavior |
|---|---|
| The worker stops during a run. | DBOS recovers the same workflow. A custom tool that performs I/O uses `@DBOS.step`. Before retrying a write, the tool uses a stable idempotency key where supported or checks the previous outcome. |
| The worker stops while saving the result. | The worker uses one PostgreSQL transaction for the Harness save, pending requests, and run status. It passes the same connection to `PostgresConversationStore`. On replay, it skips the save if the run already completed. |
| The client loses its connection. | The client resumes reading the same stream by run ID and offset. Reconnecting does not start another run. |
