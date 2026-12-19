"""Load the clean synthetic demo and reproduce its comparison through HTTP."""

import argparse
import json
import os
import time
from datetime import date
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

import httpx

from .storage import Document, checked, items, text_mapping
from .storage import mapping as fields

TABLES = (
    "dim_product",
    "dim_facility",
    "dim_calendar",
    "ref_unit",
    "map_unit_conversion",
    "coverage",
    "fact_sales_out",
    "map_distributor_allocation",
    "map_supply_route",
    "cfg_shipping",
    "cfg_inventory_policy",
    "fact_stock_snapshot",
    "fact_open_order",
)
SALES = "fact_sales_out"
ALLOCATIONS = "map_distributor_allocation"
CONVERSIONS = "map_unit_conversion"


class Demo:
    """An HTTP client for reusable demo steps."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def request(
        self,
        method: str,
        route: str,
        *,
        json: Document | None = None,
        headers: dict[str, str] | None = None,
        files: dict[str, tuple[str, BinaryIO, str]] | None = None,
    ) -> Document:
        """Send a request and surface the server's failure message."""
        response = self.client.request(method, f"/v1/{route}", json=json, headers=headers, files=files)
        if response.is_error:
            raise RuntimeError(f"{method} {route}: {response.status_code} {response.text}")
        return response.json()

    def post(self, route: str, body: Document) -> Document:
        """Return the synchronous result body."""
        return dict(fields(self.request("POST", route, json=body)["data"]))

    def run(self, route: str, inputs: Document, settings: Document) -> Document:
        """Wait for a submitted calculation to publish its results."""
        submitted = self.request(
            "POST", route, json={"inputs": inputs, "settings": settings}, headers={"Idempotency-Key": str(uuid4())}
        )
        identity = submitted["job_id"]
        deadline = time.monotonic() + float(os.getenv("PLANNING_JOB_TIMEOUT_SECONDS", "600"))
        while time.monotonic() < deadline:
            state = fields(self.request("GET", f"jobs/{identity}")["data"])
            if state["status"] == "succeeded":
                return dict(fields(self.request("GET", f"jobs/{identity}/results")["data"]))
            if state["status"] == "failed":
                raise RuntimeError(f"Job {identity} failed: {state['error']}")
            time.sleep(1)
        raise RuntimeError(f"Job {identity} did not finish within the demo timeout.")

    def seed(self, directory: Path) -> Document:
        """Upload, map and validate the clean historical delivery."""
        run = f"demo-{uuid4().hex}"
        versions: dict[str, str] = {}
        mappings: dict[str, Document] = {}
        steps = [{"operation": "convert_units", "columns": ["quantity", "unit"], "parameters": {"target_unit": "base"}}]
        for table in TABLES:
            path = directory / f"{table}.csv"
            with path.open("rb") as source:
                upload = self.request("POST", "imports", files={"file": (path.name, source, "text/csv")})
            name = f"{run}-{table}"
            raw = self.post(
                "datasets",
                {
                    "name": f"{name}-raw",
                    "table_name": table,
                    "import_id": upload["id"],
                    "part": fields(items(fields(upload["data"])["parts"])[0])["name"],
                    "read_settings": {},
                },
            )
            inputs = {"source": checked(raw["version_id"], str)}
            if table == SALES:
                inputs.update({CONVERSIONS: versions[CONVERSIONS], "dim_product": versions["dim_product"]})
            mapping = dict(fields(self.post("mappings", {"inputs": inputs, "target": table})["mapping"]))
            mapping["dataset_name"] = name
            if table == SALES:
                mapping["transformations"] = steps
            preview = self.post("mappings/preview", {"inputs": inputs, "mapping": mapping})
            change = preview["preview_id"]
            checksum = preview["preview_hash"]
            self.request(
                "POST",
                f"changes/{change}/decisions",
                headers={"X-Reviewer-Id": os.getenv("PLANNING_TECHNICAL_REVIEWER_ID", "technical")},
                json={
                    "decision": "approve",
                    "scope": "technical",
                    "notes": "Confirmed synthetic demo bindings.",
                    "preview_hash": checksum,
                },
            )
            published = self.post(f"changes/{change}/apply", {"preview_hash": checksum, "expected_parent_id": None})
            versions[table] = checked(published["version_id"], str)
            mappings[table] = mapping
        validation = self.post("validations", {"inputs": versions, "rule_set": "standard", "mode": "initial"})
        if validation["counts"] or validation["blocked_rules"]:
            raise RuntimeError(f"Demo data failed validation: {validation['counts']}, {validation['blocked_rules']}")
        profile = self.request(
            "POST",
            "client-profiles",
            json={
                "name": run,
                "settings": {
                    "mappings": mappings,
                    "transformations": {SALES: steps},
                    "units": {"conversion_version_id": versions[CONVERSIONS]},
                },
            },
        )
        return {
            "versions": versions,
            "profile_id": profile["id"],
            "profile_revision": fields(profile["data"])["revision"],
        }

    def compare(self, baseline: Document, products: list[str]) -> Document:
        """Forecast the sample horizon and compare its two safety-stock settings."""
        versions = text_mapping(baseline["versions"])
        monthly = self.post(
            "grains/aggregate",
            {
                "inputs": {"history": versions[SALES], "coverage": versions["coverage"]},
                "settings": {
                    "group_by": ["product_id"],
                    "frequency": "month",
                    "product_ids": products,
                    "start_date": "2022-01-01",
                    "end_date": "2025-12-31",
                },
            },
        )
        forecast = self.run(
            "forecasts",
            {"history": _result_version(monthly, "fact_demand")},
            {
                "group_by": ["product_id"],
                "frequency": "month",
                "method": "auto_arima",
                "season_length": 12,
                "horizon": 3,
            },
        )
        allocated = self.post(
            "demand/disaggregate",
            {
                "inputs": {
                    "fact_forecast": _result_version(forecast, "fact_forecast"),
                    "history": versions[SALES],
                    ALLOCATIONS: versions[ALLOCATIONS],
                },
                "settings": {
                    "start_date": "2026-01-01",
                    "end_date": "2026-03-31",
                    "weight_start": "2025-01-01",
                    "weight_end": "2025-12-31",
                },
            },
        )
        inputs: Document = {
            name: versions[name]
            for name in (
                "fact_stock_snapshot",
                "fact_open_order",
                "cfg_inventory_policy",
                "cfg_shipping",
                "map_supply_route",
                "dim_facility",
            )
        }
        inputs["daily_demand"] = _result_version(allocated, "daily_distributor_demand")
        horizon = (date(2026, 4, 1) - date(2026, 1, 1)).days
        runs = [
            self.run(
                "simulations",
                inputs,
                {
                    "start_date": "2026-01-01",
                    "days": horizon,
                    "product_ids": products,
                    "distributor_safety_stock_days": days,
                },
            )
            for days in (4, 8)
        ]
        return self.post(
            "simulations/compare",
            {
                "inputs": {},
                "settings": {
                    "baseline_run_id": runs[0]["run_id"],
                    "candidate_run_id": runs[1]["run_id"],
                },
            },
        )


def _result_version(manifest: Document, name: str) -> str:
    """Read the version ID of a named calculation output."""
    return checked(fields(fields(manifest["tables"])[name])["version_id"], str)


def main() -> None:
    """Parse demo commands and write the resulting JSON to stdout."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    seed = commands.add_parser("seed", help="Load and validate the clean synthetic baseline")
    seed.add_argument("directory", type=Path)
    compare = commands.add_parser("compare", help="Run the forecast and two replenishment scenarios")
    compare.add_argument("baseline", type=Path)
    compare.add_argument("--products", nargs="+", default=[f"SKU-{index:03}" for index in range(1, 21)])
    args = parser.parse_args()
    with httpx.Client(
        base_url=os.getenv("PLANNING_API_URL", "http://127.0.0.1:8000"),
        headers={"X-Client-Id": os.getenv("PLANNING_CLIENT_ID", "demo")},
        timeout=float(os.getenv("PLANNING_HTTP_TIMEOUT_SECONDS", "120")),
        trust_env=False,
    ) as client:
        demo = Demo(client)
        result = (
            demo.seed(args.directory)
            if args.command == "seed"
            else demo.compare(json.loads(args.baseline.read_text()), args.products)
        )
    print(json.dumps(result, indent=2))
