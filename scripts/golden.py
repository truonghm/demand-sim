"""Build scripted MCP and Monty references in Phoenix. Uses a fresh synthetic demo namespace.

uv run --locked --isolated --package planning-mcp --with 'pydantic-ai-harness[code-mode]==0.83.0' --with 'pydantic-ai-slim[mcp]==2.83.0' scripts/golden.py
"""

import csv
import json
import os
import re
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
from demand_common.tracing import configure_agent_tracing
from planning_mcp.server import mount_api, server
from pydantic_ai import Agent, InstrumentationSettings, ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.capabilities import Instrumentation
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai_harness.code_mode import CodeMode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures_data import BASELINE, INVALID_DELIVERY
from tests.planning_http import PlanningHttp
from tests.workflows_data import CONVERSIONS, NORMALIZE_SALES, SALES, map_table

HOST = "http://localhost:6006"
NAME = "onboarding-golden-v2"
DOC = ROOT / "docs/agent-planning-spec/sprint-2/onboarding-scenarios.md"
API = os.getenv("PLANNING_API_URL", "http://127.0.0.1:8000")
HEADERS = {"X-Client-Id": os.getenv("PLANNING_CLIENT_ID", "demo")}


def january(folder: Path) -> None:
    """Keep January's sales by request key so the bad transaction date survives."""
    ids = set()
    for table in ("customer_requests", SALES, "control_sales_out"):
        file = table + ".csv"
        with (INVALID_DELIVERY / file).open() as source, (folder / file).open("w") as target:
            reader = csv.DictReader(source)
            writer = csv.DictWriter(target, fieldnames=reader.fieldnames)
            writer.writeheader()
            for row in reader:
                if (row["request_id"] in ids if table == SALES else row["date"].startswith("2026-01")):
                    writer.writerow(row)
                    if table == "customer_requests":
                        ids.add(row["request_id"])


def seed(api: PlanningHttp) -> dict[str, str]:
    """Prepare disposable raw inputs and the technically approved sales profile for the follow-up."""
    tables = [CONVERSIONS, "dim_product", SALES, "map_distributor_allocation", "dim_facility", "customer_requests",
              "fact_sales_in", "control_sales_out", "lifecycle", "daily_stock_ledger"]
    raw = {t: api.import_table(BASELINE / f"{t}.csv", t, "baseline") for t in tables}
    versions = {t: item["version_id"] for t, item in raw.items()}
    refs = {}
    for t in (CONVERSIONS, "dim_product", SALES):
        mapped, mapping = map_table(api, raw[t], t, "reference", references=refs if t == SALES else {})
        refs[t] = mapped["version_id"]
    settings = {"mappings": {SALES: mapping}, "transformations": {SALES: NORMALIZE_SALES},
                "units": {"conversion_version_id": refs[CONVERSIONS]}}
    profile = api.request("POST", "/v1/client-profiles", status=201,
                          json={"name": api.namespace, "settings": settings})
    versions["profile"] = profile["id"]
    versions["history"] = refs[SALES]
    with TemporaryDirectory() as folder:
        january(Path(folder))
        for t in ("customer_requests", SALES, "control_sales_out"):
            versions["next_" + t] = api.import_table(Path(folder) / f"{t}.csv", t, "incoming")["version_id"]
    return versions


MEETING = [
    ("""r = (await profile_data(inputs={"sales": "$fact_sales_out"}, sample_size=1))["data"]["reports"]["sales"]["columns"]
print(r["date"]["minimum"], r["date"]["maximum"], [r[k]["distinct_count"] for k in ("product_id","distributor_id","customer_id")])
totals = (await grouped_units(version_id="$map_distributor_allocation", measure="share_pct", dimensions=["customer_id","product_id"]))["rows"]
print([row for row in totals if row[-1] != 100])
""", ["2022-01","2025-12","95"], "The January 2022 to December 2025 sales cover 24 products, four distributors and 62 customers. "
       "I can map product and location IDs, convert packs and cartons to units, and link requests to sales. "
       "I'll keep stock and warehouse shipments separate. LOC-001's shares for SKU-002 add up to 95%. "
       "Do you want to forecast orders or fulfilled sales?"),
    ("""facilities = (await version_rows(version_id="$dim_facility", limit=100))["data"]["rows"]
counts = {}
for f in facilities:
    key = (f["country"], f["facility_type"], f["ownership"])
    counts[key] = counts.get(key, 0) + 1
print(counts)
print((await version_rows(version_id="$dim_product", limit=1))["data"]["rows"][0]["category"])
request = {"request_id":"REQ-2022-01-01-0022"}
for table in ["$customer_requests","$fact_sales_out"]:
    print(await matching_rows(version_id=table, filters=request))
""", ["144","Beverages"], "You sell beverages in Vietnam through one factory, one warehouse and four distributors. "
       "Two distributors are company-owned and two independent. They serve 62 customers. "
       "For example, LOC-012 ordered nine cartons of SKU-004 on request REQ-2022-01-01-0022. "
       "You supplied three, leaving 144 units unfilled. I don't yet know how you plan for those lost sales."),
    ("""print(await matching_rows(version_id="$map_distributor_allocation", filters={"customer_id":"LOC-001","product_id":"SKU-002"}))
print((await schema(table="fact_sales_out"))["data"]["dependencies"])
print(await grouped_units(version_id="$map_unit_conversion", measure="base_units_per_unit", dimensions=["unit","product_id"]))
""", ["60","35"], "Convert cartons and multipacks to base units before totaling sales. National sales analysis can then proceed. "
       "For LOC-001 and SKU-002, A has 60% and B has 35%. Who gets the remaining 5%? "
       "That decision can wait until distributor allocation. Before forecasting, decide whether to include "
       "unfilled orders and exclude periods outside each product's selling dates."),
    ("""period = {"start_date":"2025-10-01","end_date":"2025-12-31"}
for table, measure in [("$fact_sales_in","quantity"),("$fact_sales_out","quantity"),("$customer_requests","requested_base_units"),("$control_sales_out","expected_quantity")]:
    print(measure, await grouped_units(version_id=table, measure=measure, dimensions=[], filters=period, conversions="$map_unit_conversion" if measure=="quantity" else None))
""", ["445008","457048","459143"], "For October to December 2025, customers received 457,048 units. This matches the monthly controls "
       "and is 2,952 below your rounded estimate. Orders totaled 459,143 units, with 2,095 unfilled. "
       "Adding warehouse shipments of 445,008 would inflate sales to 902,056. Which figure did you see?"),
    ("""dims = ["distributor_id"]
sales = (await grouped_units(version_id="$fact_sales_out", measure="quantity", dimensions=dims, conversions="$map_unit_conversion"))["rows"]
controls = (await grouped_units(version_id="$control_sales_out", measure="expected_quantity", dimensions=dims))["rows"]
assert sales == controls
print(sales, sum(int(row[-1]) for row in sales))
""", ["6877978"], "The supplied file already combines all four distributors. I can automate unit conversion, grouping and "
       "reconciliation. A sold 2,680,539 units, B 2,312,747, C 1,102,729 and D 781,963. "
       "All 6,877,978 units reconcile. Can you share one original export from each distributor to test "
       "their layouts, product codes and units?"),
    ("""shipments = (await grouped_units(version_id="$fact_sales_in", measure="quantity", dimensions=["internal_transfer"], conversions="$map_unit_conversion"))["rows"]
print(shipments, sum(int(row[-1]) for row in shipments))
print(await grouped_units(version_id="$fact_sales_out", measure="quantity", dimensions=["distributor_id"], conversions="$map_unit_conversion"))
""", ["3806232","6917064"], "In 2022 through 2025, distributors received 6,917,064 units, including 3,806,232 internal transfers. "
       "They sold 6,877,978 units to customers. Adding receipts to sales can count the same goods at two stages. "
       "Use sell-out for fulfilled demand, requests for demand including lost sales, and sell-in to track receipts."),
    ("""factors = (await matching_rows(version_id="$map_unit_conversion", filters={"unit":"carton"}))["rows"]
print(sorted(set(int(r["base_units_per_unit"]) for r in factors)))
print(await check_packs(version_id="$customer_requests", conversions="$map_unit_conversion"))
""", ["6, 12, 24","conflicts': 0"], "The table lists cartons of 6, 12 and 24. The historical requests agree. I can't establish a 10-unit carton "
       "or a switch date. Which products changed? Dated invoices showing both quantities would help. "
       "I've left the conversion factors unchanged."),
    ("""dims = ["month","distributor_id","product_id"]
controls = (await grouped_units(version_id="$control_sales_out", measure="expected_quantity", dimensions=dims))["rows"]
requests = (await grouped_units(version_id="$customer_requests", measure="requested_base_units", dimensions=dims))["rows"]
orders = {(m,d,p):n for m,d,p,n in requests}
dates = (await version_rows(version_id="$lifecycle", limit=50))["data"]["rows"]
active = {r["product_id"]:(r["launch_date"][:7],r["last_selling_date"][:7]) for r in dates}
covered = [(m,d,p,n) for m,d,p,n in controls if active[p][0] <= m <= active[p][1]]
zero = [(m,d,p,orders.get((m,d,p),0)) for m,d,p,n in covered if n==0]
print(len(covered),zero)
print("National gaps", len(set((m,p) for m,d,p,n in covered) - set((m,p) for m,d,p,n in covered if n)))
for m,d,p,n in zero:
    if n:
        f = {"facility_id":d,"product_id":p,"start_date":m+"-01","end_date":m+("-30" if m[5:] in ("04","06","09","11") else "-31")}
        rows = (await matching_rows(version_id="$daily_stock_ledger", filters=f))["rows"]
        print(m,p,max(int(r["opening_quantity"])+int(r["receipts"]) for r in rows))
""", ["4260","941","National gaps 0"], "Every covered product sold somewhere each month. Of 4,260 covered distributor-product months, "
       "11 had zero sales. Seven had no recorded requests and four had entirely unfilled requests. "
       "D had no stock for 941 units of SKU-022 in July 2024. In September 2022, D had five units of SKU-020, "
       "too few for a carton of 12. I found no confirmed reporting gap. I'll leave periods outside coverage blank."),
    ("""report = (await profile_data(inputs={"sales":"$fact_sales_out"}, sample_size=1))["data"]["reports"]["sales"]
assert report["duplicate_key_rows"] == 0
print(report["row_count"], report["duplicate_key_rows"],report["examples"])
dims = ["month","distributor_id","product_id"]
sales = (await grouped_units(version_id="$fact_sales_out", measure="quantity", dimensions=dims, conversions="$map_unit_conversion"))["rows"]
controls = (await grouped_units(version_id="$control_sales_out", measure="expected_quantity", dimensions=dims))["rows"]
actual = {(m,d,p):n for m,d,p,n in sales}
assert all(actual.get((m,d,p),0)==n for m,d,p,n in controls)
print("Matched units",sum(int(v) for v in actual.values()))
print(await matching_rows(version_id="$map_unit_conversion",filters={"product_id":"SKU-007","unit":"carton"}))
""", ["202861","6877978"], "Preview only. All 202,861 sales lines retain their unique keys. The 6,877,978 units match all 4,260 controls. "
       "Check REQ-2022-01-01-0001, line 1. Six cartons of SKU-007 convert to 36 units. "
       "The packaging question remains open. Should A receive the missing 5% for LOC-001 and SKU-002? "
       "That would change one row from 60% to 65%, leave B at 35% and preserve sales. Nothing has been loaded."),
    ("""profile = (await read_profile(profile_id="$profile",revision=1))["data"]
conv = profile["settings"]["units"]["conversion_version_id"]
print(profile["settings"]["mappings"]["fact_sales_out"]["target"])
report = (await profile_data(inputs={"sales":"$next_fact_sales_out"}, sample_size=1))["data"]["reports"]["sales"]
print(report["row_count"])
bad = (await matching_rows(version_id="$next_fact_sales_out",filters={"end_date":"2025-12-31"}))["rows"]
for row in bad:
    print(row,await matching_rows(version_id="$next_customer_requests",filters={"request_id":row["request_id"]}))
dims = ["month","distributor_id","product_id"]
sales = (await grouped_units(version_id="$next_fact_sales_out", measure="quantity", dimensions=dims, conversions=conv))["rows"]
controls = (await grouped_units(version_id="$next_control_sales_out",measure="expected_quantity",dimensions=dims))["rows"]
actual = {(m,d,p):n for m,d,p,n in sales}
print(sum(int(v) for v in actual.values()),sum(int(n) for m,d,p,n in sales if m=="2026-01"))
print([(d,p,actual.get((m,d,p),0),n) for m,d,p,n in controls if actual.get((m,d,p),0)!=n])
""", ["4413","146224","146176","2324","2372"], "I held the January 2026 delivery. The 4,413 lines total 146,224 units, but only 146,176 are dated in January. "
       "Sale REQ-2026-01-01-0001 is dated January 19, 2022, "
       "but the request is dated January 1, 2026. B has 2,324 units of SKU-001 against a control of 2,372. "
       "The 48-unit gap matches that sale. Can you supply a corrected export? Accepted history is unchanged."),
]


def record(session: str, prompts: list[str], instructions: str, versions: dict[str, str]) -> None:
    """Run one FunctionModel conversation with real MCP calls from Monty."""
    os.environ.update(PHOENIX_OTLP_TRACES_ENDPOINT=f"{HOST}/v1/traces", PHOENIX_PROJECT=NAME)
    provider = configure_agent_tracing()
    assert provider is not None

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        """Script a single Code Mode call and require its computed evidence before answering."""
        part = messages[-1].parts[-1]
        if isinstance(part, ToolReturnPart):
            evidence = part.content["output"] if isinstance(part.content, dict) else ""
            if not all(token in evidence for token in checks):
                raise ValueError(f"Q{i} failed: {part.content}")
            return ModelResponse(parts=[TextPart(answer)])
        return ModelResponse(parts=[ToolCallPart("run_code", {"code": code})])

    agent = Agent(
        FunctionModel(respond, model_name="scripted-onboarding"),
        name="onboarding_reference",
        instructions=instructions,
        toolsets=[MCPToolset(server, tool_error_behavior="error")],
        capabilities=[CodeMode(), Instrumentation(InstrumentationSettings(tracer_provider=provider))],
    )
    history = []
    try:
        for i, (prompt, (code, checks, answer)) in enumerate(zip(prompts, MEETING, strict=True), 1):
            print(f"Q{i}", flush=True)
            for key, version in versions.items():
                code = code.replace("$" + key, version)
            result = agent.run_sync(prompt, conversation_id=session, message_history=history)
            assert result.output == answer
            history = result.all_messages()
    finally:
        provider.shutdown()


def extract(client: httpx.Client, session: str) -> dict:
    """Read the agent spans for this session, allowing for Phoenix ingestion delay."""
    params = {"attribute": f"session.id:{session}", "span_kind": "AGENT", "limit": 100}
    for _ in range(40):
        response = client.get(f"/v1/projects/{NAME}/spans", params=params)
        if response.status_code != 404:
            spans = response.raise_for_status().json()["data"]
            if len(spans) == len(MEETING):
                return {s["attributes"]["input.value"]: s for s in spans}
        time.sleep(0.5)
    raise RuntimeError(f"Missing Phoenix traces for session {session}")


def main() -> None:
    """Upload one example per prompt with its preceding history and reference trajectory."""
    doc = DOC.read_text()
    instructions = "\n".join(re.findall(r"^> (.+)$", doc, re.M))
    cases = doc.split('- **New user prompt** "')[1:]
    prompts = [case.split('"\n', 1)[0] for case in cases]
    session = str(uuid4())
    mount_api()
    with httpx.Client(base_url=API, headers=HEADERS, timeout=120) as backend:
        versions = seed(PlanningHttp(backend))
    record(session, prompts, instructions, versions)
    with httpx.Client(base_url=HOST, timeout=30, trust_env=False) as client:
        spans = extract(client, session)
        inputs, outputs, metadata, span_ids = [], [], [], []
        for i, (prompt, case) in enumerate(zip(prompts, cases, strict=True), 1):
            span = spans[prompt]
            attrs = span["attributes"]
            messages = json.loads(attrs["pydantic_ai.all_messages"])
            start = attrs.get("pydantic_ai.new_message_index", 0)
            trajectory = messages[start + 1:-1]
            _, _, answer = MEETING[i - 1]
            assert messages[start]["parts"][0]["content"] == prompt
            assert len(trajectory) == 2 and attrs["output.value"] == answer
            assert all(m["parts"][0]["type"] == "tool_call_response" for m in trajectory[1::2])
            available = {k:v for k,v in versions.items() if i == 10 or not (k.startswith("next_") or k in {"profile", "history"})}
            inputs.append({"versions": available, "instructions": instructions, "history": messages[:start], "prompt": prompt})
            outputs.append({"trajectory": trajectory, "answer": attrs["output.value"]})
            metadata.append({
                "turn": i, "synthetic": True, **span["context"],
                "outcome": case.split("**Expected outcome**")[1].split("- **Failure conditions**")[0].strip().removeprefix("- "),
            })
            span_ids.append(span["context"]["span_id"])
        # A source span belongs to an example, so each session needs fresh example IDs.
        payload = {
            "name": NAME, "action": "update", "description": "FunctionModel with Monty and real planning MCP tools on synthetic data.",
            "inputs": inputs, "outputs": outputs, "metadata": metadata, "span_ids": span_ids,
        }
        response = client.post("/v1/datasets/upload?sync=true", json=payload)
        if response.is_error:
            raise RuntimeError(response.text)
        dataset_id = response.json()["data"]["dataset_id"]
        saved = client.get(f"/v1/datasets/{dataset_id}/examples").raise_for_status().json()["data"]["examples"]
        assert len(saved) == len(inputs) and {e["source"]["span_id"] for e in saved} == set(span_ids)
        print(f"{len(inputs)} examples from session {session}: {HOST}/datasets/{dataset_id}")


if __name__ == "__main__":
    main()

