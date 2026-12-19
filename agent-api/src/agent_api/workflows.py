"""Connect the Agent API to the worker's queue and durable event streams."""

from asyncio import to_thread
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from dbos import DBOS, DBOSClient
from pydantic_ai import DeferredToolResults

from .storage import Run, Store

QUEUE_NAME = "agent-runs"
WORKFLOW_NAME = "run_agent"
EVENT_STREAM = "events"


@asynccontextmanager
async def open_client(database_url: str) -> AsyncIterator[DBOSClient]:
    """Prepare the system schema before Compose starts the worker."""
    # DBOSClient connects to an existing schema and never runs migrations.
    await to_thread(DBOS.migrate, database_url)
    client = await to_thread(
        DBOSClient, system_database_url=database_url, application_name="demand-agent", use_listen_notify=True
    )
    try:
        yield client
    finally:
        await to_thread(client.destroy)


async def enqueue(client: DBOSClient, store: Store, run: Run) -> None:
    """Submit a saved run and confirm it after DBOS accepts it.

    A retry after an interrupted confirmation attaches to the same workflow.
    """
    if run.status != "queued" or run.submitted:
        return
    deferred_tool_results = None
    if run.tool_call_id is not None:
        deferred_tool_results = DeferredToolResults(approvals={run.tool_call_id: run.decision == "approve"})
    await client.enqueue_async(
        {"queue_name": QUEUE_NAME, "workflow_name": WORKFLOW_NAME, "workflow_id": run.run_id},
        run.conversation_id,
        run.message,
        deferred_tool_results=deferred_tool_results,
    )
    await store.mark_submitted(run.run_id)
