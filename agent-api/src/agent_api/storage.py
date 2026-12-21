"""PostgreSQL storage for the Agent API and its DBOS worker."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

import asyncpg
import httpx
from pydantic_ai import AgentRunResult, Conversation, DeferredToolRequests
from pydantic_ai_harness.conversation_store import PostgresConversationStore

type Decision = Literal["approve", "reject"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_conversations (
    conversation_id text PRIMARY KEY,
    client_id text NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id text PRIMARY KEY,
    conversation_id text NOT NULL REFERENCES agent_conversations,
    request_id text NOT NULL,
    message text,
    tool_call_id text,
    decision text CHECK (decision IN ('approve', 'reject')),
    submitted boolean NOT NULL DEFAULT false,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'succeeded', 'awaiting_approval', 'cancelled', 'failed')),
    output text,
    UNIQUE (conversation_id, request_id),
    CHECK ((message IS NOT NULL AND tool_call_id IS NULL AND decision IS NULL)
        OR (message IS NULL AND tool_call_id IS NOT NULL AND decision IS NOT NULL)),
    CHECK ((status = 'succeeded') = (output IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_one_active_run
    ON agent_runs (conversation_id) WHERE status IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS agent_pending_approvals (
    run_id text PRIMARY KEY REFERENCES agent_runs,
    tool_call_id text NOT NULL,
    arguments jsonb NOT NULL
);
"""


class NotFound(Exception):
    """The requested resource does not exist for this client."""


class Conflict(Exception):
    """The request conflicts with a prior submission or the current conversation state."""


@dataclass(frozen=True)
class Run:
    """Stored input, queue acknowledgment and public outcome of one workflow."""

    run_id: str
    conversation_id: str
    message: str | None
    status: str
    output: str | None
    submitted: bool
    tool_call_id: str | None
    decision: Decision | None


_RUN_FIELDS = "run_id, conversation_id, message, status, output, submitted, tool_call_id, decision"


@dataclass(frozen=True)
class HistoryEntry:
    """One client-visible submission, including decisions and interrupted runs."""

    run_id: str
    conversation_id: str
    message: str | None
    status: str
    output: str | None
    tool_call_id: str | None
    decision: Decision | None


@dataclass(frozen=True)
class PendingApproval:
    """The action and evidence awaiting a human decision."""

    run_id: str
    tool_call_id: str
    arguments: dict[str, object]


async def record_review(client_id: str, reviewer: str | None, args: dict, decision: Decision, request_id: str) -> None:
    """Submit only the saved preview and scope, retaining the pending call if the backend refuses."""
    if not reviewer:
        raise Conflict("A planning decision requires X-Reviewer-Id.")
    async with httpx.AsyncClient(
        base_url=os.environ["PLANNING_API_URL"],
        headers={"X-Client-Id": client_id, "X-Reviewer-Id": reviewer},
        trust_env=False,
    ) as client:
        try:
            response = await client.post(
                f"/v1/changes/{args['preview_id']}/decisions",
                json={"scope": args["scope"], "preview_hash": args["preview_hash"],
                      "decision": decision, "notes": f"Agent review {request_id}"},
            )
        except httpx.RequestError as error:
            raise Conflict("Review status unknown. Check the planning backend before retrying.") from error
        if response.is_error:
            raise Conflict(f"Planning review failed ({response.status_code}). Check the reviewer and preview.")


@asynccontextmanager
async def open_store(database_url: str) -> AsyncIterator[Store]:
    """Initialize the application tables before the API accepts requests or the worker starts."""
    async with asyncpg.create_pool(database_url, min_size=1) as pool:
        async with pool.acquire() as connection, connection.transaction():
            # Concurrent API startups must not race to create the same PostgreSQL types.
            await connection.execute("SELECT pg_advisory_xact_lock(hashtext('agent_runs'))")
            await connection.execute(_SCHEMA)
        yield Store(pool)


class Store:
    """Reserve runs under a conversation lock and expose committed state to the API."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    async def create_conversation(self, client_id: str) -> str:
        """Allocate a client-owned conversation before its first message."""
        conversation_id = str(uuid4())
        await self.pool.execute(
            "INSERT INTO agent_conversations (conversation_id, client_id) VALUES ($1, $2)",
            conversation_id, client_id,
        )
        return conversation_id

    async def get_run(self, client_id: str, run_id: str) -> Run:
        """Read a run independently of its DBOS stream."""
        row = await self.pool.fetchrow(
            f"""SELECT {_RUN_FIELDS} FROM agent_runs JOIN agent_conversations USING (conversation_id)
                WHERE client_id = $1 AND run_id = $2""",
            client_id, run_id,
        )
        if row is None:
            raise NotFound("Run not found")
        return Run(**row)

    async def history(self, client_id: str, conversation_id: str | None) -> list[HistoryEntry]:
        """Read owned runs for display without loading the model's private history.

        The conversation list only needs title excerpts and run identifiers.
        An owned conversation can be empty before its first submission.
        """
        rows = await self.pool.fetch(
            """SELECT run_id, conversation_id, status, tool_call_id, decision,
                      CASE WHEN $2::text IS NULL THEN left(message, 120) ELSE message END AS message,
                      CASE WHEN $2 IS NOT NULL THEN output END AS output
               FROM agent_conversations LEFT JOIN agent_runs USING (conversation_id)
               WHERE client_id = $1 AND ($2 IS NULL OR conversation_id = $2)""",
            client_id, conversation_id,
        )
        if conversation_id is not None and not rows:
            raise NotFound("Conversation not found")
        return [HistoryEntry(**row) for row in rows if row["run_id"] is not None]

    async def pending_approval(self, client_id: str, conversation_id: str) -> PendingApproval:
        """Read the original tool call and arguments until a decision consumes them."""
        row = await self.pool.fetchrow(
            """SELECT run_id, p.tool_call_id, p.arguments FROM agent_pending_approvals p
               JOIN agent_runs USING (run_id) JOIN agent_conversations USING (conversation_id)
               WHERE client_id = $1 AND conversation_id = $2""",
            client_id, conversation_id,
        )
        if row is None:
            raise NotFound("No pending approval")
        return PendingApproval(row["run_id"], row["tool_call_id"], json.loads(row["arguments"]))

    async def submit(self, client_id: str, conversation_id: str, request_id: str, message: str) -> Run:
        """Reserve a new message or return the run for a repeated request."""
        return await self._reserve(client_id, conversation_id, request_id, message, None, None)

    async def decide(
        self, client_id: str, conversation_id: str, request_id: str, tool_call_id: str, decision: Decision,
        reviewer: str | None = None,
    ) -> Run:
        """Consume the pending approval and reserve its continuation in one transaction."""
        return await self._reserve(client_id, conversation_id, request_id, None, tool_call_id, decision, reviewer)

    async def _reserve(
        self,
        client_id: str,
        conversation_id: str,
        request_id: str,
        message: str | None,
        tool_call_id: str | None,
        decision: Decision | None,
        reviewer: str | None = None,
    ) -> Run:
        """Serialize submissions and check request identity before checking current state."""
        async with self.pool.acquire() as connection, connection.transaction():
            owner = await connection.fetchval(
                """SELECT client_id FROM agent_conversations
                   WHERE client_id = $1 AND conversation_id = $2 FOR UPDATE""",
                client_id, conversation_id,
            )
            if owner is None:
                raise NotFound("Conversation not found")
            existing = await connection.fetchrow(
                f"SELECT {_RUN_FIELDS} FROM agent_runs WHERE conversation_id = $1 AND request_id = $2",
                conversation_id, request_id,
            )
            if existing is not None:
                run = Run(**existing)
                if (run.message, run.tool_call_id, run.decision) != (message, tool_call_id, decision):
                    raise Conflict("The request ID was used for different input")
                return run
            if await connection.fetchval(
                "SELECT 1 FROM agent_runs WHERE conversation_id = $1 AND status IN ('queued', 'running')",
                conversation_id,
            ):
                raise Conflict("This conversation has an active run")
            pending = await connection.fetchrow(
                """SELECT run_id, p.tool_call_id, p.arguments FROM agent_pending_approvals p
                   JOIN agent_runs USING (run_id) WHERE conversation_id = $1""",
                conversation_id,
            )
            if pending is None:
                if tool_call_id is not None:
                    raise Conflict("No approval is pending")
            else:
                if pending["tool_call_id"] != tool_call_id:
                    raise Conflict("A decision for the pending tool call is required")
                args = json.loads(pending["arguments"])
                if "preview_id" in args and decision is not None:
                    await record_review(client_id, reviewer, args, decision, request_id)
                await connection.execute("DELETE FROM agent_pending_approvals WHERE run_id = $1", pending["run_id"])
            row = await connection.fetchrow(
                f"""INSERT INTO agent_runs (run_id, conversation_id, request_id, message, tool_call_id, decision)
                    VALUES ($1, $2, $3, $4, $5, $6) RETURNING {_RUN_FIELDS}""",
                str(uuid4()), conversation_id, request_id, message, tool_call_id, decision,
            )
            return Run(**row)

    async def queued_runs(self) -> list[Run]:
        """Return unconfirmed submissions for restart with their original workflow IDs."""
        rows = await self.pool.fetch(f"SELECT {_RUN_FIELDS} FROM agent_runs WHERE status = 'queued' AND NOT submitted")
        return [Run(**row) for row in rows]

    async def mark_submitted(self, run_id: str) -> None:
        """Acknowledge enqueue without overwriting a worker's later status."""
        await self.pool.execute("UPDATE agent_runs SET submitted = true WHERE run_id = $1", run_id)

    async def cancel_run(self, run_id: str) -> bool:
        """Claim cancellation before DBOS stops the worker, unless a save already won."""
        return await self.pool.fetchval(
            """UPDATE agent_runs SET status = 'cancelled'
               WHERE run_id = $1 AND status IN ('queued', 'running') RETURNING true""",
            run_id,
        ) is True


@asynccontextmanager
async def _worker_transaction(database_url: str) -> AsyncIterator[asyncpg.Connection]:
    """Keep the connection local to a DBOS step and release it before the next step."""
    connection = await asyncpg.connect(database_url)
    try:
        async with connection.transaction():
            yield connection
    finally:
        await connection.close()


async def fail_run(database_url: str, run_id: str) -> None:
    """Release the conversation after a permanent error without changing its history."""
    async with _worker_transaction(database_url) as connection:
        await connection.execute(
            """UPDATE agent_runs SET status = 'failed'
               WHERE run_id = $1 AND status IN ('queued', 'running')""",
            run_id,
        )


async def load_run(database_url: str, run_id: str, conversation_id: str) -> tuple[Run, Conversation]:
    """Mark an active run as running and load its committed input and history for DBOS replay."""
    async with _worker_transaction(database_url) as connection:
        row = await connection.fetchrow(
            f"""UPDATE agent_runs SET status = 'running', submitted = true
                WHERE run_id = $1 AND conversation_id = $2 AND status IN ('queued', 'running')
                RETURNING {_RUN_FIELDS}""",
            run_id, conversation_id,
        )
        if row is None:
            raise Conflict("The workflow has no active run in this conversation")
        client_id = await connection.fetchval(
            "SELECT client_id FROM agent_conversations WHERE conversation_id = $1", conversation_id
        )
        history = PostgresConversationStore(connection=connection, table="agent")
        conversation = await history.load(conversation_id, scope=client_id)
        return Run(**row), conversation or Conversation(conversation_id=conversation_id)


async def save_run(
    database_url: str, previous: Conversation, result: AgentRunResult[str | DeferredToolRequests]
) -> None:
    """Commit history, pending action and run outcome together, once per workflow.

    The worker passes message_history and conversation_id separately to the agent.
    Carry the loaded revision and prior usage into the new conversation before saving.
    """
    conversation = result.conversation
    if conversation.conversation_id != previous.conversation_id:
        raise Conflict("The result belongs to a different conversation")
    conversation.revision = previous.revision
    conversation.usage = previous.usage + conversation.usage
    output = result.output
    async with _worker_transaction(database_url) as connection:
        client_id = await connection.fetchval(
            """UPDATE agent_runs r SET status = $3, output = $4
               FROM agent_conversations c
               WHERE r.run_id = $1 AND r.conversation_id = $2 AND r.status = 'running'
                 AND c.conversation_id = r.conversation_id
               RETURNING c.client_id""",
            result.run_id, conversation.conversation_id,
            "succeeded" if isinstance(output, str) else "awaiting_approval",
            output if isinstance(output, str) else None,
        )
        if client_id is None:
            # DBOS can replay this step after commit, or cancellation can win the run lock.
            return
        history = PostgresConversationStore(connection=connection, table="agent")
        await history.save(conversation, scope=client_id)
        if isinstance(output, DeferredToolRequests):
            call, = output.approvals
            arguments = output.metadata[call.tool_call_id] if call.tool_name == "request_review" else call.args_as_dict()
            await connection.execute(
                """INSERT INTO agent_pending_approvals (run_id, tool_call_id, arguments)
                   VALUES ($1, $2, $3)""",
                result.run_id, call.tool_call_id, json.dumps(arguments),
            )
