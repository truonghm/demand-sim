# Demand planning chat

This is a local text chat for the planning agent. It uses [assistant-ui](https://www.assistant-ui.com/) with the stock theme, thread, thread list, composer and tool components.

Agent replies use [Markdown text](https://www.assistant-ui.com/elements/markdown-text) for headings, emphasis, lists, links, code and tables. Wide tables scroll horizontally. The chat displays image descriptions as text. User messages, tool calls and review evidence retain their original text.

## Run the local demo

You need Node.js 24 or later, npm, Docker Compose and uv. The commands below use a separate Compose project with loopback ports 38170 and 38171. They start the repository's scripted worker without model credentials.

From the repository root, you can start the services with these commands.

```sh
mkdir -p frontend/.demo
export COMPOSE_PROJECT_NAME=s2-demo-frontend
export PLANNING_PORT=38170 AGENT_API_PORT=38171 PHOENIX_PORT=0 JAEGER_PORT=0
OPENROUTER_API_KEY='' docker compose -f planning-api/compose.yaml up -d --build --wait
```

For a fresh database, you can generate and load the clean synthetic baseline with these commands. If the repository already has `fixtures/seed-42/clean`, you can skip generation and use its `baseline_history` directory in the seed command.

```sh
UV_PROJECT_ENVIRONMENT="$PWD/frontend/.demo/synth-venv" \
  uv run --directory packages/demand-data-synth --locked --no-dev \
  python -m demand_data_synth --seed 42 --output-dir "$PWD/frontend/.demo/clean"

PLANNING_API_URL=http://127.0.0.1:38170 \
  uv run --locked --no-dev --package planning-api planning-demo seed \
  frontend/.demo/clean/baseline_history > frontend/.demo/baseline.json
```

The seed command returns the approved version IDs for this database. You can keep the same file across restarts. The file and local settings are ignored by Git.

```sh
cd frontend
cp .env.example .env.local
npm ci
npm run dev
```

You can open [the demo](http://127.0.0.1:5173/). A suggestion fills the composer. You can inspect or edit it before you send it. The scripted worker accepts JSON commands.

- **Inspect SKU-001 in the product table** calls the planning tool. You can expand the tool list and check its arguments and result. **Recall the inspected product** uses the saved conversation.
- **Remember a value for an approval** saves a value. **Request approval for a demo action** pauses for your choice. You can reload the page before you select **Approve** or **Reject**. This example uses the scripted worker's dummy action.

You can stop Vite with Ctrl+C. From the repository root, `docker compose -p s2-demo-frontend -f planning-api/compose.yaml down` stops this project and keeps its volumes.

## Use an existing backend

The Agent API and worker need the integration changes in this worktree. The API serves conversation summaries and run history. The worker includes nested calls in new tool result events. Older streams still work with the information they contain.

The Vite server reads these settings from `frontend/.env.local` or its shell. A restart loads changes to the version file.

| Setting | Purpose |
| --- | --- |
| `AGENT_API_URL` | The Agent API base URL. The default is `http://127.0.0.1:8001`. The example uses port 38171. |
| `PLANNING_CLIENT_ID` | The client configured on the Agent API and planning tools. The default is `demo`. |
| `PLANNING_VERSIONS_FILE` | The path to the seed output for this client and database, relative to `frontend/` or absolute. If omitted, the app hides the data menu and table examples. |
| `DEMO_SCRIPTED` | `true` displays scripted examples. The default is `false` for natural language. This setting changes only the UI. |
| `PLANNING_REVIEWER_ID` | An optional local reviewer identity for planning decisions. The default allows inspection of a pending preview without a decision. |

Both `npm run dev` and `npm run preview` provide the same-origin API proxy and `/demo-config`. The static files in `dist/` alone do not provide these endpoints. The proxy sets the client header and adds the configured reviewer header only to decision requests. The browser receives the table names and IDs, the scripted mode flag and a reviewer availability flag.

## Use natural language and review previews

The [backend guide](../docs/agent-planning-spec/dev.md#openrouter-access-from-sprint-2-onward) explains how to configure OpenRouter. The key belongs only in the backend shell and worker. You can keep it out of Vite, local files and browser requests.

With the same Compose project and port settings as above, you can recreate your demo worker in the backend shell after exporting `OPENROUTER_API_KEY`.

```sh
docker compose -f planning-api/compose.yaml up -d --no-deps --force-recreate agent-worker
```

In `frontend/.env.local`, you can set `DEMO_SCRIPTED=false` and restart Vite in a separate shell. I recommend a new conversation each time you change worker modes. **Data versions** adds visible `name: UUID` references to your message. For example, you can ask "Check the distributor shares for LOC-001 and SKU-002" and add `map_distributor_allocation`. The composer sends the text you see.

The local planning backend simulates two reviewer identities. From `frontend/`, you can run each reviewer in a separate terminal with the same client, backend and version settings.

```sh
PLANNING_REVIEWER_ID=technical npm run dev -- --port 5174
PLANNING_REVIEWER_ID=planner npm run dev -- --port 5175
```

You can open the same conversation from the sidebar or keep the URL fragment and change the port. The technical reviewer uses port 5174. If a second decision is required for business meaning, the planner uses port 5175. The preview ID, hash, scope, parameters and impact come from the stored pending request. A decision sends only a request ID, tool call ID and choice. The backend checks the reviewer and saved evidence before it starts the continuation.

A refused decision leaves the request pending. If the review status is unknown, I recommend checking the preview in the [planning backend](../docs/agent-planning-spec/dev.md#live-onboarding-and-approval) before you retry. A recorded approval alone does not confirm publication. These local identities are for a trusted demo machine. They do not authenticate users.

## How the chat works

The [Pydantic AI integration](https://www.assistant-ui.com/docs/runtimes/pydantic-ai) describes an AG-UI endpoint. This backend already owns the conversation, DBOS queue, approval checks and durable streams. The app uses [ExternalStoreRuntime](https://www.assistant-ui.com/docs/runtimes/custom/external-store) to connect assistant-ui to those endpoints.

- The URL fragment identifies the conversation. The sidebar and transcript come from client-scoped reads. The app replays the recorded streams when you reopen a conversation.
- The reader reconnects after the last complete event offset. A saved reply replaces streamed text after success. A disconnected reader can reconnect without submitting a new run.
- Switching chats leaves work running. **Stop generating** requests cancellation. The UI waits for the saved status. A partial reply from a failed or cancelled run remains visible and is excluded from the agent's next turn.
- **Retry submission** reuses the original request ID and payload after a lost response. The app never automatically submits a decision.
- Calls appear in invocation order. Nested MCP calls appear under `run_code` when the parent returns its recorded metadata. A deferred call keeps its original place when its continuation returns the result.

## Checks

From `frontend/`, `npm test` runs the local tests and `npm run build` creates the production bundle. You can use the commands below with the standard scripted demo running and the seed manifest loaded.

```sh
npx playwright install chromium
npm run test:browser
```

The browser test creates two conversations. It checks the seeded product, follow-up, reload, both decisions, a lost decision response and recovery after an intentional worker failure. The worker logs that failure. You can set `DEMO_URL` for a different local port or `CHROMIUM_PATH` for an installed Chromium executable.
