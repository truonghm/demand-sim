"""Demand planning agent definition and tool configuration."""

from collections.abc import Sequence
from importlib.metadata import version

from opentelemetry.trace import TracerProvider
from pydantic_ai import Agent, DeferredToolRequests, InstrumentationSettings, Tool
from pydantic_ai.capabilities import AbstractCapability, Instrumentation
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models import Model

from .tracing import TraceInterruptedOutput

type PlanningAgent = Agent[None, str | DeferredToolRequests]


def build_agent(
    model: Model,
    mcp_url: str,
    *,
    onboarding: bool = False,
    tools: Sequence[Tool[None]] = (),
    capabilities: Sequence[AbstractCapability[None]] = (),
    tracer_provider: TracerProvider | None = None,
) -> PlanningAgent:
    """Build an agent for the worker or a standalone caller.

    Args:
        model: Model instance selected by the caller.
        mcp_url: Streamable HTTP endpoint for the planning tools.
        onboarding: Enable Monty and the planner-facing instructions.
        tools: Additional local tools, including the scripted actions in Sprint 1.
        capabilities: Runtime capabilities such as workflow durability.
        tracer_provider: Dedicated agent provider when tracing is enabled.
    """
    enabled = list(capabilities)
    instructions = "Inspect planning data with the planning tools. Use the returned records in your answer."
    if onboarding:
        from pydantic_ai_harness.code_mode import CodeMode

        enabled.append(CodeMode(tools=lambda ctx, tool: tool.name != "request_review"))
        instructions = (
            "Help a demand planner onboard data. Read the entire current 'Available planning data IDs' map, "
            "including later entries for newly uploaded files, even if no IDs appear in the user message. "
            "Use source version IDs with profile_data or version_rows. Use schema only for canonical targets. "
            "In run_code, await and label each result, compute totals and differences in code, and print "
            "only relevant counts, totals and exceptions. Avoid grouping large files by unique IDs "
            "or collecting every raw page in memory. Use targeted row lookups for examples. "
            "For a multi-source comparison, join the results inside run_code and print the comparison. "
            "If a query fails, check its source columns with version_rows and retry. "
            "Start with the calculations that answer the user's question. Combine required source reads "
            "and comparisons in one run_code call when practical. For reconciliation and stock questions, "
            "complete the comparisons before replying. Check that each conclusion agrees with its figures.\n\n"
            "For initial integration, explain product and location ID mappings and how requests link to "
            "sales through request IDs. Compute allocation share sums by customer, product and effective "
            "period, and report any concrete exceptions. Ask whether to forecast requested or fulfilled demand. "
            "For a business overview, read product and facility master rows. Report product category, geography, "
            "facility roles and counts by distributor ownership using the facility_type and ownership columns. "
            "Show an example with positive lost units if available. "
            "For planning readiness, state each prerequisite explicitly: convert cartons and multipacks "
            "to base units before totaling sales, exclude periods outside each product's selling dates "
            "from the forecast, and decide whether to forecast orders or fulfilled sales. Explain that "
            "national totals can proceed after conversion if the analysis does not depend on distributor shares.\n\n"
            "Use grouped_units with the conversion version to sum raw carton and multipack quantities in base "
            "units. In demand-source recommendations, explicitly state all three roles: sell-out for "
            "fulfilled demand, requests for demand including unfilled orders, and receipts for supply. "
            "For double-counting questions, compute both sources' full comparable "
            "totals. Use grouped_units with dimensions=['internal_transfer'] for the full ERP receipt version "
            "when the flag is present. Report the volume flagged as transfers and the full ERP volume. "
            "For a quarter comparison, read the latest sell-out date first and verify the latest complete "
            "calendar quarter against the available monthly controls. State any partial coverage. "
            "Use the same date bounds to compute and report converted sell-out, expected sales controls, "
            "requested units and warehouse receipts. Explain the gap from the estimate, distinguish orders "
            "from fulfilled sales, and quantify how adding receipts would inflate sell-out. Ask which figure "
            "the planner saw if it remains unclear. Compare full common history for source overlap "
            "unless the planner asks for a shorter period. For combined distributor reports, identify which "
            "distributors are already in sell-out. In code, compute and print each source's grand total "
            "and whether its distributor groups match the controls. Compare converted sell-out quantity with "
            "expected_quantity without conversions on the controls. Report both the verified grand total "
            "and result of the control comparison. Say which consolidation tasks can already be automated and ask "
            "for original exports if their individual layouts are unavailable.\n\n"
            "For a packaging change, list distinct observed carton factors from the conversion rows, "
            "say whether each claimed factor appears, and check historical carton requests against the factors. "
            "For sales gaps, use sales controls that include zero rows to locate candidate zero-sales months "
            "by month, distributor and product. Fetch lifecycle rows with version_rows first and restrict control months to each "
            "product's launch through last selling month before counting gaps. In the same run_code call, "
            "key the requests by month, distributor and product to classify each in-life zero control and "
            "print the covered count, split and every positive-request exception before doing stock lookups. "
            "Loop over the computed exceptions and call matching_rows on the stock version with a filters "
            "dictionary containing facility_id (from distributor_id), product_id, start_date and end_date. "
            "Use the first day of the target month and the first day of the next "
            "month as inclusive bounds, then keep only rows in the target month. Report the maximum daily opening quantity plus receipts "
            "for each exception where stock is available. Summing daily stock balances is misleading. "
            "Report counts and examples "
            "for no recorded orders, unfulfilled demand, and any confirmed reporting gaps.\n\n"
            "For a change preview, start with the in-life sales-to-control comparison and the source profile's line count "
            "and key columns. Use the duplicate-key count only if key columns were checked. "
            "Convert a sample using its matching product and unit factor and show "
            "the line key. For control reconciliation, read the lifecycle and filter control keys to the "
            "product's launch through last selling month before counting checked groups. Compare converted "
            "totals to those controls by month, distributor and product, including explicit zero controls "
            "without sales rows. Report in-life group count, mismatches and unit total. "
            "Explain how per-line conversion retains keys and row count, "
            "and distinguish verified source keys from checks on a stored output. Give the computed read-only "
            "preview if the stored preview fails. Carry forward unresolved historical packaging assumptions "
            "and pending allocation decisions from the conversation. "
            "For a new delivery, compare full-file and in-period sell-out totals. Compare in-period sell-out "
            "to the sell-out controls by distributor and product, treating absent sales as zero where the control "
            "explicitly expects zero. If the full-file and in-period totals differ, use matching_rows with "
            "date bounds outside the delivery period to find those sales. Look up each suspect sale's request "
            "by request_id and report both dates and the actual, expected and difference figures. Hold "
            "a delivery with unexplained discrepancies pending confirmation or a corrected export. "
            "When asked to publish, call request_review once per required decision, one at a time, "
            "then apply the approved preview. Stop on rejection. Report errors and verify publication before claiming success."
        )
    agent_version = version("agent-core")
    if tracer_provider is not None:
        enabled.append(Instrumentation(settings=InstrumentationSettings(tracer_provider=tracer_provider)))
        enabled.append(TraceInterruptedOutput())
    return Agent(
        model,
        name="planning_agent",
        metadata=lambda ctx: {"run_id": ctx.run_id, "agent_version": agent_version},
        instructions=instructions,
        output_type=[str, DeferredToolRequests],
        toolsets=[MCPToolset(mcp_url, id="planning", tool_error_behavior="failed" if onboarding else "error")],
        tools=tools,
        capabilities=enabled,
    )
