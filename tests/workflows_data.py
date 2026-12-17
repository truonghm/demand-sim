"""Workflows A and C for accepting and appending sales data over HTTP."""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from tests.fixtures_data import (
    BASELINE,
    BASELINE_TABLES,
    COVERED_CONTROL_COUNTS,
    DELIVERY,
    INVALID_DELIVERY,
    SALES_EXPECTATIONS,
    controls,
)
from tests.planning_http import Json, PlanningHttp

SALES = "fact_sales_out"
ALLOCATION = "map_distributor_allocation"
CONVERSIONS = "map_unit_conversion"
NORMALIZE_SALES = [{"operation": "convert_units", "columns": ["quantity", "unit"], "parameters": {"target_unit": "base"}}]


@dataclass(frozen=True)
class Baseline:
    """Accepted planning inputs and the reusable client profile from A."""

    versions: dict[str, str]
    sales_dataset: str
    profile: Json


def map_table(
    api: PlanningHttp,
    raw: Json,
    table: str,
    label: str,
    *,
    references: Json,
    profile: Json | None = None,
) -> tuple[Json, Json]:
    """Map an uploaded dataset to a version that can be selected for validation."""
    inputs = {"source": raw["version_id"], **references}
    body = {"inputs": inputs, "target": table}
    if profile is not None:
        body["profile"] = profile
    proposed = api.post("/v1/mappings", body)["mapping"]
    mapping = dict(proposed, dataset_name=f"{api.namespace}-{label}-{table}")
    if table == SALES and profile is None:
        mapping["transformations"] = NORMALIZE_SALES
    preview = api.post("/v1/mappings/preview", {"inputs": inputs, "mapping": mapping})
    api.approve(preview, "technical", api.technical, "Verified the source bindings and column types.")
    return api.apply(preview, None), mapping


def validate(api: PlanningHttp, versions: Json, *, history: str | None = None) -> tuple[Json, list[Json]]:
    """Run validation and read its complete issue list."""
    body: Json = {"inputs": versions, "rule_set": "standard", "mode": "initial"}
    if history is not None:
        body.update(
            inputs={**versions, "history": history},
            mode="append",
            settings={"frequency": "month", "group_by": ["customer_id", "product_id", "unit"]},
        )
    report = api.request("POST", "/v1/validations", json=body)
    issues = list(api.pages(f"/v1/validations/{report['id']}/issues"))
    return report, issues


def assert_no_blockers(report: Json, issues: list[Json]) -> None:
    """Check that the selected version has no errors or blocked rules."""
    assert not [issue for issue in issues if issue["severity"] == "error"]
    assert report["data"]["blocked_rules"] == []


def reconcile(api: PlanningHttp, version: str, directory: Path, references: dict[str, str]) -> None:
    """Verify every requested monthly control by its returned control ID."""
    selected = list(controls(directory))
    assert len(selected) == COVERED_CONTROL_COUNTS[directory]
    control_ids = [
        api.request("POST", "/v1/control-totals", json=control, status=201)["id"]
        for control in selected
    ]
    result = api.post(
        "/v1/reconciliations",
        {
            "inputs": {SALES: version, "coverage": references["coverage"], ALLOCATION: references[ALLOCATION]},
            "control_ids": control_ids,
            "internal_checks": [],
        },
    )
    checks = result["checks"]
    assert len(checks) == len(control_ids)
    assert {check["control_id"] for check in checks} == set(control_ids)
    for check in checks:
        assert check["status"] == "passed" and Decimal(check["delta"]) == 0, check
        assert check["matching_row_count"] > 0, check


def check_sales(api: PlanningHttp, version: str, expectation: str) -> None:
    """Check immutable sales history by transaction key, volume and latest month."""
    expected_count, expected_quantity, expected_month = SALES_EXPECTATIONS[expectation]
    keys = set()
    quantity = Decimal(0)
    latest = ""
    for row in api.rows(version):
        key = (row["sale_id"], row["line_id"])
        assert key not in keys, f"Duplicate transaction {key}"
        keys.add(key)
        assert row["unit"] == "unit", row
        quantity += Decimal(row["quantity"])
        latest = max(latest, row["date"])
    assert (len(keys), quantity, latest[:7]) == (expected_count, expected_quantity, expected_month)


def prepare_baseline(api: PlanningHttp) -> Baseline:
    """Prepare and reconcile the historical inputs in workflow A."""
    raw = {table: api.import_table(BASELINE / f"{table}.csv", table, "baseline") for table in BASELINE_TABLES}
    api.post("/v1/profiles", {"inputs": {table: item["version_id"] for table, item in raw.items()}})
    datasets = {}
    versions: dict[str, str] = {}
    mappings = {}
    for table, item in raw.items():
        references = {CONVERSIONS: versions[CONVERSIONS], "dim_product": versions["dim_product"]} if table == SALES else {}
        dataset, mapping = map_table(api, item, table, "baseline", references=references)
        datasets[table], mappings[table] = dataset, mapping
        versions[table] = dataset["version_id"]

    _, issues = validate(api, versions)
    e10 = [issue for issue in issues if issue["code"] == "E10"]
    assert len(e10) == 1, e10
    issue = e10[0]
    assert (issue["key"]["customer_id"], issue["key"]["product_id"]) == ("LOC-001", "SKU-002")
    assert Decimal(issue["bad_value"]) == 95

    allocation_dataset = datasets[ALLOCATION]["dataset_id"]
    prior_allocation = versions[ALLOCATION]
    sales_version = versions[SALES]
    allocation_key = {"customer_id": "LOC-001", "product_id": "SKU-002"}
    preview = api.post(
        "/v1/transformations/preview",
        {
            "inputs": versions,
            "target": ALLOCATION,
            "steps": [{
                "operation": "set_value", "columns": ["share_pct"], "parameters": {"value": "65"},
                "predicate": {**allocation_key, "distributor_id": "A"},
            }],
        },
    )
    assert preview["impact"]["changed"] == 1
    assert Decimal(preview["impact"]["allocation_total_after"]) == 100
    assert Decimal(preview["impact"]["sales_quantity_delta"]) == 0
    api.approve(preview, "technical", api.technical, "Verified one row changes.")
    api.apply(preview, prior_allocation, status=403)
    assert api.current(allocation_dataset) == prior_allocation

    api.approve(preview, "meaning", api.planner, "Confirmed the intended 65/35 distributor split.")
    corrected = api.apply(preview, prior_allocation)
    versions[ALLOCATION] = corrected["version_id"]
    assert versions[ALLOCATION] != prior_allocation
    assert api.current(allocation_dataset) == versions[ALLOCATION]
    shares = {row["distributor_id"]: Decimal(row["share_pct"]) for row in api.rows(versions[ALLOCATION], **allocation_key)}
    assert shares == {"A": Decimal(65), "B": Decimal(35)}
    assert api.current(datasets[SALES]["dataset_id"]) == sales_version
    report, issues = validate(api, versions)
    assert_no_blockers(report, issues)

    check_sales(api, sales_version, "baseline")
    normalized = list(api.rows(sales_version, sale_id="REQ-2022-01-01-0001", line_id="1"))
    assert len(normalized) == 1
    assert (normalized[0]["product_id"], normalized[0]["unit"], Decimal(normalized[0]["quantity"])) == (
        "SKU-007", "unit", Decimal(36),
    )
    reconcile(api, sales_version, BASELINE, versions)

    settings = {
        "mappings": mappings,
        "transformations": {SALES: NORMALIZE_SALES},
        "units": {"conversion_version_id": versions[CONVERSIONS]},
    }
    profile = api.request(
        "POST", "/v1/client-profiles", json={"name": f"{api.namespace}-profile", "settings": settings}, status=201,
    )
    profile_ref = {"profile_id": profile["id"], "revision": profile["data"]["revision"]}
    saved = api.request("GET", f"/v1/client-profiles/{profile['id']}", params={"revision": profile_ref["revision"]})
    saved_mappings = saved["data"]["settings"]["mappings"]
    for table, mapping in mappings.items():
        assert table in saved_mappings, f"Missing approved mapping for {table}"
        assert saved_mappings[table]["columns"] == mapping["columns"], table
    assert saved["data"]["settings"]["units"]["conversion_version_id"] == versions[CONVERSIONS]
    assert saved["data"]["settings"]["transformations"][SALES] == NORMALIZE_SALES
    return Baseline(versions, datasets[SALES]["dataset_id"], profile_ref)


def append_delivery(api: PlanningHttp, baseline: Baseline) -> None:
    """Reject a backdated delivery and append its clean replacement in workflow C."""
    original = baseline.versions[SALES]
    references = {CONVERSIONS: baseline.versions[CONVERSIONS], "dim_product": baseline.versions["dim_product"]}
    invalid_raw = api.import_table(INVALID_DELIVERY / f"{SALES}.csv", SALES, "invalid")
    invalid, _ = map_table(api, invalid_raw, SALES, "invalid", references=references, profile=baseline.profile)
    validate_inputs = {**baseline.versions, SALES: invalid["version_id"]}
    _, issues = validate(api, validate_inputs, history=original)
    backdated = [issue for issue in issues if issue["code"] == "E11"]
    assert len(backdated) == 1, backdated
    assert backdated[0]["key"] == {"sale_id": "REQ-2026-01-01-0001", "line_id": "1"}
    assert backdated[0]["bad_value"] == "2022-01-19"
    assert {name: backdated[0]["series"][name] for name in ("customer_id", "product_id")} == {
        "customer_id": "LOC-001", "product_id": "SKU-001",
    }
    assert not [issue for issue in issues if issue["code"] == "E06"]
    assert api.current(baseline.sales_dataset) == original

    clean_raw = api.import_table(DELIVERY / f"{SALES}.csv", SALES, "clean")
    clean, _ = map_table(api, clean_raw, SALES, "clean", references=references, profile=baseline.profile)
    incoming = clean["version_id"]
    report, issues = validate(api, {**baseline.versions, SALES: incoming}, history=original)
    assert not [issue for issue in issues if issue["code"] == "E11"]
    assert_no_blockers(report, issues)
    check_sales(api, incoming, "incoming")
    reconcile(api, incoming, DELIVERY, baseline.versions)

    preview = api.post(
        "/v1/transformations/preview",
        {
            "inputs": {SALES: original, "incoming": incoming},
            "target": SALES,
            "steps": [{"operation": "append", "parameters": {"validation_id": report["id"]}}],
        },
    )
    api.approve(preview, "technical", api.technical, "Verified the validated and reconciled delivery.")
    api.approve(preview, "meaning", api.planner, "Accepted the Q1 2026 sales delivery.")
    combined = api.apply(preview, original)["version_id"]
    assert combined != original
    assert api.current(baseline.sales_dataset) == combined
    check_sales(api, original, "baseline")
    check_sales(api, combined, "combined")
    corrected = list(api.rows(combined, sale_id="REQ-2026-01-01-0001", line_id="1"))
    assert len(corrected) == 1
    row = corrected[0]
    assert (row["date"], row["customer_id"], row["product_id"], row["unit"], Decimal(row["quantity"])) == (
        "2026-01-01", "LOC-001", "SKU-001", "unit", Decimal(48),
    )
