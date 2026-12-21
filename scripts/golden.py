"""Build scripted MCP and Monty references in Phoenix. Uses a fresh synthetic demo namespace.

uv run --isolated --locked --all-packages --group eval scripts/golden.py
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
NAME = "onboarding-golden-v4"
DOC = ROOT / "docs/agent-planning-spec/sprint-2/onboarding-scenarios.md"
API = os.getenv("PLANNING_API_URL", "http://127.0.0.1:8000")
HEADERS = {"X-Client-Id": os.getenv("PLANNING_CLIENT_ID", "demo")}

# Numeric diagnostics only. The judge checks what the numbers mean.
FIGURES = {
    1: ([95], [24, 62]),
    3: ([60, 35, 5], [95]),
    4: ([457048, 445008, 459143], [902056, 2952, 2095]),
    5: ([6877978], [2680539, 2312747, 1102729, 781963]),
    6: ([6917064, 3806232, 6877978], []),
    7: ([6, 12, 24], [10]),
    8: ([4260, 11, 7, 4], [941, 5, 12]),
    9: ([202861, 6877978, 4260], [36]),
    10: ([2324, 2372, 48], [4413, 146176, 146224]),
}


def scenarios() -> list[dict]:
    """Read the planner prompts and keep the four scoring sections separate from agent input."""
    cases = []
    for turn, block in enumerate(DOC.read_text().split('- **New user prompt** "')[1:], 1):
        prompt, body = block.split('"\n', 1)
        body = body.split("\n## ")[0].split("**Fixture preparation")[0]
        sections = re.split(r"^- \*\*(.+?)\*\*\s*$", body, flags=re.MULTILINE)
        criteria = {key.lower().replace(" ", "_"): text.strip() for key, text in zip(sections[1::2], sections[2::2])}
        if set(criteria) != {"expected_investigation", "expected_output", "expected_outcome", "failure_conditions"}:
            raise ValueError(f"Check scenario headings for Q{turn}")
        required, optional = FIGURES.get(turn, ([], []))
        cases.append({
            "prompt": prompt, "turn": turn, **criteria, "required_figures": required, "optional_figures": optional,
        })
    return cases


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


def seed(api: PlanningHttp) -> tuple[dict[str, str], dict[str, str]]:
    """Prepare disposable raw inputs and the technically approved sales profile for the follow-up."""
    tables = [CONVERSIONS, "dim_product", SALES, "map_distributor_allocation", "dim_facility", "customer_requests",
              "fact_sales_in", "control_sales_out", "lifecycle", "daily_stock_ledger", "map_supply_route"]
    raw = {t: api.import_table(BASELINE / f"{t}.csv", t, "baseline") for t in tables}
    versions = {t: item["version_id"] for t, item in raw.items()}
    datasets = {t: item["dataset_id"] for t, item in raw.items()}
    refs = {}
    for t in (CONVERSIONS, "dim_product", "dim_facility", SALES):
        mapped, mapping = map_table(api, raw[t], t, "reference", references=refs if t == SALES else {})
        refs[t] = mapped["version_id"]
        if t == SALES:
            datasets["history"] = mapped["dataset_id"]
        else:
            versions["canonical_" + t] = mapped["version_id"]
            datasets["canonical_" + t] = mapped["dataset_id"]
    settings = {"mappings": {SALES: mapping}, "transformations": {SALES: NORMALIZE_SALES},
                "units": {"conversion_version_id": refs[CONVERSIONS]}}
    profile = api.request("POST", "/v1/client-profiles", status=201,
                          json={"name": api.namespace, "settings": settings})
    versions["profile"] = profile["id"]
    versions["history"] = refs[SALES]
    with TemporaryDirectory() as folder:
        january(Path(folder))
        for t in ("customer_requests", SALES, "control_sales_out"):
            incoming = api.import_table(Path(folder) / f"{t}.csv", t, "incoming")
            versions["next_" + t] = incoming["version_id"]
            datasets["next_" + t] = incoming["dataset_id"]
    return versions, datasets


MEETING = [
    ("""reports = (await profile_data(inputs={"sales":"$fact_sales_out","receipts":"$fact_sales_in","controls":"$control_sales_out","routes":"$map_supply_route","lifecycle":"$lifecycle"},sample_size=1))["data"]["reports"]
for role,report in reports.items():
    columns = report["columns"]
    print(role,report["key_columns"],list(columns),report["row_count"])
    if "date" in columns:
        print(columns["date"]["minimum"],columns["date"]["maximum"],columns["product_id"]["distinct_count"])
r = reports["sales"]["columns"]
print(r["date"]["minimum"], r["date"]["maximum"], [r[k]["distinct_count"] for k in ("product_id","distributor_id","customer_id")])
sale = (await version_rows(version_id="$fact_sales_out",limit=1))["data"]["rows"][0]
print(sale)
print(await matching_rows(version_id="$customer_requests",filters={"request_id":sale["request_id"]}))
print(await matching_rows(version_id="$dim_product",filters={"product_id":sale["product_id"]}))
print(await matching_rows(version_id="$map_unit_conversion",filters={"product_id":sale["product_id"],"unit":sale["unit"]}))
for loc in [sale["distributor_id"],sale["customer_id"]]:
    print(await matching_rows(version_id="$dim_facility",filters={"facility_id":loc}))
print("Stock grain",(await version_rows(version_id="$daily_stock_ledger",limit=1))["data"]["rows"])
for name,role in [("fact_sales_out","sales"),("fact_sales_in","receipts"),("map_supply_route","routes")]:
    target = (await schema(table=name))["data"]
    required = {f["name"] for f in target["fields"] if f["required"]}
    print(name,target["keys"],"required",sorted(required),"missing",sorted(required-set(reports[role]["columns"])))
totals = (await grouped_units(version_id="$map_distributor_allocation", measure="share_pct", dimensions=["customer_id","product_id","effective_from","effective_to"]))["rows"]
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
print([(f["facility_id"],f["ownership"]) for f in facilities if f["facility_type"]=="distributor"])
print(await matching_rows(version_id="$map_supply_route",filters={"product_id":"SKU-004"}))
print(await grouped_units(version_id="$fact_sales_in",measure="quantity",dimensions=["supplier_id","distributor_id"],conversions="$map_unit_conversion"))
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
print(await matching_rows(version_id="$lifecycle",filters={"product_id":"SKU-022"}))
print(await grouped_units(version_id="$control_sales_out",measure="expected_quantity",dimensions=["month"],filters={"product_id":"SKU-022","start_date":"2024-06-01","end_date":"2024-07-31"}))
""", ["60","35"], "Convert cartons and multipacks to base units before totaling sales. National sales analysis can then proceed. "
       "For LOC-001 and SKU-002, A has 60% and B has 35%. Who gets the remaining 5%? "
       "That decision can wait until distributor allocation. Before forecasting, decide whether to include "
       "unfilled orders and exclude periods outside each product's selling dates."),
    ("""period = {"start_date":"2025-10-01","end_date":"2025-12-31"}
for table, measure in [("$fact_sales_in","quantity"),("$fact_sales_out","quantity"),("$customer_requests","requested_base_units"),("$customer_requests","fulfilled_base_units"),("$customer_requests","lost_base_units"),("$control_sales_out","expected_quantity")]:
    print(measure, await grouped_units(version_id=table, measure=measure, dimensions=[], filters=period, conversions="$map_unit_conversion" if measure=="quantity" else None))
""", ["445008","457048","459143","2095"], "For October to December 2025, customers received 457,048 units. This matches the monthly controls "
       "and is 2,952 below your rounded estimate. Orders totaled 459,143 units, with 2,095 unfilled. "
       "Adding warehouse shipments of 445,008 would inflate sales to 902,056. Which figure did you see?"),
    ("""dims = ["distributor_id"]
report = (await profile_data(inputs={"sales":"$fact_sales_out"},sample_size=1))["data"]["reports"]["sales"]
print(report["key_columns"],report["duplicate_key_rows"],report["row_count"])
units = (await grouped_units(version_id="$fact_sales_out",measure="quantity",dimensions=["distributor_id","product_id","unit"]))["rows"]
mapping = (await version_rows(version_id="$map_unit_conversion",limit=100))["data"]["rows"]
factors = {(r["product_id"],r["unit"]) for r in mapping}
print("Unmapped",[(d,p,u) for d,p,u,n in units if (p,u) not in factors])
for dist in sorted(set(row[0] for row in units)):
    print(dist,len(set(p for d,p,u,n in units if d==dist)),sorted(set(u for d,p,u,n in units if d==dist)))
sales = (await grouped_units(version_id="$fact_sales_out", measure="quantity", dimensions=dims, conversions="$map_unit_conversion"))["rows"]
controls = (await grouped_units(version_id="$control_sales_out", measure="expected_quantity", dimensions=dims))["rows"]
assert sales == controls
print(sales, sum(int(row[-1]) for row in sales))
""", ["6877978","Unmapped []"], "The supplied file already combines all four distributors. I can automate unit conversion, grouping and "
       "reconciliation. A sold 2,680,539 units, B 2,312,747, C 1,102,729 and D 781,963. "
       "All 6,877,978 units reconcile. Can you share one original export from each distributor to test "
       "their layouts, product codes and units?"),
    ("""shipments = (await grouped_units(version_id="$fact_sales_in", measure="quantity", dimensions=["internal_transfer"], conversions="$map_unit_conversion"))["rows"]
print(shipments, sum(int(row[-1]) for row in shipments))
print(await grouped_units(version_id="$fact_sales_out", measure="quantity", dimensions=["distributor_id"], conversions="$map_unit_conversion"))
print(await grouped_units(version_id="$fact_sales_in",measure="quantity",dimensions=["distributor_id","internal_transfer"],conversions="$map_unit_conversion"))
print(await matching_rows(version_id="$daily_stock_ledger",filters={"date":"2022-01-03","facility_id":"A","product_id":"SKU-003"}))
f = {"date":"2022-01-03","distributor_id":"A","product_id":"SKU-003"}
for version in ["$fact_sales_in","$fact_sales_out"]:
    print(await grouped_units(version_id=version,measure="quantity",dimensions=[],filters=f,conversions="$map_unit_conversion"))
for measure in ["requested_base_units","fulfilled_base_units","lost_base_units"]:
    print(measure,await grouped_units(version_id="$customer_requests",measure=measure,dimensions=[]))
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
sales = (await grouped_units(version_id="$fact_sales_out", measure="quantity", dimensions=dims, conversions="$map_unit_conversion"))["rows"]
sold = {(m,d,p):n for m,d,p,n in sales}
assert all(sold.get((m,d,p),0)==n for m,d,p,n in controls)
print("Matched all monthly controls",len(controls))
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
        f = {"distributor_id":d,"product_id":p,"start_date":m+"-01","end_date":m+("-30" if m[5:] in ("04","06","09","11") else "-31")}
        lines = (await matching_rows(version_id="$customer_requests",filters=f))["rows"]
        assert sum(int(r["requested_base_units"]) for r in lines)==n
        for r in lines:
            stock = (await matching_rows(version_id="$daily_stock_ledger",filters={"facility_id":d,"product_id":p,"date":r["date"]}))["rows"][0]
            print(r["date"],p,r["quantity"],r["unit"],r["requested_base_units"],"available",int(stock["opening_quantity"])+int(stock["receipts"]))
""", ["4260","941","National gaps 0","SKU-020 3 carton 36 available 5"], "Every covered product sold somewhere each month. Of 4,260 covered distributor-product months, "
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
dates = (await version_rows(version_id="$lifecycle", limit=50))["data"]["rows"]
active = {r["product_id"]:(r["launch_date"][:7],r["last_selling_date"][:7]) for r in dates}
print("Covered controls",len([m for m,d,p,n in controls if active[p][0] <= m <= active[p][1]]))
print("Matched units",sum(int(v) for v in actual.values()))
print(await matching_rows(version_id="$map_unit_conversion",filters={"product_id":"SKU-007","unit":"carton"}))
factors = {(r["product_id"],r["unit"]):int(r["base_units_per_unit"]) for r in (await version_rows(version_id="$map_unit_conversion",limit=100))["data"]["rows"]}
assert report["key_columns"] == ["sale_id","line_id"]
count = units = 0
for year in ["2022","2023","2024","2025"]:
    for start,end in [("01-01","03-31"),("04-01","06-30"),("07-01","09-30"),("10-01","12-31")]:
        period = {"start_date":year+"-"+start,"end_date":year+"-"+end}
        raw = (await grouped_units(version_id="$fact_sales_out",measure="quantity",dimensions=["sale_id","line_id","product_id","unit"],filters=period))["rows"]
        converted = {(s,l):n*factors[p,u] for s,l,p,u,n in raw}
        assert len(converted)==len(raw) and all((s,l) in converted for s,l,p,u,n in raw)
        count += len(converted)
        units += sum(converted.values())
assert count==report["row_count"] and units==sum(actual.values())
print("Verified converted keys and total",count,units)
""", ["202861","6877978","4260","Verified converted keys"], "The read-only conversion preview keeps all 202,861 unique sales line keys. The 6,877,978 units match all 4,260 controls. "
       "Check REQ-2022-01-01-0001, line 1. Six cartons of SKU-007 convert to 36 units. "
       "The packaging question remains open. Should A receive the missing 5% for LOC-001 and SKU-002? "
       "That would change one row from 60% to 65%, leave B at 35% and preserve sales. Nothing has been loaded."),
    ("""profile = (await read_profile(profile_id="$profile",revision=1))["data"]
conv = profile["settings"]["units"]["conversion_version_id"]
print(profile["settings"]["mappings"]["fact_sales_out"]["target"])
report = (await profile_data(inputs={"sales":"$next_fact_sales_out"}, sample_size=1))["data"]["reports"]["sales"]
print(report["row_count"])
preview = (await preview_mapping(inputs={"source":"$next_fact_sales_out","dim_product":"$canonical_dim_product","map_unit_conversion":conv},mapping=profile["settings"]["mappings"]["fact_sales_out"]))["data"]
validation = (await validate(preview_id=preview["preview_id"],inputs={"history":"$history","dim_facility":"$canonical_dim_facility"},mode="append"))["data"]
print("Append checks",validation["counts"],validation["blocked_rules"])
assert validation["counts"] == {"E11":1} and not validation["blocked_rules"]
keys = ["request_id","distributor_id","customer_id","product_id","date"]
lines = (await grouped_units(version_id="$next_fact_sales_out",measure="quantity",dimensions=keys,conversions=conv))["rows"]
fulfilled = (await grouped_units(version_id="$next_customer_requests",measure="fulfilled_base_units",dimensions=keys))["rows"]
requests = {tuple(r[:4]):r[4:] for r in fulfilled if r[-1]}
assert len(lines)==report["row_count"]==len(requests)
assert all(requests[tuple(r[:4])][1]==r[-1] for r in lines)
print("Date differences",[(r[0],r[4],requests[tuple(r[:4])][0]) for r in lines if requests[tuple(r[:4])][0]!=r[4]])
print("Sales matched to fulfilled requests",len(lines))
bad = (await matching_rows(version_id="$next_fact_sales_out",filters={"end_date":"2025-12-31"}))["rows"]
for row in bad:
    print(row,await matching_rows(version_id="$next_customer_requests",filters={"request_id":row["request_id"]}))
dims = ["month","distributor_id","product_id"]
sales = (await grouped_units(version_id="$next_fact_sales_out", measure="quantity", dimensions=dims, conversions=conv))["rows"]
controls = (await grouped_units(version_id="$next_control_sales_out",measure="expected_quantity",dimensions=dims))["rows"]
actual = {(m,d,p):n for m,d,p,n in sales}
print(sum(int(v) for v in actual.values()),sum(int(n) for m,d,p,n in sales if m=="2026-01"))
print([(d,p,actual.get((m,d,p),0),n) for m,d,p,n in controls if actual.get((m,d,p),0)!=n])
""", ["Sales matched to fulfilled requests 4413","E11","146224","146176","2324","2372"], "I held the January 2026 delivery. The 4,413 lines total 146,224 units, but only 146,176 are dated in January. "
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
    cases = scenarios()
    prompts = [case.pop("prompt") for case in cases]
    session = str(uuid4())
    mount_api()
    with httpx.Client(base_url=API, headers=HEADERS, timeout=120) as backend:
        versions, datasets = seed(PlanningHttp(backend))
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
            available = {
                k: v for k, v in versions.items()
                if i == 10 or not (k.startswith(("canonical_", "next_")) or k in {"profile", "history"})
            }
            inputs.append({"versions": available, "instructions": instructions, "history": messages[:start], "prompt": prompt})
            outputs.append({"trajectory": trajectory, "answer": attrs["output.value"]})
            metadata.append({
                **case, "synthetic": True, **span["context"],
                "dataset_ids": {key: value for key, value in datasets.items() if key in available},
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

