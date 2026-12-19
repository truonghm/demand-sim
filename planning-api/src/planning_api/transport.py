"""Shared HTTP models, resource scope and pagination."""

import base64
import json
from collections.abc import Iterator, Mapping
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field

from .storage import Document, Problem, Store, checked, connect, items, mapping
from .storage import Value as DocumentValue


class RequestModel(BaseModel):
    """Reject unrecognized request fields."""

    model_config = ConfigDict(extra="forbid")


class ResultFields(BaseModel):
    """The standard synchronous API response."""

    id: str
    status: str = "completed"
    warnings: list[Document] = Field(default_factory=list)
    open_items: list[Document] = Field(default_factory=list)


class Result(ResultFields):
    """The standard synchronous API response."""

    data: Document


def envelope(data: Mapping[str, DocumentValue], identity: str | None = None, *, status: str = "completed") -> Result:
    """Build a synchronous response."""
    diagnostics = mapping(data.get("diagnostics", {}))
    warnings = [
        dict(mapping(item)) if isinstance(item, Mapping) else {"message": item}
        for item in items(diagnostics.get("warnings", []))
    ]
    return Result(
        id=identity or str(uuid4()),
        data=dict(data),
        status=status,
        warnings=warnings,
        open_items=[dict(mapping(item)) for item in items(diagnostics.get("open_items", []))],
    )


def session(
    x_client_id: Annotated[str | None, Header()] = None,
    x_reviewer_id: Annotated[str | None, Header()] = None,
) -> Iterator[Store]:
    """Resolve the demo client and scope one transaction to its resources."""
    with connect() as connection:
        client = connection.execute(
            "SELECT id FROM client WHERE name = %s OR id::text = %s",
            (x_client_id, x_client_id),
        ).fetchone()
        if client is None:
            raise Problem(403, "unknown_client", "Select a known client.", "X-Client-Id")
        store = Store(connection, checked(client["id"], UUID))
        if x_reviewer_id:
            reviewer = connection.execute(
                "SELECT role FROM reviewer WHERE client_id = %s AND name = %s",
                (client["id"], x_reviewer_id),
            ).fetchone()
            if reviewer:
                store.reviewer_role = checked(reviewer["role"], str)
                store.reviewer_id = x_reviewer_id
        try:
            yield store
            connection.commit()
        except Exception:
            store.cleanup()
            raise


Scope = Annotated[Store, Depends(session, scope="function")]
router = APIRouter(prefix="/v1")


def cursor_offset(cursor: str | None, resource: str) -> int:
    """Decode a cursor that belongs to the requested resource."""
    if cursor is None:
        return 0
    try:
        identity, offset = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if identity != resource or not isinstance(offset, int) or offset < 0:
            raise ValueError
        return offset
    except (ValueError, TypeError) as error:
        raise Problem(422, "invalid_cursor", "The cursor does not belong to this view.", "cursor") from error


def cursor_for(resource: str, offset: int, total: int) -> str | None:
    """Encode the next page offset when more records exist."""
    if offset >= total:
        return None
    return base64.urlsafe_b64encode(json.dumps([resource, offset]).encode()).decode()
