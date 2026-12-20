"""Human review of a stored planning preview."""

import os
from uuid import UUID

import httpx
from pydantic_ai import ApprovalRequired, ModelRetry, RunContext


async def request_review(ctx: RunContext[None], preview_id: UUID) -> str:
    """Request the next outstanding review for one stored preview. Never grants approval itself."""
    async with httpx.AsyncClient(
        base_url=os.environ["PLANNING_API_URL"],
        headers={"X-Client-Id": os.getenv("PLANNING_CLIENT_ID", "demo")},
        trust_env=False,
    ) as client:
        try:
            response = await client.get(f"/v1/changes/{preview_id}")
            preview = response.raise_for_status().json()["data"]
        except httpx.HTTPError as error:
            raise ModelRetry("Cannot verify the preview. Stop and report the review failure.") from error
    if preview["applied"]:
        return f"Already published: {preview['applied']}"
    if any(d["decision"] == "reject" for d in preview["decisions"]):
        return "Rejected. Stop and ask what to revise."
    approved = {d["scope"] for d in preview["decisions"] if d["decision"] == "approve"}
    for scope in (["technical", "meaning"] if preview["meaning"] else ["technical"]):
        if scope not in approved:
            if ctx.tool_call_approved:
                return f"Previous decision recorded. Call request_review again for {scope} review."
            raise ApprovalRequired(metadata={
                "preview_id": str(preview_id),
                "preview_hash": preview["preview_hash"],
                "scope": scope,
                "parameters": preview["parameters"],
                "impact": preview["impact"],
            })
    return f"All required approvals recorded for preview {preview_id}, hash {preview['preview_hash']}."
