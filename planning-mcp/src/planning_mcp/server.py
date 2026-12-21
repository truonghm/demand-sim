"""Planning tools for the synthetic demo."""

import os
from collections.abc import Iterator
from decimal import Decimal
from typing import TypedDict
from uuid import UUID

import httpx
import httpx2
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

PAGE_SIZE = 50

server = FastMCP("Planning", mask_error_details=True)


class Inspection(TypedDict):
    """One page of matching rows and its continuation cursor."""

    rows: list[dict[str, object]]
    next_cursor: str | None


@server.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
async def inspect_client_data(version_id: UUID, product_id: str, cursor: str | None = None) -> Inspection:
    """Read up to 50 rows for a product. Continue with the same version and product until next_cursor is null.

    Args:
        version_id: The planning API dataset version ID.
        product_id: The product identifier to match.
        cursor: Omit initially, then pass next_cursor.
    """
    params: dict[str, str | int] = {"product_id": product_id, "limit": PAGE_SIZE}
    if cursor is not None:
        params["cursor"] = cursor
    async with httpx.AsyncClient(
        base_url=os.getenv("PLANNING_API_URL", "http://127.0.0.1:8000"),
        headers={"X-Client-Id": os.getenv("PLANNING_CLIENT_ID", "demo")},
        timeout=10.0,
        trust_env=False,
    ) as client:
        try:
            response = await client.get(f"/v1/versions/{version_id}/rows", params=params)
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise ToolError(f"Planning API returned HTTP {error.response.status_code}.") from error
        except httpx.RequestError as error:
            raise ToolError("Could not reach the planning API.") from error

    try:
        data = response.json()["data"]
        rows = data["rows"]
        next_cursor = data["next_cursor"]
    except (KeyError, TypeError, ValueError) as error:
        raise ToolError("Planning API returned an invalid rows response.") from error
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ToolError("Planning API returned an invalid rows response.")
    if next_cursor is not None and not isinstance(next_cursor, str):
        raise ToolError("Planning API returned an invalid rows response.")
    return {"rows": rows, "next_cursor": next_cursor}


@server.tool
async def upload(filename: str, csv_text: str, read_settings: str = "{}") -> dict:
    """Upload CSV text as a multipart file. Supply read settings as JSON."""
    async with httpx.AsyncClient(
        base_url=os.getenv("PLANNING_API_URL", "http://127.0.0.1:8000"),
        headers={"X-Client-Id": os.getenv("PLANNING_CLIENT_ID", "demo")},
        trust_env=False,
    ) as client:
        response = await client.post(
            "/v1/imports", files={"file": (filename, csv_text, "text/csv")}, data={"read_settings": read_settings}
        )
        return response.raise_for_status().json()


def mount_api() -> None:
    """Expose backend operations with fixed client identity and no reviewer authority."""
    url = os.getenv("PLANNING_API_URL", "http://127.0.0.1:8000")
    spec = httpx.get(f"{url}/openapi.json", trust_env=False).raise_for_status().json()
    del spec["paths"]["/v1/imports"], spec["paths"]["/v1/changes/{change_id}/decisions"]
    for path in spec["paths"].values():
        for operation in path.values():
            operation["operationId"] = operation["operationId"].split("_v1_")[0]
            operation["parameters"] = [
                p for p in operation.get("parameters", []) if p["name"] not in {"x-client-id", "x-reviewer-id"}
            ]
    spec["paths"]["/v1/profiles"]["post"]["description"] = (
        "Profile full versions by alias. inputs maps aliases to version IDs. data.reports[alias] has "
        "row_count, key_columns, duplicate_key_rows (only meaningful with keys), examples and columns "
        "with minimum, maximum, null_count and distinct_count. String extrema use text order."
    )
    spec["paths"]["/v1/datasets/{dataset_id}/versions"]["get"]["description"] = (
        "List committed versions by dataset ID. Pass version IDs directly to profile_data or version_rows."
    )
    spec["paths"]["/v1/schemas/{table}"]["get"]["description"] = (
        "Read canonical keys and fields for one registered target such as dim_*, map_* or fact_*. "
        "A source alias may have no target. Use profile_data for source fields."
    )
    spec["paths"]["/v1/versions/{version_id}/rows"]["get"]["description"] = (
        "Read data.rows and data.next_cursor (limit up to 500). Use matching_rows to filter or grouped_units "
        "to aggregate large tables."
    )
    spec["paths"]["/v1/mappings"]["post"]["description"] = (
        "Suggest bindings from inputs['source'] (raw version) to a registered target. "
        "Check data.mapping, unmet_dependencies and unmapped source fields."
    )
    spec["paths"]["/v1/mappings/preview"]["post"]["description"] = (
        "Store a preview from raw inputs['source'] and data.mapping from propose_mapping. For convert_units, "
        "supply typed canonical dim_product and map_unit_conversion versions under those input names. "
        "Use columns quantity and unit and parameters target_unit='base' in mapping.transformations. "
        "Check data.impact for counts, validation and totals."
    )
    spec["paths"]["/v1/transformations/preview"]["post"]["description"] = (
        "Store a preview on an existing typed table. inputs[target] is its version ID. "
        "For raw source files use preview_mapping."
    )
    spec["paths"]["/v1/profiles/coverage"]["post"]["description"] = (
        "Check periods in mapped inputs['history']. For raw files use grouped_units."
    )
    spec["paths"]["/v1/grains/analyze"]["post"]["description"] = (
        "Compare grains on mapped inputs['history']. For raw files use grouped_units."
    )
    client = httpx2.AsyncClient(
        base_url=url, headers={"X-Client-Id": os.getenv("PLANNING_CLIENT_ID", "demo")}, trust_env=False
    )
    server.mount(FastMCP.from_openapi(spec, client=client, forward_client_headers=False, mask_error_details=True))


def backend() -> httpx.Client:
    """Connect to the configured planning client for a read-only scan."""
    return httpx.Client(
        base_url=os.getenv("PLANNING_API_URL", "http://127.0.0.1:8000"),
        headers={"X-Client-Id": os.getenv("PLANNING_CLIENT_ID", "demo")},
        timeout=60,
        trust_env=False,
    )


def rows(client: httpx.Client, version: UUID, **filters: str) -> Iterator[dict]:
    """Stream every page of an immutable version."""
    params = {**filters, "limit": 500}
    while True:
        page = client.get(f"/v1/versions/{version}/rows", params=params).raise_for_status().json()["data"]
        yield from page["rows"]
        if not page["next_cursor"]:
            return
        params["cursor"] = page["next_cursor"]


@server.tool
def grouped_units(version_id: UUID, measure: str, dimensions: list[str], conversions: UUID | None = None,
                  filters: dict[str, str] | None = None) -> dict:
    """Sum a numeric measure over all matching rows. Access result['rows'] for lists of [*dimensions, integer_sum].

    Args:
        version_id: Source version to scan.
        measure: Numeric field such as quantity or expected_quantity. This sums values, never counts rows.
        dimensions: Ordered columns. Use month for date as YYYY-MM, [] for a grand total.
        conversions: Factor version keyed by product_id and unit. Required to combine packs. Omit for base units.
        filters: Exact column values or inclusive start_date and end_date (YYYY-MM-DD).
    """
    totals = {}
    with backend() as client:
        factors = {}
        if conversions:
            factors = {(r["product_id"], r["unit"]): Decimal(r["base_units_per_unit"]) for r in rows(client, conversions)}
        for r in rows(client, version_id, **(filters or {})):
            key = tuple(r["date"][:7] if d == "month" else r[d] for d in dimensions)
            factor = factors[r["product_id"], r["unit"]] if conversions else 1
            totals[key] = totals.get(key, 0) + Decimal(r[measure]) * factor
    if any(n != int(n) for n in totals.values()):
        raise ToolError("Expected whole units.")
    return {"rows": [[*key, int(n)] for key, n in sorted(totals.items())]}


@server.tool
def matching_rows(version_id: UUID, filters: dict[str, str]) -> dict:
    """Return rows and next_cursor directly. Narrow the filters if there are more than 50 matches.

    Args:
        version_id: Source version to read.
        filters: Exact strings such as request_id or facility_id, or inclusive start_date and end_date (YYYY-MM-DD).
    """
    with backend() as client:
        response = client.get(f"/v1/versions/{version_id}/rows", params={**filters, "limit": 50})
        return response.raise_for_status().json()["data"]


@server.tool
def check_packs(version_id: UUID, conversions: UUID) -> dict:
    """Count carton requests whose requested base units disagree with quantity times the current carton factor.

    Args:
        version_id: Request version with quantity and requested_base_units.
        conversions: Conversion version with each product's carton factor.
    """
    with backend() as client:
        factors = {r["product_id"]: Decimal(r["base_units_per_unit"]) for r in rows(client, conversions, unit="carton")}
        conflicts = sum(int(r["requested_base_units"]) != int(r["quantity"]) * factors[r["product_id"]]
                        for r in rows(client, version_id, unit="carton"))
        return {"conflicts": conflicts}
