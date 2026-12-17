"""Client-scoped PostgreSQL metadata and immutable Parquet objects."""

import hashlib
import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import UUID, uuid4

import boto3
import polars as pl
import psycopg
from botocore.config import Config
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field

type Document = dict[str, Any]
type Connection = psycopg.Connection[Document]
LOG = logging.getLogger(__name__)
POOL_LOCK = Lock()
_pool: ConnectionPool[Connection] | None = None


class VersionManifest(BaseModel):
    """Versioned metadata for one immutable planning object."""

    model_config = ConfigDict(extra="forbid")
    schema_version: int = 1
    inputs: dict[str, UUID]
    settings: Document
    raw: bool
    profile_revision: Document | None = None
    keys: list[str] = Field(default_factory=list)


class Problem(Exception):
    """An operation failed a planning contract or state check."""

    def __init__(
        self, status: int, code: str, message: str, field: str | None = None, *, details: list[Document] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.field = field
        self.details = details or []


def digest(data: bytes) -> str:
    """Return the SHA-256 of an object."""
    return hashlib.sha256(data).hexdigest()


def fingerprint(document: Document) -> str:
    """Hash a manifest in canonical JSON order."""
    return digest(json.dumps(document, sort_keys=True, default=str, separators=(",", ":")).encode())


@contextmanager
def connect() -> Iterator[Connection]:
    """Open a database transaction on a pooled connection."""
    global _pool
    with POOL_LOCK:
        if _pool is None:
            url = os.getenv("PLANNING_DATABASE_URL", "postgresql://planning:planning@localhost:5432/planning")
            _pool = ConnectionPool(url, kwargs={"row_factory": dict_row}, min_size=0, max_size=12, open=True)
        pool = _pool
    with pool.connection() as connection:
        yield connection


def close_connections() -> None:
    """Close this process's idle database connections."""
    global _pool
    with POOL_LOCK:
        if _pool is not None:
            _pool.close()
            _pool = None


def migrate() -> None:
    """Apply packaged migrations with a database-wide migration lock."""
    from .quality import RULES
    from .schema import TABLES, schema_contract

    with connect() as connection:
        connection.execute("SELECT pg_advisory_xact_lock(38026988)")
        connection.execute("CREATE TABLE IF NOT EXISTS migration (name text PRIMARY KEY)")
        for file in sorted(Path(__file__).with_name("migrations").glob("*.sql")):
            if connection.execute("SELECT 1 FROM migration WHERE name = %s", (file.name,)).fetchone():
                continue
            connection.execute(file.read_text())
            connection.execute("INSERT INTO migration VALUES (%s)", (file.name,))
        clients = connection.execute("SELECT id FROM client").fetchall()
        for client in clients:
            for name in TABLES:
                connection.execute(
                    """INSERT INTO schema_definition(client_id, table_name, revision, definition)
                       VALUES (%s, %s, 1, %s) ON CONFLICT DO NOTHING""",
                    (client["id"], name, Jsonb(schema_contract(name))),
                )
            for code, (category, message) in RULES.items():
                connection.execute(
                    """INSERT INTO validation_rule(client_id, code, revision, definition)
                       VALUES (%s, %s, 1, %s) ON CONFLICT DO NOTHING""",
                    (client["id"], code, Jsonb({"code": code, "revision": 1, "category": category, "severity": "error",
                                               "message": message, "scope": "selected_versions", "parameters": {}})),
                )


def required(row: Document | None) -> Document:
    """Resolve a metadata row or raise a client-safe resource error."""
    if row is None:
        raise Problem(404, "not_found", "The resource does not exist for this client.")
    return row


def resource_uuid(identity: str) -> str:
    """Normalize resource IDs before querying PostgreSQL."""
    try:
        return str(UUID(identity))
    except ValueError as error:
        raise Problem(422, "invalid_resource_id", "Select a valid resource UUID.") from error


@lru_cache(maxsize=24)
def cached_frame(bucket: str, key: str, checksum: str) -> pl.DataFrame:
    """Read a verified immutable Parquet object once per process."""
    response = s3_client().get_object(Bucket=bucket, Key=key)
    with response["Body"] as body:
        data = body.read()
    if digest(data) != checksum:
        raise Problem(500, "checksum_mismatch", "The stored table did not pass its checksum.")
    return pl.read_parquet(BytesIO(data))


@lru_cache(maxsize=1)
def s3_client() -> Any:
    """Reuse connections to the configured Garage service."""
    return boto3.client(
        "s3",
        endpoint_url=os.getenv("PLANNING_S3_ENDPOINT", "http://localhost:3900"),
        region_name=os.getenv("PLANNING_S3_REGION", "garage"),
        aws_access_key_id=os.environ["PLANNING_S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["PLANNING_S3_SECRET_KEY"],
        config=Config(s3={"addressing_style": "path"}, request_checksum_calculation="when_required"),
    )


class Store:
    """Publish and retrieve data within one client and transaction."""

    def __init__(self, connection: Connection, client_id: UUID) -> None:
        self.connection = connection
        self.client_id = client_id
        self.new_objects: list[str] = []
        self.reviewer_role: str | None = None
        self.reviewer_id: str | None = None

    @property
    def bucket(self) -> str:
        """Return the configured planning bucket."""
        return os.getenv("PLANNING_S3_BUCKET", "planning")

    def s3(self) -> Any:
        """Return the process-local Garage client."""
        return s3_client()

    def get_object(self, key: str) -> bytes:
        """Read the complete immutable object and close its response body."""
        response = self.s3().get_object(Bucket=self.bucket, Key=key)
        with response["Body"] as body:
            return body.read()

    def put_upload(self, data: bytes) -> str:
        """Store original bytes once per client and content digest."""
        key = f"{self.client_id}/imports/{digest(data)}"
        self.connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
        existing = self.connection.execute(
            "SELECT 1 FROM record WHERE client_id = %s AND kind = 'import' AND document->>'object_key' = %s",
            (self.client_id, key),
        ).fetchone()
        if existing is None:
            self.s3().put_object(Bucket=self.bucket, Key=key, Body=data)
            self.new_objects.append(key)
        return key

    def cleanup(self) -> None:
        """Remove unreferenced objects before releasing transaction locks."""
        for key in self.new_objects:
            try:
                with connect() as connection:
                    reference = connection.execute(
                        """SELECT 1 FROM dataset_version WHERE object_key = %s
                           UNION ALL SELECT 1 FROM record WHERE document->>'object_key' = %s
                           LIMIT 1""", (key, key),
                    ).fetchone()
                if reference is None:
                    self.s3().delete_object(Bucket=self.bucket, Key=key)
            except Exception:
                LOG.exception("Could not determine whether a failed publication can be cleaned up")

    def create_record(self, kind: str, document: Document) -> str:
        """Save a scoped operation record with a generated ID."""
        identity = str(uuid4())
        self.connection.execute(
            "INSERT INTO record(id, client_id, kind, document) VALUES (%s, %s, %s, %s)",
            (identity, self.client_id, kind, Jsonb({"schema_version": 1, **document})),
        )
        return identity

    def record(self, kind: str, identity: str, *, lock: bool = False) -> Document:
        """Read a scoped record and optionally lock it for a decision."""
        suffix = " FOR UPDATE" if lock else ""
        row = self.connection.execute(
            "SELECT document FROM record WHERE id = %s AND client_id = %s AND kind = %s" + suffix,
            (resource_uuid(identity), self.client_id, kind),
        ).fetchone()
        return required(row)["document"]

    def update_record(self, kind: str, identity: str, document: Document) -> None:
        """Update mutable state for a locked operation record."""
        self.connection.execute(
            "UPDATE record SET document = %s WHERE id = %s AND client_id = %s AND kind = %s",
            (Jsonb(document), identity, self.client_id, kind),
        )

    def version(self, identity: str) -> Document:
        """Resolve committed metadata for a selected table version."""
        return required(self.connection.execute(
            """SELECT version.*, dataset.table_name FROM dataset_version AS version
               JOIN dataset ON dataset.id = version.dataset_id
               WHERE version.id = %s AND version.client_id = %s""",
            (resource_uuid(identity), self.client_id),
        ).fetchone())

    def frame(self, identity: str) -> pl.DataFrame:
        """Read and verify an immutable table by its version ID."""
        version = self.version(identity)
        return cached_frame(self.bucket, version["object_key"], version["sha256"]).clone()

    def frames(self, inputs: dict[str, str]) -> dict[str, pl.DataFrame]:
        """Resolve selected role names to their pinned frames."""
        return {role: self.frame(identity) for role, identity in inputs.items()}

    def write_frame(self, frame: pl.DataFrame, key: str) -> tuple[str, Document]:
        """Upload and verify a new Parquet object before metadata publication."""
        sink = BytesIO()
        frame.write_parquet(sink)
        data = sink.getvalue()
        checksum = digest(data)
        self.s3().put_object(Bucket=self.bucket, Key=key, Body=data)
        self.new_objects.append(key)
        verified = self.get_object(key)
        if digest(verified) != checksum or pl.read_parquet_schema(BytesIO(verified)) != frame.schema:
            raise Problem(500, "publication_failed", "The uploaded table failed verification.")
        return checksum, {column: str(dtype) for column, dtype in frame.schema.items()}

    def publish(
        self,
        frame: pl.DataFrame,
        table: str,
        operation: str,
        *,
        name: str | None = None,
        parent: str | None = None,
        inputs: dict[str, str] | None = None,
        settings: Document | None = None,
        raw: bool = False,
        keys: list[str] | None = None,
    ) -> Document:
        """Upload, verify and atomically advance a scoped table version."""
        if keys and all(name in frame.columns for name in keys):
            frame = frame.sort(keys, maintain_order=True)
        identity = str(uuid4())
        if parent:
            dataset_id = str(self.version(parent)["dataset_id"])
            dataset = required(self.connection.execute(
                "SELECT current_version_id FROM dataset WHERE id = %s AND client_id = %s FOR UPDATE",
                (dataset_id, self.client_id),
            ).fetchone())
            if str(dataset["current_version_id"]) != parent:
                raise Problem(409, "stale_parent", "The current version has advanced.")
        else:
            dataset_id = str(uuid4())
            self.connection.execute(
                "INSERT INTO dataset(id, client_id, name, table_name) VALUES (%s, %s, %s, %s)",
                (dataset_id, self.client_id, name or table, table),
            )
        key = f"{self.client_id}/tables/{identity}.parquet"
        checksum, columns = self.write_frame(frame, key)
        resolved_settings = settings or {}
        profile = resolved_settings.get("mapping", {}).get("profile") or resolved_settings.get("profile")
        manifest = VersionManifest(inputs=inputs or {}, settings=resolved_settings, raw=raw,
                                   profile_revision=profile, keys=keys or []).model_dump(mode="json")
        schema_reference = None if raw else self.connection.execute(
            """SELECT id FROM schema_definition WHERE client_id = %s AND table_name = %s
               ORDER BY revision DESC LIMIT 1""", (self.client_id, table),
        ).fetchone()
        self.connection.execute(
            """
            INSERT INTO dataset_version
              (id, client_id, dataset_id, parent_id, object_key, sha256, row_count, column_types, operation, manifest,
               schema_definition_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (identity, self.client_id, dataset_id, parent, key, checksum, frame.height, Jsonb(columns),
             operation, Jsonb(manifest), schema_reference["id"] if schema_reference else None),
        )
        for role, source in manifest["inputs"].items():
            self.connection.execute(
                "INSERT INTO version_source(version_id, role, source_version_id) VALUES (%s, %s, %s)",
                (identity, role, source),
            )
        self.connection.execute("UPDATE dataset SET current_version_id = %s WHERE id = %s", (identity, dataset_id))
        return {"dataset_id": dataset_id, "version_id": identity, "row_count": frame.height, "schema": columns}
