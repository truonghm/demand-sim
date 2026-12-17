"""HTTP calls and pagination for the planning demo."""

import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

type Json = dict[str, Any]


class PlanningHttp:
    """Run-scoped caller for real planning services."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client
        self.namespace = f"demo-{uuid4().hex}"
        self.technical = os.getenv("PLANNING_TECHNICAL_REVIEWER_ID", "technical")
        self.planner = os.getenv("PLANNING_PLANNER_REVIEWER_ID", "planner")

    def request(self, method: str, path: str, *, status: int = 200, **kwargs: Any) -> Json:
        """Send a request and return the JSON response at the expected status."""
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.RequestError as error:
            raise AssertionError(f"{method} {path} could not reach the planning API: {error}") from None
        assert response.status_code == status, (
            f"{method} {path}: expected HTTP {status}, got {response.status_code}: {response.text[:1500]}"
        )
        return response.json()

    def post(self, path: str, body: Json, *, status: int = 200) -> Json:
        """Submit a JSON operation with a synchronous result envelope."""
        return self.request("POST", path, json=body, status=status)["data"]

    def pages(self, path: str, **filters: Any) -> Iterator[Json]:
        """Yield all rows or issues using the server's opaque cursors."""
        cursor = None
        seen = set()
        while True:
            params = dict(filters, limit=500)
            if cursor is not None:
                params["cursor"] = cursor
            page = self.request("GET", path, params=params)["data"]
            yield from page["rows"]
            cursor = page["next_cursor"]
            if cursor is None:
                return
            assert cursor not in seen, f"{path} repeated pagination cursor {cursor!r}"
            seen.add(cursor)

    def rows(self, version_id: str, **filters: Any) -> Iterator[Json]:
        """Yield business rows from an immutable version."""
        return self.pages(f"/v1/versions/{version_id}/rows", **filters)

    def import_table(self, path: Path, table: str, label: str) -> Json:
        """Upload the original file and register its raw dataset version."""
        with path.open("rb") as source:
            imported = self.request("POST", "/v1/imports", status=201, files={"file": (path.name, source, "text/csv")})
        return self.post(
            "/v1/datasets",
            {
                "name": f"{self.namespace}-{label}-{table}-raw",
                "table_name": table,
                "import_id": imported["id"],
                "part": imported["data"]["parts"][0]["name"],
                "read_settings": {},
            },
            status=201,
        )

    def current(self, dataset_id: str) -> str:
        """Read the published head of a dataset."""
        return self.request("GET", f"/v1/datasets/{dataset_id}/versions")["data"]["current_version_id"]

    def approve(self, preview: Json, scope: str, reviewer: str, notes: str) -> None:
        """Record a scoped approval for the exact preview hash."""
        self.request(
            "POST",
            f"/v1/changes/{preview['preview_id']}/decisions",
            status=201,
            headers={"X-Reviewer-Id": reviewer},
            json={"decision": "approve", "scope": scope, "notes": notes, "preview_hash": preview["preview_hash"]},
        )

    def apply(self, preview: Json, parent: str | None, *, status: int = 201) -> Json:
        """Submit a preview against its pinned parent."""
        response = self.request(
            "POST",
            f"/v1/changes/{preview['preview_id']}/apply",
            status=status,
            json={"preview_hash": preview["preview_hash"], "expected_parent_id": parent},
        )
        return response if status == 403 else response["data"]

    def job(self, path: str, inputs: Json, settings: Json) -> tuple[str, Json]:
        """Wait for a real worker and return the published result manifest."""
        submitted = self.request(
            "POST", path, status=202, json={"inputs": inputs, "settings": settings},
            headers={"Idempotency-Key": uuid4().hex},
        )
        job_id = submitted["job_id"]
        location = f"/v1/jobs/{job_id}"
        deadline = time.monotonic() + float(os.getenv("PLANNING_JOB_TIMEOUT_SECONDS", "600"))
        while True:
            state = self.request("GET", location)["data"]
            if state["status"] == "succeeded":
                break
            assert state["status"] in {"queued", "running"}, f"{path} job {job_id}: {state}"
            assert time.monotonic() < deadline, f"{path} job {job_id} timed out: {state}"
            time.sleep(0.5)
        manifest = self.request("GET", submitted["results_url"])["data"]
        return job_id, manifest
