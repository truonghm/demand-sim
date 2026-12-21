# Sprint 2 plan

## Goal

Develop and evaluate a single-user agent that helps a planner prepare client data for demand planning. [Sprint 1](../sprint-1/sprint-1-plan.md) provides the Agent API, a worker that runs the agent, saved conversations, and Model Context Protocol (MCP) tools for calling the planning backend.

## Development

Sprint 2 focuses on the agent core logic, which is the non-deterministic part of the demo, while Sprint 1 handles most of the infrastructure concerns. As such for Sprint 2, development will be eval-driven via golden datasets, eval metrics, and Phoenix as the tracing and eval platform.

See [Local development and testing](../dev.md) for basic instructions on model access, synthetic data, and debugging with Phoenix. 

## Planned work

- Select demonstration scenarios for onboarding a new client and processing later data deliveries. Define the expected result for each scenario.
- Build an evaluation runner that repeats the scenarios and checks the agent's actions and results against those expectations.
- Develop the agent's instructions and logic for investigating data, asking questions, and proposing changes.
- Connect human decisions to the [planning backend's approval checks](../../../planning-api/src/planning_api/changes.py). Define how the agent handles rejected proposals and application errors.
- Model integration: Sprint 2 introduces real model requests through OpenRouter. The proposed initial development model is GPT-6 Luna (`openai/gpt-6-luna`), subject to availability through the development account. Verify connectivity, live model output, tool calls, and the corresponding Phoenix traces with the real provider. Keep the [Sprint 1 integration workflows](../sprint-1/testing.md) on Pydantic AI's `FunctionModel`. Its scripted responses keep infrastructure checks repeatable as the agent's business logic changes.

## Lower priorities, on an as-needed basis

- [Sprint 1 live streaming](../sprint-1/sprint-1-plan.md#live-streaming) delivers model output and tool execution events through Server-Sent Events (SSE). Sprint 2 can add progress events specific to the onboarding scenarios if needed.
- Security and guardrails: depending on what the agent core logic is; might require some basic security or guardrail measures.
- Progessive tool disclosure: Pydantic AI's built-in [ToolSearch](https://pydantic.dev/docs/ai/capabilities/tool-search/) lets the model discover tools marked with `defer_loading=True` when it needs them. It uses the provider's native search when available and a local `search_tools` tool otherwise.
- Code Mode and Monty: Monty is the Python interpreter that runs model-generated code in Harness Code Mode. For sprint 2: Do we need it, and if yes, how do we expose tools to Code Mode, the Pydantic AI Harness feature that lets model-generated Python call tools? The table shows what happens to Monty variables in each scenario (Note: Monty variables can disappear between runs. This can occur even if the same Docker worker container runs continuously. The agent should save important intermediate results as artifacts or reference them through backend dataset IDs. See [Harness — Code Mode](https://pydantic.dev/docs/ai/harness/code-mode/) for details on sandbox state and compatibility with durable execution.)

  | Scenario | Behavior |
  |---|---|
  | Multiple code snippets within one agent run | Variables persist. |
  | Workflow recovery | Workflow replay can reconstruct sandbox state by executing recorded snippets again. |
  | New agent run | Starts with a fresh interpreter by default. |
  | Persistent interpreter across runs using `repl_store` | Available outside durable execution. |
  | `repl_store` with durable execution | Not used. |

## Out of scope

- Frontend integration and event protocol: When we build the user interface, we will decide how it consumes the existing event stream and whether to use a frontend protocol such as AG-UI. Frontend work is for sprint 3+.
