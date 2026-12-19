"""HTTP entry point for the planning API."""

import json
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import date
from threading import Event, Thread
from typing import Annotated
from uuid import UUID, uuid4

import polars as pl
from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError
from starlette.exceptions import HTTPException

from . import data_routes as data_routes
from . import intake, jobs
from . import planning_routes as planning_routes
from .openapi_contract import install_examples
from .result_models import ImportResult, PageResult, VersionListResult, VersionResult
from .storage import (
    Document,
    Problem,
    Store,
    checked,
    close_connections,
    digest,
    items,
    json_document,
    mapping,
    migrate,
    required,
)
from .transport import RequestModel, Result, Scope, cursor_for, cursor_offset, envelope, router

LOG = logging.getLogger(__name__)


class DatasetRequest(RequestModel):
    """Create a raw version from an uploaded part."""

    name: str = Field(min_length=1)
    table_name: str = Field(min_length=1)
    import_id: UUID
    part: str
    read_settings: intake.ReadSettings = Field(default_factory=intake.ReadSettings)


class ImportPart(RequestModel):
    """Select the name and read settings of an uploaded part."""

    name: str
    read_settings: intake.ReadSettings = Field(default_factory=intake.ReadSettings)


class ImportPreview(RequestModel):
    """Inspect uploaded parts before publishing a dataset."""

    import_id: UUID
    parts: list[ImportPart] = Field(min_length=1)


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
    """Migrate and start the API."""
    migrate()
    stop = Event()
    dispatcher = Thread(target=jobs.dispatch_loop, args=(stop,), daemon=True)
    dispatcher.start()
    try:
        yield
    finally:
        stop.set()
        dispatcher.join(timeout=5)
        close_connections()


app = FastAPI(title="Supply Chain Planning API", version="1.0", lifespan=lifespan)


@app.exception_handler(Problem)
async def planning_error(request: Request, error: Problem) -> JSONResponse:
    """Return the public error envelope."""
    return JSONResponse(
        status_code=error.status,
        content={
            "code": error.code,
            "message": str(error),
            "field": error.field,
            "details": json.loads(json.dumps(error.details, default=str)),
            "retryable": error.status >= 500,
            "request_id": str(uuid4()),
        },
    )


@app.exception_handler(RequestValidationError)
async def request_error(request: Request, error: RequestValidationError) -> JSONResponse:
    """Report invalid request fields."""
    return await planning_error(request, Problem(422, "invalid_request", str(error)))


@app.exception_handler(HTTPException)
async def http_error(request: Request, error: HTTPException) -> JSONResponse:
    """Use the planning error envelope for router and transport errors."""
    code = {404: "not_found", 405: "method_not_allowed", 413: "upload_limit", 415: "unsupported_format"}
    return await planning_error(
        request, Problem(error.status_code, code.get(error.status_code, "http_error"), error.detail)
    )


@app.exception_handler(Exception)
async def unexpected_error(request: Request, error: Exception) -> JSONResponse:
    """Keep unexpected service details in server logs."""
    LOG.error("Planning request failed", exc_info=error)
    return await planning_error(request, Problem(500, "service_error", "The service could not complete this request."))


@router.post("/imports", status_code=201, response_model=ImportResult)
def upload(
    store: Scope,
    file: Annotated[UploadFile, File()],
    read_settings: Annotated[str, Form()] = "{}",
) -> Result:
    """Store original bytes and return the readable part manifest."""
    maximum = int(os.getenv("PLANNING_MAX_UPLOAD_BYTES", "40000000"))
    content = file.file.read(maximum + 1)
    if len(content) > maximum:
        raise Problem(413, "upload_limit", "The uploaded file exceeds the size limit.")
    try:
        settings = intake.ReadSettings.model_validate_json(read_settings)
    except ValidationError as error:
        raise Problem(422, "invalid_read_settings", str(error), "read_settings") from error
    if not content or not file.filename:
        raise Problem(422, "empty_file", "A named, nonempty file is required.")
    kind, names = intake.parts(file.filename, content)
    manifest = []
    for name in names:
        try:
            _, info = intake.read(content, kind, name, settings)
        except Problem as error:
            if error.code not in {"confirm_encoding", "empty_selection"}:
                raise
            info = {"warnings": [{"code": error.code, "message": str(error)}]}
        manifest.append({"name": name, **info})
    record: Document = {
        "original_name": file.filename,
        "sha256": digest(content),
        "format": kind,
        "parts": manifest,
        "read_settings": settings.model_dump(exclude_unset=True),
        "object_key": store.put_upload(content),
    }
    identity = store.create_record("import", record)
    return envelope({key: value for key, value in record.items() if key != "object_key"}, identity)


def read_part(store: Store, identity: str, part: str, settings: intake.ReadSettings) -> tuple[pl.DataFrame, Document]:
    """Read a part listed in an immutable import manifest."""
    source = store.record("import", identity)
    if not any(mapping(item)["name"] == part for item in items(source["parts"])):
        raise Problem(422, "unknown_part", "The part was not listed in the import manifest.", "part")
    merged = intake.ReadSettings.model_validate(
        {**mapping(source["read_settings"]), **settings.model_dump(exclude_unset=True)}
    )
    content = store.get_object(checked(source["object_key"], str))
    if digest(content) != source["sha256"]:
        raise Problem(500, "checksum_mismatch", "The uploaded file failed verification.")
    frame, info = intake.read(content, checked(source["format"], str), part, merged)
    return frame, {**info, "read_settings": merged.model_dump(mode="json")}


@router.post("/imports/preview")
def preview_import(body: ImportPreview, store: Scope) -> Result:
    """Sample selected parts and include source coordinates."""
    identity = str(body.import_id)
    return envelope(
        {
            "parts": [
                {"name": part.name, **read_part(store, identity, part.name, part.read_settings)[1]}
                for part in body.parts
            ]
        },
        identity,
    )


@router.post("/datasets", status_code=201, response_model=VersionResult)
def create_dataset(body: DatasetRequest, store: Scope) -> Result:
    """Publish an immutable raw dataset version."""
    identity = str(body.import_id)
    frame, info = read_part(store, identity, body.part, body.read_settings)
    result = store.publish(
        frame,
        body.table_name,
        "import",
        name=body.name,
        raw=True,
        settings=json_document(
            {
                "import_id": identity,
                "part": body.part,
                "read_settings": info["read_settings"],
                "headers": info["headers"],
            }
        ),
    )
    return envelope(result, result["dataset_id"])


@router.get("/datasets/{dataset_id}/versions", response_model=VersionListResult)
def versions(dataset_id: UUID, store: Scope, cursor: str | None = None, limit: int = Query(50, ge=1, le=500)) -> Result:
    """List committed versions, most recent first."""
    identity = str(dataset_id)
    offset = cursor_offset(cursor, identity)
    current = required(
        store.connection.execute(
            "SELECT current_version_id FROM dataset WHERE client_id = %s AND id = %s",
            (store.client_id, identity),
        ).fetchone()
    )
    rows = store.connection.execute(
        """SELECT id, parent_id, operation, row_count, created_at FROM dataset_version
           WHERE dataset_id = %s AND client_id = %s ORDER BY created_at DESC, id
           LIMIT %s OFFSET %s""",
        (identity, store.client_id, limit + 1, offset),
    ).fetchall()
    return envelope(
        {
            "current_version_id": current["current_version_id"],
            "versions": rows[:limit],
            "next_cursor": cursor_for(identity, offset + limit, offset + len(rows)),
        },
        identity,
    )


@router.get("/versions/{version_id}/rows", response_model=PageResult)
def version_rows(
    version_id: UUID,
    request: Request,
    store: Scope,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=500),
) -> Result:
    """Read a stable page, with exact filters and inclusive date bounds."""
    identity = str(version_id)
    frame = store.frame(identity)
    columns = frame.columns
    filters = {key: value for key, value in request.query_params.items() if key not in {"cursor", "limit"}}
    resource = f"{identity}:{json.dumps(filters, sort_keys=True)}"
    offset = cursor_offset(cursor, resource)
    for key, value in filters.items():
        column = "date" if key in {"start_date", "end_date"} else key
        if column not in columns:
            raise Problem(422, "unknown_filter", "The filter is absent from the stored schema.", key)
        field = pl.col(column)
        if key in {"start_date", "end_date"}:
            try:
                parsed = date.fromisoformat(value)
            except ValueError as error:
                raise Problem(422, "invalid_date", "Use an ISO 8601 date.", key) from error
            dates = (
                field.str.to_date("%Y-%m-%d", strict=False)
                if frame.schema[column] == pl.String
                else field.cast(pl.Date)
            )
            condition = dates >= parsed if key == "start_date" else dates <= parsed
        else:
            condition = field.cast(pl.String) == value
        frame = frame.filter(condition)
    rows = frame.slice(offset, limit).to_dicts()
    return envelope(
        {
            "rows": rows,
            "schema": {key: str(value) for key, value in frame.schema.items()},
            "next_cursor": cursor_for(resource, offset + limit, frame.height),
        },
        identity,
    )


@router.get("/health")
def health() -> Result:
    """Report that the API completed startup."""
    return envelope({"ready": True})


app.include_router(router)
install_examples(app)
