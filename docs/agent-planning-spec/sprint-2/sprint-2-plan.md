# Sprint 2 plan

## Goal

Develop and evaluate a single-user agent that helps a planner prepare client data for demand planning. [Sprint 1](../sprint-1/sprint-1-plan.md) provides the Agent API, a worker that runs the agent, saved conversations, and Model Context Protocol (MCP) tools for calling the planning backend.

[Sprint 1 live streaming](../sprint-1/sprint-1-plan.md#live-streaming) delivers model output and tool execution events through Server-Sent Events (SSE). Sprint 2 can add progress events specific to the onboarding scenarios if needed.

See [Local development and testing](../dev.md) for model access, synthetic data, and debugging with Phoenix.

## Model integration

Sprint 2 introduces real model requests through OpenRouter. The proposed initial development model is GPT-6 Luna (`openai/gpt-6-luna`), subject to availability through the development account.

Verify connectivity, live model output, tool calls, and the corresponding Phoenix traces with the real provider. Keep the [Sprint 1 integration workflows](../sprint-1/testing.md) on Pydantic AI's `FunctionModel`. Its scripted responses keep infrastructure checks repeatable as the agent's business logic changes.

## Planned work

- Select demonstration scenarios for onboarding a new client and processing later data deliveries. Define the expected result for each scenario.
- Build an evaluation runner that repeats the scenarios and checks the agent's actions and results against those expectations.
- Develop the agent's instructions and logic for investigating data, asking questions, and proposing changes.
- Connect human decisions to the [planning backend's approval checks](../../../planning-api/src/planning_api/changes.py). Define how the agent handles rejected proposals and application errors.

### Code Mode and Monty

How do we expose tools to Code Mode, the Pydantic AI Harness feature that lets model-generated Python call tools?

#### Monty state under durable execution

Monty is the Python interpreter that runs model-generated code in Harness Code Mode. The table shows what happens to Monty variables in each scenario.

| Scenario | Behavior |
|---|---|
| Multiple code snippets within one agent run | Variables persist. |
| Workflow recovery | Workflow replay can reconstruct sandbox state by executing recorded snippets again. |
| New agent run | Starts with a fresh interpreter by default. |
| Persistent interpreter across runs using `repl_store` | Available outside durable execution. |
| `repl_store` with durable execution | Not used. |

Monty variables can disappear between runs. This can occur even if the same Docker worker container runs continuously. The agent should save important intermediate results as artifacts or reference them through backend dataset IDs.

See [Harness — Code Mode](https://pydantic.dev/docs/ai/harness/code-mode/) for details on sandbox state and compatibility with durable execution.

## Work deferred beyond Sprint 2

### Security and guardrails

We will defer all work on security and guardrails.

### Context management

We will defer context management, which controls what the model receives in its context window. For future reference, Pydantic AI's built-in [ToolSearch](https://pydantic.dev/docs/ai/capabilities/tool-search/) lets the model discover tools marked with `defer_loading=True` when it needs them. It uses the provider's native search when available and a local `search_tools` tool otherwise.

### Frontend integration and event protocol

When we build the user interface, we will decide how it consumes the existing event stream and whether to use a frontend protocol such as AG-UI.
