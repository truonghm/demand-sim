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
    """Read one page of up to 50 matching rows from a version with a product_id column.

    Omit the cursor for the first page. To read the next page, pass the returned
    next_cursor with the same version and product ID. A null next_cursor marks
    the last page.

    Args:
        version_id: The planning API dataset version ID.
        product_id: The product identifier to match.
        cursor: The continuation cursor returned by the preceding page.

    Returns:
        The matching rows on this page and the next cursor, if any.

    Raises:
        ToolError: The planning API request failed or returned invalid rows.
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
        "Profile complete source versions and return column names, statistics and bounded samples. "
        "Pass inputs as a mapping from descriptive aliases to version IDs."
    )
    spec["paths"]["/v1/datasets/{dataset_id}/versions"]["get"]["description"] = (
        "List committed versions of a dataset. Requires the dataset ID. If you already have a version ID, "
        "pass it directly to profile_data or version_rows."
    )
    spec["paths"]["/v1/schemas/{table}"]["get"]["description"] = (
        "Describe a canonical mapping target. To discover columns in a supplied source version, "
        "use profile_data or version_rows."
    )
    spec["paths"]["/v1/versions/{version_id}/rows"]["get"]["description"] = (
        "Read one page from a source version using cursor and limit. Use matching_rows for a filters "
        "dictionary, including start_date and end_date, facility_id for stock, or request_id to link sales to requests."
    )
    spec["paths"]["/v1/mappings"]["post"]["description"] = (
        "Suggest typed bindings to a canonical target. Set inputs['source'] to the raw version ID. "
        "The proposed mapping is in data.mapping."
    )
    spec["paths"]["/v1/mappings/preview"]["post"]["description"] = (
        "Preview typed bindings and transformations without publishing. Set inputs['source'] to the raw "
        "version ID and supply the proposed mapping. For base-unit conversion, include canonical dim_product "
        "and map_unit_conversion versions under their table names in inputs, and use a convert_units "
        "transformation with columns quantity and unit and target_unit set to base in parameters. "
        "Inspect the returned impact for before and after row counts, removals and comparable unit totals."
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
    """Sum a measure over all matching rows. Each result row has dimension values followed by a whole-number total.

    For comparisons, keep the returned rows in code and print the aggregate differences and exceptions.

    Args:
        version_id: Source version to scan.
        measure: Exact numeric source column, such as quantity for sales, expected_quantity for controls,
            or requested_base_units, fulfilled_base_units or lost_base_units for requests.
        dimensions: Grouping columns in output order. Use month to group date by YYYY-MM. An empty list gives a grand total.
        conversions: Version with base_units_per_unit by product_id and unit. Use for raw pack quantities.
            Omit for measures already in base units, including request measures and base-unit controls.
        filters: Exact column value filters. Use start_date and end_date with YYYY-MM-DD for inclusive
            bounds, or group by month and select the resulting months in code.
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
    """Read up to 50 matching source rows, including dates and IDs for cross-source checks.

    Args:
        version_id: Source version to read.
        filters: Exact column values such as a request ID, product, distributor or date. Use start_date
            and end_date with YYYY-MM-DD for inclusive bounds.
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
