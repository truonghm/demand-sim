"""Read-only tools for inspecting synthetic planning data."""

import os
from typing import TypedDict
from uuid import UUID

import httpx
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
