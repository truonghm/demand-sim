# End-to-end testing for the agent infrastructure

## Testing principles

[Sprint 1](sprint-1-plan.md) checks whether the local data onboarding agent can execute tools, stream responses, preserve conversations, and recover from interruptions. Use Pydantic AI's `FunctionModel` for every run. This local model follows a script. No real model requests or model API keys are needed.

Write tests for workflows A through D before implementing the behavior they cover. Mark the tests with `integration`. Run them in order, stop at the first failure, fix the cause, and repeat from A. See [Local development and testing](../dev.md#verify-a-change) for the test command.

Act as the user and reviewer through the Agent API. Check results visible through the API, the event stream, and the tracing services. Intermediate requests can supply identifiers for later actions without a separate assertion for each request. Keep unit tests, individual endpoint tests, and assessments of the agent's judgment or wording outside this suite.

## Shared fixtures and test environment

Start each suite with fresh test data and conversations. Use the [clean synthetic dataset](../dev.md#start-the-planning-backend) from `fixtures/seed-42/clean/baseline_history`. Use the dataset version IDs returned during setup. Compare results with the source files, independently of previous test runs.

Run the actual services in Docker Compose. The Agent API queues work for the agent worker. DBOS records workflow progress in PostgreSQL. The worker calls planning tools through the Model Context Protocol (MCP) server and writes events to a persistent DBOS stream. The Agent API delivers the events using Server-Sent Events (SSE).

Keep the conversation ID, run ID, and stream offset from the API responses or events. An offset identifies an event's position within a run. Use the conversation ID to find the Phoenix session and the run ID to identify the relevant traces.

## Scripted model behavior

The script controls model responses, including tool requests, streamed text, and deliberate failures. Let the agent runtime execute the tools, process approvals, and save the conversation. For example, the script can read a product name from the tool result and return it in several chunks. A fixed answer could hide a missing tool result.

For interruption tests, choose a point where the test can observe that the run is active and hold it there until the test acts. A fixed delay can let a fast run finish before the interruption. The implementer chooses the inputs, synchronization mechanism, and method of triggering permanent failure.

## Workflow A. Inspect client data

### Actions

1. Start a conversation and request inspection of a known record in a seeded table. Supply its dataset version ID.
2. Read the SSE stream while the agent calls the MCP tool. Have the scripted model emit the first chunk of its answer and wait for a signal from the test.
3. Wait for the client to receive that text chunk over SSE. Check that the run is still active, then signal the model to finish. Fail the test if the chunk does not arrive within the test timeout.
4. Retrieve the final status and response through the API without an open stream. Send a follow-up message that requires a value from the first exchange.
5. Inspect the recorded operations in Phoenix and check that Jaeger received service activity.

### Expected outcomes

- The client receives tool events during the run. It receives the first text chunk before the test releases the model.
- The tool result matches the fixture. For example, in `dim_product.csv`, product `SKU-001` has the name `Vimora A Green tea 350 mL`.
- The model receives the tool result. The follow-up retrieves the expected value from the saved conversation without the user repeating it.
- The two runs have different run IDs and share one conversation and one Phoenix session. The [Phoenix traces](observability.md#what-an-evaluator-needs-in-phoenix) show the agent input, scripted model exchanges, tool arguments and results, and final responses.
- Jaeger receives operational traces. Gaps between services are acceptable.

## Workflow B. Request human approval

### Actions

1. Send a message containing a value unique to this test and let the run complete.
2. In the same conversation, trigger the dummy tool that requires approval. Retrieve the pending request through the Agent API.
3. Restart the agent worker while the request awaits review. Retrieve the request again and approve it through the API. Have the scripted model read the original value from the conversation history and return it.
4. Repeat the approval scenario with a new request and reject it.

### Expected outcomes

- Each request ends its run and stream. The same pending request remains available after the restart.
- After the restart, the run that follows approval returns the original value. Only the first message supplies that value. The tool arguments and the review decision omit it.
- Each decision starts a new run with its own stream in the original conversation. The agent receives the decision for the original tool call.
- The approved action executes once. The rejected action never executes. Check the dummy action's observable result or execution record independently of the scripted response.

## Workflow C. Recover interrupted execution

### Actions

1. Start a run in a conversation with a previously saved message. Have the agent call a tool that records each execution separately. The record must survive a worker restart and reveal any repeated execution.
2. In the next model request, stream a value from the completed tool result. When the client receives that chunk, record its offset and disconnect.
3. Let the model emit another chunk and pause before finishing. Once the event is in the persistent stream, interrupt the agent worker. Restart it with unchanged code.
4. Reconnect using the original run ID and recorded offset. Let the recovered model request finish, even if it reaches the same pause again. Retrieve the final result and check the tool's execution record.

### Expected outcomes

- The client disconnect leaves the run active. DBOS recovers the interrupted workflow with the same run ID.
- The execution record shows one invocation of the completed tool. DBOS reuses its saved result when the interrupted model request runs again.
- Delivery resumes at the next offset and includes the missed event. A retried step can write a repeated event at a new offset. Check the saved outcome independently of the event count.
- The conversation retains the earlier message and contains one completed outcome for the recovered run. Reconnection alone creates no new agent trace. If recovery produces multiple traces, they share the run ID.

## Workflow D. Cancel or fail a run

### Actions

1. Save a known value in a successful conversation turn. Start another run and cancel it through the API while it is active.
2. Retrieve the final status. Send a follow-up message that asks for the saved value.
3. Repeat the scenario with a scripted permanent failure in place of cancellation.

### Expected outcomes

- The event stream closes in both cases. The API distinguishes cancellation from permanent failure.
- After either outcome, the same conversation accepts another message. The model receives the last successfully saved state and returns the expected value.
- Phoenix shows where execution stopped and records the error for the failed run.
