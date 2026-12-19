"""Durable job claims, transactional dispatch and result publication."""

import json
import logging
import os
from importlib.metadata import version
from threading import Event, Thread
from uuid import UUID, uuid4

from botocore.exceptions import BotoCoreError, ClientError
from psycopg import OperationalError
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict
from redis import Redis
from rq import Queue
from rq.exceptions import DuplicateJobError

from .storage import Document, Problem, Store, checked, connect, fingerprint, mapping, required

LOG = logging.getLogger(__name__)
TIMEOUT = int(os.getenv("PLANNING_WORKER_TIMEOUT", "900"))
HEARTBEAT = min(10, max(1, TIMEOUT // 5))


class JobManifest(BaseModel):
    """Versioned calculation inputs, settings and dependency revisions."""

    model_config = ConfigDict(extra="forbid")
    schema_version: int = 1
    inputs: dict[str, UUID]
    checksums: dict[str, str]
    settings: Document
    package_versions: dict[str, str]


def redis_connection() -> Redis:
    """Connect to the job transport."""
    return Redis.from_url(
        os.getenv("PLANNING_REDIS_URL", "redis://localhost:6379/0"), socket_connect_timeout=3, socket_timeout=15
    )


def submit(store: Store, kind: str, inputs: dict[str, str], settings: Document, key: str | None) -> Document:
    """Persist pinned versions and the outbox entry in one transaction."""
    versions = {role: store.version(identity)["sha256"] for role, identity in inputs.items()}
    request = JobManifest(
        inputs=inputs,
        checksums=versions,
        settings=settings,
        package_versions={
            package: version(package)
            for package in (
                "forecasting",
                "simulation",
                "planning-api",
                "statsforecast",
                "polars",
            )
        },
    ).model_dump(mode="json")
    checksum = fingerprint(request)
    identity = str(uuid4())
    row = store.connection.execute(
        """INSERT INTO job(id, client_id, kind, idempotency_key, request_hash, request)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (client_id, kind, idempotency_key) DO NOTHING RETURNING id, status""",
        (identity, store.client_id, kind, key, checksum, Jsonb(request)),
    ).fetchone()
    if row is None:
        row = required(
            store.connection.execute(
                "SELECT id, status, request_hash FROM job WHERE client_id = %s AND kind = %s AND idempotency_key = %s",
                (store.client_id, kind, key),
            ).fetchone()
        )
        if row["request_hash"] != checksum:
            raise Problem(
                409, "idempotency_conflict", "The idempotency key already identifies different inputs or settings."
            )
        identity = str(row["id"])
    else:
        store.connection.execute("INSERT INTO outbox(job_id) VALUES (%s)", (identity,))
    location = f"/v1/jobs/{identity}"
    return {"job_id": identity, "status": row["status"], "results_url": f"{location}/results"}


def job_for_client(store: Store, identity: str) -> Document:
    """Read the persisted status for a client job."""
    return required(
        store.connection.execute(
            "SELECT * FROM job WHERE id = %s AND client_id = %s",
            (identity, store.client_id),
        ).fetchone()
    )


def _dispatch() -> None:
    redis = redis_connection()
    try:
        with connect() as connection:
            connection.execute(
                """
                WITH requeued AS (
                    UPDATE job SET status = 'queued', error = '{"code":"abandoned","retryable":true}'
                    WHERE status = 'running' AND attempt < 2
                      AND (heartbeat_at < now() - make_interval(secs => %s)
                           OR started_at < now() - make_interval(secs => %s))
                    RETURNING id
                )
                UPDATE outbox SET dispatched_at = NULL WHERE job_id IN (SELECT id FROM requeued)
                """,
                (HEARTBEAT * 4, TIMEOUT + HEARTBEAT),
            )
            connection.execute(
                """
                UPDATE job SET status = 'failed', finished_at = now(),
                    error = '{"code":"timeout","message":"The worker stopped responding.","retryable":false}'
                WHERE status = 'running' AND attempt >= 2
                  AND (heartbeat_at < now() - make_interval(secs => %s)
                       OR started_at < now() - make_interval(secs => %s))
                """,
                (HEARTBEAT * 4, TIMEOUT + HEARTBEAT),
            )
            entries = connection.execute(
                """SELECT job.id, job.kind, job.attempt, outbox.dispatched_at FROM outbox
                   JOIN job ON outbox.job_id = job.id WHERE job.status = 'queued'
                   AND (outbox.dispatched_at IS NULL OR outbox.dispatched_at < now() - interval '30 seconds')
                   ORDER BY job.created_at LIMIT 50 FOR UPDATE OF outbox SKIP LOCKED""",
            ).fetchall()
            for entry in entries:
                queue_name = "simulation" if entry["kind"] == "simulation" else "forecast"
                job_id = str(entry["id"])
                attempt = checked(entry["attempt"], int) + 1
                delivery = f"{job_id}-{attempt}"
                try:
                    Queue(queue_name, connection=redis).enqueue_call(
                        "planning_api.workers.run_job",
                        args=(job_id, attempt),
                        job_id=delivery,
                        timeout=TIMEOUT,
                        unique=True,
                        result_ttl=30,
                        failure_ttl=30,
                    )
                except DuplicateJobError:
                    pass
                connection.execute("UPDATE outbox SET dispatched_at = now() WHERE job_id = %s", (job_id,))
    finally:
        redis.close()


def dispatch_loop(stop: Event) -> None:
    """Deliver committed jobs and recover lost Redis deliveries."""
    while not stop.is_set():
        try:
            _dispatch()
        except Exception:
            LOG.exception("Job dispatch failed")
        stop.wait(1)


def _heartbeat(identity: str, attempt: int, stop: Event) -> None:
    while not stop.wait(HEARTBEAT):
        try:
            with connect() as connection:
                connection.execute(
                    "UPDATE job SET heartbeat_at = now() WHERE id = %s AND attempt = %s AND status = 'running'",
                    (identity, attempt),
                )
        except OperationalError:
            LOG.exception("Worker heartbeat database unavailable")


def _failure(identity: str, attempt: int, error: Exception, kind: str) -> None:
    retryable = isinstance(error, OperationalError | BotoCoreError) or (
        isinstance(error, ClientError) and error.response["ResponseMetadata"]["HTTPStatusCode"] >= 500
    )
    detail = {
        "code": error.code if isinstance(error, Problem) else "calculation_failed",
        "message": str(error),
        "retryable": retryable,
        "affected_table": (
            error.field
            if isinstance(error, Problem) and error.field
            else "daily_demand"
            if kind == "simulation"
            else "history"
        ),
        "details": error.details if isinstance(error, Problem) else [],
    }
    status = "queued" if retryable and attempt < 2 else "failed"
    with connect() as connection:
        changed = connection.execute(
            """UPDATE job SET status = %s, error = %s, finished_at = CASE WHEN %s = 'failed' THEN now() END
               WHERE id = %s AND attempt = %s AND status = 'running' RETURNING id""",
            (status, Jsonb(json.loads(json.dumps(detail, default=str))), status, identity, attempt),
        ).fetchone()
        if changed and status == "queued":
            connection.execute("UPDATE outbox SET dispatched_at = NULL WHERE job_id = %s", (identity,))


def run_claimed(identity: str, attempt: int) -> None:
    """Claim a job once and atomically publish named results for the current attempt."""
    from .compute import calculate, publish_result

    with connect() as connection:
        job = connection.execute(
            """UPDATE job SET status = 'running', attempt = %s, started_at = now(), heartbeat_at = now(), error = NULL
               WHERE id = %s AND status = 'queued' AND attempt = %s RETURNING client_id, kind, request""",
            (attempt, identity, attempt - 1),
        ).fetchone()
    if job is None:
        return
    stop = Event()
    heartbeat = Thread(target=_heartbeat, args=(identity, attempt, stop), daemon=True)
    heartbeat.start()
    try:
        request = JobManifest.model_validate(job["request"])
        kind = checked(job["kind"], str)
        installed = {package: version(package) for package in request.package_versions}
        if installed != request.package_versions:
            raise Problem(
                409,
                "package_revision_changed",
                "The worker package versions differ from the pinned submission.",
                kind,
                details=[{"pinned": request.package_versions, "installed": installed}],
            )
        client_id = checked(job["client_id"], UUID)
        with connect() as connection:
            store = Store(connection, client_id)
            inputs = {role: str(version_id) for role, version_id in request.inputs.items()}
            for role, version_id in inputs.items():
                if store.version(version_id)["sha256"] != request.checksums[role]:
                    raise Problem(409, "changed_input", "A pinned input checksum changed.", role)
            frames = store.frames(inputs)
        result = calculate(kind, frames, request.settings)
        with connect() as connection:
            store = Store(connection, client_id)
            try:
                manifest = publish_result(store, identity, kind, result, inputs, request.settings)
                manifest["package_versions"] = request.package_versions
                for table, output in mapping(manifest["tables"]).items():
                    connection.execute(
                        """INSERT INTO job_result(client_id, job_id, table_name, version_id, diagnostics)
                           VALUES (%s, %s, %s, %s, %s)""",
                        (client_id, identity, table, mapping(output)["version_id"], Jsonb(manifest["diagnostics"])),
                    )
                updated = connection.execute(
                    """UPDATE job SET status = 'succeeded', result = %s, finished_at = now()
                       WHERE id = %s AND attempt = %s AND status = 'running' RETURNING id""",
                    (Jsonb(manifest), identity, attempt),
                ).fetchone()
                if updated is None:
                    raise Problem(409, "stale_attempt", "The job no longer accepts results from this attempt.")
                connection.commit()
            except Exception:
                store.cleanup()
                raise
    except Exception as error:
        LOG.exception("Planning job %s, attempt %s failed", identity, attempt)
        _failure(identity, attempt, error, checked(job["kind"], str))
    finally:
        stop.set()
        heartbeat.join()
