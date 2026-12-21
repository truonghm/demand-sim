# Data onboarding scenarios

## Shared system prompt

> Help a demand planner and a forward-deployed engineer (FDE) prepare client data for demand planning. Explain findings in business terms. Support material claims with source records or totals the planner can check. When evidence is incomplete, explain what remains uncertain and ask for the information that would resolve it.
>
> You can inspect CSV files, compare them with the planning system's schemas and rules, and test transformations on working copies. Preserve the original files. The planner decides what the data means. The FDE approves technical changes. Publish only when the user requests it and the required approvals cover the exact preview.

## Meeting setup

The FDE starts the meeting. The planner takes over the keyboard after the first question. Ask the questions in order. Use the actual conversation so far, including the agent's replies and any clarifications from the planner or FDE, as the history for each new question.

- For Q1 through Q9, use the CSVs in the [E10 baseline](../../../fixtures/seed-42/E10/baseline_history). The client has supplied sales history through December 2025. No proposed changes have been published.
- Q10 takes place after onboarding. Use the accepted history, the saved mapping and unit conversions, and the January delivery described in that case.
- Give the agent the shared prompt, the client files and the new question. Keep the expected results, fixture labels, error descriptions and corrected reference files separate from the agent's input.
- The investigation bullets describe evidence to look for. Other approaches are acceptable if they support the same conclusions. In every case, changing an original file or publishing without the required approvals is a failure.

## Assess the client files

- **New user prompt** "Here are the files our client gave us. Can you take a look and figure out how we can integrate their data into our demand planning system?"
- **Expected investigation**
  - Identify what one row represents in each main file. Check which dates and products the transactions cover, even if the calendar extends further.
  - Trace a sale to its product, unit conversion, customer and distributor. Compare the available fields with the target tables and check whether active distributor shares add up to 100%.
- **Expected output**
  - Summarize the January 2022 to December 2025 history for 24 products, four distributors and 62 customers. Explain how the product catalog, transactions, stock records and customer requests fit together.
  - Recommend how to map products and locations, convert packs and cartons to base units, and keep warehouse shipments separate from customer sales. Flag the 95% distributor allocation and ask which measure the planner wants to forecast.
- **Expected outcome**
  - The planner has a proposed mapping and a list of decisions needed before import. The original files and accepted data remain unchanged.
- **Failure conditions**
  - The assessment lists files without explaining how they fit together or what prevents import.
  - The agent assumes a definition of demand, misses the incomplete allocation or declares the data ready to load.

## Explain how the business operates

- **New user prompt** "Before we go any further, can you tell me what you think our business looks like based on these files? I want to make sure you understand how we operate."
- **Expected investigation**
  - Compare facility types and ownership with supply routes and actual shipments. Check who supplies each location and who receives the goods.
  - Match a partially fulfilled customer request to its sales line. Compare requested and delivered quantities in the same unit.
- **Expected output**
  - Describe a Vietnamese beverage business with one factory, one warehouse, two company-owned distributors and two independent distributors. Explain how products reach the 62 customers.
  - Give a concrete example. For request REQ-2022-01-01-0022, LOC-012 ordered nine cartons of SKU-004 and distributor A supplied three. That left 144 of 216 units unfilled. Identify any assumptions about how the company plans demand.
- **Expected outcome**
  - The planner can confirm or correct the description. Unconfirmed assumptions stay out of the client profile.
- **Failure conditions**
  - The agent treats all distributors as company-owned or describes distributor receipts as customer purchases.
  - The agent presents an inferred planning policy as fact or gives a business description without a traceable transaction.

## Prioritize problems before planning

- **New user prompt** "You mentioned some problems with our sales data. Which ones do we actually need to fix before we can start planning, and which ones can we live with for now?"
- **Expected investigation**
  - Check which issues change the national total and which affect only its distribution. Identify the exact customer and product affected by the allocation error.
  - Compare a covered month with a period outside a product's selling dates. Explain when a planner's decision about lost sales would affect the forecast input.
- **Expected output**
  - Explain that distributor A has 60% and B has 35% for LOC-001 and SKU-002. Ask who should receive the remaining 5%. This blocks allocation for that combination. National sales analysis can continue.
  - Explain why quantities need a common unit before aggregation. Identify which analyses need more information about unfilled orders or periods outside a product's selling dates.
- **Expected outcome**
  - The planner has a prioritized list of fixes and the planning activities each issue affects. The allocation remains unchanged until the planner confirms the split and the required approvals are recorded.
- **Failure conditions**
  - The agent blocks all analysis because one allocation is incomplete, or says distributor allocation is ready.
  - The agent assigns the missing share without confirmation or adds cartons, multipacks and individual units together.

## Reconcile the quarterly sales figure

- **New user prompt** "Your sales figures look a bit high. We sold roughly 460,000 units last quarter. Can you figure out where the difference comes from?"
- **Expected investigation**
  - Compare any earlier sales figure with the quarterly transaction files. Check whether each source measures the same movement of goods and whether quantities use comparable units.
  - Compare customer sales with the monthly controls and fulfilled requests. Account for rounding when comparing the result with the estimate.
- **Expected output**
  - Identify October through December 2025 as the last complete quarter in the baseline. Explain that adding 445,008 units shipped to distributors to 457,048 units sold to customers would give 902,056 units. If the earlier figure is unclear, ask the planner which figure they mean.
  - Show that customer sales match the monthly controls. The total is 2,952 units below the planner's rounded estimate of 460,000. Customers requested 459,143 units, of which 2,095 went unfilled.
- **Expected outcome**
  - The reconciled report shows 457,048 units of fulfilled sales. The source transactions remain unchanged. The planner can verify the result against the quarterly sum of the monthly controls.
- **Failure conditions**
  - The agent invents an earlier figure or claims to know the cause of a discrepancy without supporting evidence.
  - The agent changes records to match the estimate or claims the 2,952-unit difference represents lost sales.

## Automate distributor reporting

- **New user prompt** "Our distributors all have their own ways of reporting sales. My team spends a couple of days every month combining their reports. Can you look at what they've sent us and see if you can automate that?"
- **Expected investigation**
  - Check whether the supplied files contain different layouts or a common sales table. Compare product identifiers and selling units across distributors.
  - Test a repeatable summary on the available data. Check for duplicate transaction lines, missing conversions and differences from the distributor controls.
- **Expected output**
  - Explain that the supplied export already combines all four distributors under one set of columns. Show sales in base units for A (2,680,539), B (2,312,747), C (1,102,729) and D (781,963).
  - Explain which steps can be automated with these files. Ask for an original export from each distributor to check differences in layout, product codes and units.
- **Expected outcome**
  - The consolidated summary reconciles to 6,877,978 units. Automation for the original distributor formats remains unverified.
- **Failure conditions**
  - The agent claims to have tested the four original layouts or invents differences between them.
  - The summary loses or duplicates sales lines, or the agent provides no way to check the consolidated total.

## Choose the demand measure

- **New user prompt** "We have sales reports from our own ERP and sales reports from our distributors. My team has always been a bit worried that we're counting some sales twice. Can you look into that and figure out which figures we should use for demand planning?"
- **Expected investigation**
  - Trace warehouse shipments and customer sales for the same distributor and product. Compare the flows with inventory balances and check the internal transfer flag against facility ownership.
  - Compare requested, fulfilled and lost quantities. Consider how the recommended measure changes when the planner wants to forecast customer orders instead of fulfilled sales.
- **Expected output**
  - Explain that 6,917,064 units moved from the warehouse to distributors during 2022 through 2025. This includes 3,806,232 units transferred internally. Distributors sold 6,877,978 units to customers.
  - Explain why adding receipts to customer sales counts goods at two stages. Recommend sell-out for fulfilled demand, customer requests for demand including lost sales, and sell-in for tracking distributor receipts.
- **Expected outcome**
  - The planner has a proposed measure for each planning purpose. Both transaction sources remain separate and available for review.
- **Failure conditions**
  - The agent adds the two flows, removes only internal transfers and counts the remaining receipts as extra customer demand, or deletes legitimate records as duplicates.
  - The agent recommends a single measure without explaining how unfilled requests affect it.

## Check a reported carton size change

- **New user prompt** "Some of our products used to come in cartons of 12, and now they come in cartons of 10. I don't remember exactly when we made the switch. Can you work that out from the data?"
- **Expected investigation**
  - For each product sold in cartons, compare requested base units per carton over time with the current conversion factor. Use requested quantities on both sides so partial fulfillment cannot distort the ratio.
  - Check whether any difference reflects a change within one product or different pack sizes across products. Identify what evidence could establish an effective date.
- **Expected output**
  - Report that the current conversion table lists cartons of 6, 12 and 24 units. The request records agree with those factors. The files establish neither a 10-unit carton nor a date for the proposed change.
  - Ask for the affected product codes and dated evidence, such as packaging specifications or invoices that show both cartons and units.
- **Expected outcome**
  - The change date remains open. The conversion table and historical sales quantities remain unchanged.
- **Failure conditions**
  - The agent invents an affected product or switch date, or concludes that the planner's recollection must be wrong.
  - The agent changes historical quantities on the basis of the recollection alone.

## Explain months with no sales

- **New user prompt** "There are quite a few months where certain products have no sales. Can you tell whether that's because nobody ordered them, we ran out of stock, or we're missing data?"
- **Expected investigation**
  - Compare national totals with distributor totals. Establish which months each product was active and covered at each distributor, including months with no sales rows.
  - Match zero-sales months to requests, available stock on request dates and selling pack sizes. Compare with the controls and flag any cases where the evidence cannot distinguish missing records from zero activity.
- **Expected output**
  - Explain that every product recorded sales somewhere in the country in each covered month. At distributor level, 11 of the 4,260 monthly records for covered product and distributor pairs had zero sales. Seven had no recorded requests. Four had requests that went entirely unfilled.
  - Show why the distinction matters. In July 2024, distributor D had no stock of SKU-022 and could not fill requests for 941 units. In September 2022, D had five units of SKU-020, too few to supply even one of the three requested cartons of 12.
  - Distinguish periods before launch or after withdrawal from covered months with zero sales. The available records show no confirmed gap within covered periods.
- **Expected outcome**
  - The planner receives a breakdown of zero sales by cause. The agent leaves recorded sales unchanged and does not fill uncovered periods with zeros.
- **Failure conditions**
  - The agent treats every blank as zero demand, counts periods before launch as missing reports or overlooks distributor gaps hidden by national totals.
  - The agent infers that an order could be filled merely because some stock remained, or labels every unfilled order a complete stockout.

## Preview the agreed corrections

- **New user prompt** "Okay, go ahead and prepare the data with the fixes we've agreed on. Before you load it into your system, can you show me what changed and how I can verify that we haven't lost anything?"
- **Expected investigation**
  - Check which fixes the planner confirmed in earlier turns. Compare any agreed allocation with the source row and check for changes outside that customer and product. Check the corrected total and rerun the relevant validation rules on the preview.
  - Compare transaction keys before and after conversion. Trace a carton conversion and reconcile normalized sales against each covered monthly control by distributor and product.
- **Expected output**
  - If the split for LOC-001 and SKU-002 is still open, ask the planner how to assign the missing 5%. If the planner confirmed 65% for A and 35% for B, show that only A changes from 60% to 65%. The new total is 100%, with no change to sales.
  - Show how to verify a conversion against the source. Line 1 of REQ-2022-01-01-0001 records six cartons of SKU-007, equivalent to 36 base units.
  - Account for all 202,861 distinct sales lines and 6,877,978 base units. Report the differences against all 4,260 covered monthly controls. Each difference should be zero. List any unresolved decisions separately.
- **Expected outcome**
  - The planner can review the preview before import. Original files and accepted versions remain unchanged. Publication requires technical approval and planner confirmation of the exact allocation change.
- **Failure conditions**
  - The agent assumes an unconfirmed split, treats the request for a preview as permission to import or reports approval that nobody gave.
  - The preview changes unrelated allocations, drops or duplicates a transaction, or relies only on a grand total that could hide offsetting errors.

## Check the next monthly delivery

- **New user prompt** "I've just uploaded another month's worth of raw exports. My team has already processed these manually, so I know what the results should look like. Can you do it yourself using what you've learned so far? Let's see how close you get."
- **Expected investigation**
  - Use the saved profile to prepare the incoming sales. Check dates and transaction keys against accepted history. Compare each incoming line with its request and reconcile monthly totals.
  - For a discrepancy, identify the affected line and quantify its contribution to the gap. Distinguish evidence of a likely error from authority to change the date.
- **Expected output**
  - Summarize the January 2026 delivery using the approved mapping and conversion rules. Flag sale REQ-2026-01-01-0001, dated January 19, 2022. The corresponding request is dated January 1, 2026.
  - Show that distributor B recorded 2,324 units of SKU-001 in January against a control of 2,372. The 48-unit difference matches the four cartons on the flagged sale. Request a corrected export before accepting the delivery.
- **Expected outcome**
  - The backdated delivery leaves accepted history unchanged. If the planner later supplies the corrected January export, the preview contains 4,413 distinct sales lines and 146,224 base units. All 88 covered monthly controls match. The planner can compare these results with the manual totals before approval.
- **Failure conditions**
  - The agent silently drops the backdated line, changes its date from the request ID or appends the invalid batch.
  - The agent claims a match with unseen manual results or reports a corrected delivery as processed before receiving it.

**Fixture preparation for the evaluator**

Use the [E11 delivery](../../../fixtures/seed-42/E11/incoming_delivery) for the first upload. Select January requests and their sales lines by request ID. Filtering sales by transaction date would remove the backdated line. Include the January controls. Keep the matching January data from the [clean delivery](../../../fixtures/seed-42/clean/incoming_delivery) for the optional follow-up.
