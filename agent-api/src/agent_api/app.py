"""HTTP interface for queued planning runs and their persistent events."""

import os
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from typing import Annotated

from dbos import DBOSClient
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field

from . import storage
from .api_tracing import configure_api_tracing
from .workflows import EVENT_STREAM, enqueue, open_client

# DBOS 3.9.0 binds both ends of a 100-event batch as PostgreSQL integers.
# The first batch starts one event after the client's last offset.
MAX_LAST_OFFSET = (2**31 - 1) - 100 - 1


class Message(BaseModel):
    """Submit one message with a stable request ID for retries."""

    request_id: str = Field(min_length=1)
    message: str = Field(min_length=1)


class ReviewDecision(BaseModel):
    """Approve or reject the original tool call with a stable request ID."""

    request_id: str = Field(min_length=1)
    tool_call_id: str = Field(min_length=1)
    decision: storage.Decision


class Conversation(BaseModel):
    """Identify a conversation owned by the client."""

    conversation_id: str


class AcceptedRun(Conversation):
    """Identify the workflow assigned to a submission."""

    run_id: str


class RunStatus(AcceptedRun):
    """Expose the saved outcome without the message or queue bookkeeping."""

    status: str
    output: str | None


class ConversationSummary(AcceptedRun):
    """The first message excerpt and latest run for a conversation in the sidebar."""

    title: str
    status: str


@dataclass(frozen=True)
class Services:
    """Resources shared by requests during one API lifespan."""

    store: storage.Store
    client: DBOSClient


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Resubmit runs left between the storage commit and queue confirmation."""
    database_url = os.environ["AGENT_DATABASE_URL"]
    async with open_client(database_url) as client, storage.open_store(database_url) as store:
        for run in await store.queued_runs():
            await enqueue(client, store, run)
        app.state.services = Services(store, client)
        yield


configure_api_tracing()
app = FastAPI(title="Planning Agent API", lifespan=lifespan)


@app.exception_handler(storage.NotFound)
async def not_found(request: Request, error: storage.NotFound) -> JSONResponse:
    """Keep resources owned by other clients private."""
    return JSONResponse({"detail": "Resource not found."}, status_code=404)


@app.exception_handler(storage.Conflict)
async def conflict(request: Request, error: storage.Conflict) -> JSONResponse:
    """Report a conflicting submission or conversation state."""
    return JSONResponse({"detail": str(error)}, status_code=409)


async def services(request: Request) -> Services:
    """Get the active store and DBOS client."""
    return request.app.state.services


async def client_id(x_client_id: Annotated[str, Header()]) -> str:
    """Restrict the demo to the client configured for the planning tools."""
    if x_client_id != os.getenv("PLANNING_CLIENT_ID", "demo"):
        raise HTTPException(status_code=403, detail="Unknown client.")
    return x_client_id


Resources = Annotated[Services, Depends(services)]
ClientId = Annotated[str, Depends(client_id)]


async def lookup_run(run_id: str, client: ClientId, resources: Resources) -> storage.Run:
    """Check ownership before sending status or opening an event stream."""
    return await resources.store.get_run(client, run_id)


OwnedRun = Annotated[storage.Run, Depends(lookup_run)]


async def ordered_history(
    client: str, resources: Services, conversation_id: str | None = None,
) -> list[storage.HistoryEntry]:
    """Use DBOS creation order for the client's runs without deserializing workflow payloads.

    A newly reserved run can still be waiting for enqueue. Keep it at the end
    of its conversation until DBOS has registered it.
    """
    runs = await resources.store.history(client, conversation_id)
    if not runs:
        return []
    by_id = {run.run_id: run for run in runs}
    workflows = await resources.client.list_workflows_async(
        workflow_ids=list(by_id), load_input=False, load_output=False, sort_desc=False,
    )
    ordered = [by_id.pop(workflow.workflow_id) for workflow in workflows]
    return [*ordered, *by_id.values()]


@app.get("/v1/conversations")
async def list_conversations(client: ClientId, resources: Resources) -> list[ConversationSummary]:
    """List nonempty conversations for the configured client, most recent first."""
    summaries: dict[str, ConversationSummary] = {}
    for run in await ordered_history(client, resources):
        previous = summaries.pop(run.conversation_id, None)
        summaries[run.conversation_id] = ConversationSummary(
            conversation_id=run.conversation_id,
            title=previous.title if previous else run.message or "",
            run_id=run.run_id,
            status=run.status,
        )
    return list(reversed(summaries.values()))


@app.get("/v1/conversations/{conversation_id}/runs")
async def list_runs(conversation_id: str, client: ClientId, resources: Resources) -> list[storage.HistoryEntry]:
    """Restore the visible turns and the identifiers needed to replay their durable streams."""
    return await ordered_history(client, resources, conversation_id)


@app.post("/v1/conversations", status_code=201)
async def create_conversation(client: ClientId, resources: Resources) -> Conversation:
    """Create an empty conversation."""
    return Conversation(conversation_id=await resources.store.create_conversation(client))


@app.post("/v1/conversations/{conversation_id}/runs", status_code=202, response_model=AcceptedRun)
async def start_run(conversation_id: str, body: Message, client: ClientId, resources: Resources) -> storage.Run:
    """Queue a message or return the run for a repeated request."""
    run = await resources.store.submit(client, conversation_id, body.request_id, body.message)
    await enqueue(resources.client, resources.store, run)
    return run


@app.get("/v1/runs/{run_id}", response_model=RunStatus)
async def get_run(run: OwnedRun) -> storage.Run:
    """Read the current status and committed output independently of SSE."""
    return run


@app.post("/v1/runs/{run_id}/cancel", status_code=202, response_model=AcceptedRun)
async def cancel_run(run: OwnedRun, resources: Resources) -> storage.Run:
    """Stop an owned workflow and let DBOS drain its stream for all readers."""
    if run.status == "cancelled" or await resources.store.cancel_run(run.run_id):
        await resources.client.cancel_workflow_async(run.run_id)
    return run


@app.get("/v1/conversations/{conversation_id}/pending-approval")
async def pending_approval(
    conversation_id: str, client: ClientId, resources: Resources
) -> storage.PendingApproval:
    """Read the saved tool call that awaits review."""
    return await resources.store.pending_approval(client, conversation_id)


@app.post("/v1/conversations/{conversation_id}/decisions", status_code=202, response_model=AcceptedRun)
async def decide(
    conversation_id: str, body: ReviewDecision, client: ClientId, resources: Resources,
    x_reviewer_id: Annotated[str | None, Header()] = None,
) -> storage.Run:
    """Queue the continuation or return the run for a repeated decision."""
    run = await resources.store.decide(
        client, conversation_id, body.request_id, body.tool_call_id, body.decision, x_reviewer_id
    )
    await enqueue(resources.client, resources.store, run)
    return run


@app.get("/v1/runs/{run_id}/events", response_class=EventSourceResponse)
async def events(
    run: OwnedRun,
    resources: Resources,
    after_offset: Annotated[int, Query(ge=-1, le=MAX_LAST_OFFSET)] = -1,
    last_event_id: Annotated[int | None, Header(ge=0, le=MAX_LAST_OFFSET)] = None,
) -> AsyncIterator[ServerSentEvent]:
    """Send events after the last received offset, starting at zero by default.

    On automatic reconnect, Last-Event-ID supersedes the original query.
    DBOS drains the stream at workflow termination. Disconnecting closes only
    this reader and leaves the queued workflow under the worker's control.
    """
    offset = (last_event_id if last_event_id is not None else after_offset) + 1
    stream = resources.client.read_stream_async(run.run_id, EVENT_STREAM, offset=offset)
    async with aclosing(stream):
        async for event in stream:
            yield ServerSentEvent(id=str(offset), event=event["kind"], data=event)
            offset += 1
