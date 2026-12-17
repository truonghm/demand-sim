"""Executable examples for the documented HTTP contracts."""

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from .storage import JsonDocument, JsonValue, json_document

VERSION = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
CHECKSUM = "27" * 32
GRAIN: JsonDocument = {
    "group_by": ["product_id"],
    "frequency": "month",
    "start_date": "2025-01-01",
    "end_date": "2025-12-31",
}
BINDINGS: list[JsonValue] = [
    {"source": "id", "target": "product_id", "type": "string"},
    {"source": "label", "target": "product_name", "type": "string"},
    {"source": "uom", "target": "base_unit", "type": "string"},
    {"source": "enabled", "target": "is_active", "type": "boolean"},
]
PLANNING: JsonDocument = {"fact_stock_snapshot": VERSION, "daily_demand": OTHER}
CONTROL: JsonDocument = {
    "table_name": "fact_sales_out",
    "measure": "quantity",
    "filters": {"product_id": "SKU-001"},
    "unit": "unit",
    "period": {"start_date": "2025-01-01", "frequency": "month"},
    "expected": "12",
    "tolerance": "0",
}
REQUESTS: dict[str, JsonDocument] = {
    "/imports/preview": {"import_id": VERSION, "parts": [{"name": "csv", "read_settings": {"delimiter": ","}}]},
    "/datasets": {"name": "product raw", "table_name": "dim_product", "import_id": VERSION, "part": "csv"},
    "/profiles": {"inputs": {"dim_product": VERSION}, "sample_size": 10},
    "/profiles/coverage": {
        "inputs": {"history": VERSION},
        "grain": GRAIN,
        "start_date": "2025-01-01",
        "end_date": "2025-12-31",
    },
    "/grains/analyze": {
        "inputs": {"history": VERSION},
        "candidate_grains": [GRAIN],
        "window": {"start_date": "2025-01-01", "end_date": "2025-12-31"},
    },
    "/grains/aggregate": {"inputs": {"history": VERSION}, "settings": GRAIN},
    "/mappings": {"inputs": {"source": VERSION}, "target": "dim_product"},
    "/mappings/preview": {
        "inputs": {"source": VERSION},
        "mapping": {"target": "dim_product", "dataset_name": "product accepted", "columns": BINDINGS},
    },
    "/transformations/preview": {
        "inputs": {"dim_product": VERSION},
        "target": "dim_product",
        "steps": [{"operation": "trim", "columns": ["product_name"]}],
    },
    "/changes/{change_id}/decisions": {
        "decision": "approve",
        "scope": "technical",
        "notes": "Checked the bindings.",
        "preview_hash": CHECKSUM,
    },
    "/changes/{change_id}/apply": {"preview_hash": CHECKSUM, "expected_parent_id": None},
    "/validations": {"inputs": {"dim_product": VERSION}, "mode": "initial", "rule_set": "standard"},
    "/control-totals": CONTROL,
    "/reconciliations": {"inputs": {"fact_sales_out": VERSION}, "control_ids": [OTHER], "internal_checks": []},
    "/client-profiles": {"name": "booked sales", "settings": {"notes": "Quantities use base units."}},
    "/client-profiles/{profile_id}/revisions": {"base_revision": 1, "settings": {"notes": "New accepted format."}},
    "/client-profiles/{profile_id}/compare": {"revision": 1, "incoming_versions": {"fact_sales_out": VERSION}},
    "/demand/adjust": {"inputs": {"history": VERSION, "fact_demand_event": OTHER}, "settings": {"frequency": "month"}},
    "/demand/disaggregate": {
        "inputs": {"fact_forecast": VERSION, "history": OTHER},
        "settings": {
            "start_date": "2026-01-01",
            "end_date": "2026-03-31",
            "weight_start": "2025-01-01",
            "weight_end": "2025-12-31",
        },
    },
    "/allocations/estimate": {
        "inputs": {"fact_sales_out": VERSION},
        "settings": {"start_date": "2025-01-01", "end_date": "2025-12-31"},
    },
    "/replenishments/calculate": {
        "inputs": {**PLANNING, "cfg_inventory_policy": VERSION, "cfg_shipping": VERSION, "map_supply_route": VERSION},
        "settings": {"start_date": "2026-01-01"},
    },
    "/distributors/project": {
        "inputs": {"fact_distributor_balance": VERSION, "cfg_distributor_stock_target": OTHER},
        "settings": {"frequency": "month"},
    },
    "/forecasts/evaluate": {"inputs": {"history": VERSION}, "settings": {**GRAIN, "horizon": 12, "season_length": 12}},
    "/simulations": {"inputs": PLANNING, "settings": {"start_date": "2026-01-01", "days": 30}},
    "/simulations/compare": {"inputs": {}, "settings": {"baseline_run_id": VERSION, "candidate_run_id": OTHER}},
}
CREATED: JsonDocument = {"dataset_id": VERSION, "version_id": OTHER, "row_count": 1, "schema": {"product_id": "String"}}
JOB: JsonDocument = {"job_id": VERSION, "status": "queued", "results_url": f"/v1/jobs/{VERSION}/results"}
MANIFEST: JsonDocument = {
    "run_id": VERSION,
    "inputs": {"history": OTHER},
    "settings": GRAIN,
    "tables": {"fact_demand": CREATED},
    "diagnostics": {"frequency": "month"},
}
RESPONSES: dict[str, JsonDocument] = {
    "/datasets": CREATED,
    "/datasets/{dataset_id}/versions": {"current_version_id": OTHER, "versions": [], "next_cursor": None},
    "/versions/{version_id}/rows": {
        "rows": [{"product_id": "SKU-001"}],
        "schema": {"product_id": "String"},
        "next_cursor": None,
    },
    "/changes/{change_id}/apply": {**CREATED, "impact": {"added": 1, "changed": 0, "removed": 0}},
    "/validations": {"counts": {}, "blocked_rules": [], "skipped_rules": [], "affected_row_count": 0, "issues": []},
    "/validations/{validation_id}/issues": {"rows": [], "next_cursor": None},
    "/control-totals": CONTROL,
    "/reconciliations": {
        "status": "reconciled",
        "checks": [
            {
                "control_id": VERSION,
                "actual": "12",
                "expected": "12",
                "delta": "0",
                "matching_row_count": 1,
                "status": "passed",
                "passed": True,
                "contributing_keys": [{"sale_id": "S-001", "line_id": "001"}],
            },
        ],
        "internal_checks": [],
    },
    "/grains/aggregate": MANIFEST,
    "/jobs/{job_id}/results": MANIFEST,
    "/jobs/{job_id}": {
        "kind": "forecast",
        "status": "running",
        "attempt": 1,
        "started_at": "2026-01-01T00:00:00Z",
        "created_at": "2026-01-01T00:00:00Z",
        "heartbeat_at": "2026-01-01T00:00:01Z",
        "finished_at": None,
        "error": None,
    },
}


def _fields(value: JsonValue) -> JsonDocument:
    if not isinstance(value, dict):
        raise TypeError("Expected an OpenAPI object.")
    return value


def install_examples(app: FastAPI) -> None:
    """Add operation examples alongside FastAPI's request and result schemas."""

    def documented_schema() -> JsonDocument:
        if app.openapi_schema:
            return json_document(app.openapi_schema)
        definition = json_document(get_openapi(title=app.title, version=app.version, routes=app.routes))
        for path, methods in _fields(definition["paths"]).items():
            route = path.removeprefix("/v1")
            for operation in map(_fields, _fields(methods).values()):
                request = _fields(_fields(operation.get("requestBody", {})).get("content", {})).get("application/json")
                if request is not None and route in REQUESTS:
                    _fields(request)["example"] = REQUESTS[route]
                for status, response in _fields(operation.get("responses", {})).items():
                    content = _fields(_fields(response).get("content", {})).get("application/json")
                    if content is None:
                        continue
                    if status == "202":
                        _fields(content)["example"] = JOB
                    if status in {"200", "201"} and route in RESPONSES:
                        _fields(content)["example"] = {
                            "id": VERSION,
                            "status": "completed",
                            "warnings": [],
                            "open_items": [],
                            "data": RESPONSES[route],
                        }
        app.openapi_schema = definition
        return definition

    app.openapi = documented_schema
