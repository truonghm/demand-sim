# Clean supply chain history

**Draft for review.** This plan defines the implementation and review scope for `demand-data-synth`. The business scenario and generation sequence are agreed. The dates, operating assumptions and export choices below are proposed defaults for this first version.

## Outcome

A planner at a fictional Vietnamese beverage manufacturer wants to decide how much stock to hold before a seasonal increase in sales. The company distributes products through its own operations and independent distributors. The planner needs to see how customer demand differs from distributor purchases.

Generate a reproducible 48-month baseline history from 2022-01-01 through 2025-12-31, followed by a clean incoming delivery for Q1 2026. Simulate the full period continuously. Export the baseline and incoming delivery as separate CSV datasets, with individual transactions, planning inputs and control totals. A planner should be able to trace a customer sale to a distributor stock movement and explain when that distributor next ordered from the central warehouse.

Keep all work inside this standalone Python 3.12 package. Use uv and the existing lockfile. Provide one documented command to generate the data with a seed and an output directory. Importing the package must have no side effects.

## Scenario and time

Use [config.py](../src/demand_data_synth/config.py) as the source of scenario settings. Derive counts from the configured records. Keep the following defaults visible for review.

- One factory supplies one central warehouse. The warehouse supplies two company-owned and two independent distributors.
- There are 62 delivery locations in Ho Chi Minh, Dong Nai and Ha Noi. Supermarket and convenience chains share accounts across stores. Independent retailers, restaurants and hotels have individual accounts.
- Four brands span 24 SKUs. The mix includes stable, seasonal, growing, declining, intermittent, new and discontinued products.
- Use the packaged administrative units for valid province and commune pairs. Use current codes throughout the history and preserve leading zeros. Use fictional names for all businesses.

The baseline history runs from 2022-01-01 through 2025-12-31, including leap day. The incoming delivery runs from 2026-01-01 through 2026-03-31. Label 2022 through 2024 as `training`, 2025 as `holdout` and Q1 2026 as `incoming`. Generate one continuous simulation through the incoming period. Do not use future sales to make earlier ordering decisions.

## Generation sequence

### Master data

Create stable IDs for products, stocking facilities and customer delivery locations. Use the delivery location as the customer key and keep the chain as the key account. Preserve province and commune codes in the source data. Document how province names map to the planning model's city field.

Assign each SKU a container, volume, shelf life and valid selling units. Define exact conversions from multipacks and cartons to individual units. Keep stock in whole base units.

### Business relationships

Choose a plausible assortment for each location. Within distributor territories, assign one or two distributors to each stocked location and SKU pair. Include both exclusive and shared sourcing, including different arrangements at the same store. Active shares must total 100 percent. Use shares as expected sourcing proportions and allow actual purchases to vary.

Configure routes, positive lead times, review periods, safety stock, coverage and order multiples. Record the assumptions for initial stock and the first reviews before sufficient sales history exists.

### Customer demand

Generate dated customer requests before allocating them to distributors. Keep the following influences configurable.

- Product popularity, customer size, assortment and channel preference affect the usual order size and frequency.
- Regional seasonality, weekday patterns, Tet and other holidays affect timing. Use explicit calendar dates and document any synthetic event assumptions.
- Trends, launch dates and discontinuation dates determine how demand changes over time.
- Temporary promotions and random variation affect individual purchases. Keep promotion dates and effects available for explanation.

Include examples where a SKU sells regularly across a province but intermittently at individual stores. Preserve coverage so a day with no purchases can be distinguished from a product outside its selling period. Generate transaction lines only for actual sales.

### Distributor and warehouse operations

Run both levels together in daily date order. Use a simple historical ordering rule based on past demand, inventory position and configured policies. Document the rule and its inputs. See [simulation.md](../../simulation.md) for timing conventions.

1. Receive deliveries due today. Apply each receipt once.
2. Fulfill customer requests from distributor stock and record sell-out lines. Record requested and fulfilled quantities separately. For this first version, treat unfilled customer quantities as lost sales.
3. Review distributor stock and issue replenishment orders. Dispatch available warehouse stock against those orders. Track any unfilled quantity explicitly.
4. Review warehouse stock and order from the factory. Assume the factory can supply confirmed orders after the configured lead time.
5. Close each stock ledger and carry outstanding deliveries forward, including deliveries due after the final day.

A warehouse dispatch reduces warehouse stock on departure. Record distributor sell-in on receipt. Link both events to the same order line. Identify internal transfers through distributor ownership. Count customer sales once when measuring end demand.

### Export and reconciliation

Keep CSV writing separate from the history so future formats can reuse the same events. Use [model.md](../../model.md) for compatible names, keys, units and dates. Document any extra source fields. Use UTF-8, ISO dates and stable row ordering.

| CSV group | Required content |
|---|---|
| Master data | Products, facilities, calendar, units and SKU conversions. |
| Relationships and settings | Assortments, distributor shares, supply routes, shipping times and inventory policies. |
| Sales and stock | Sell-out and sell-in lines, opening stock, daily closing stock, distributor balances and a separate snapshot of orders still open at each cutoff. |
| Supporting evidence | Customer requests, coverage, lifecycle dates, promotions, order decisions, dispatches and receipts with traceable IDs. |
| Controls | Monthly sell-out by SKU and distributor, monthly sell-in by SKU and distributor, and month-end stock by SKU and stocking facility. |

Keep supporting evidence and controls separate from the planning inputs. Derive controls from the underlying events before CSV conversion. Reconcile both exported datasets against their controls in base units with zero tolerance. Follow [quality.md](../../quality.md) for missing coverage and signed differences.

## Reproducibility

Use a fixed default seed and stable independent random streams for names, assortments, demand and sourcing. Derive streams from stable keys. Changing the name generation logic must leave quantities unchanged. Record the seed, dates and effective settings needed to reproduce a run. Keep timestamps and machine-specific paths out of reproducible outputs.

## Review and completion

The implementer supplies the generation command and evidence for the checks below. The reviewer independently runs the command and inspects the outputs.

- Repeat the default run in separate directories and compare file hashes. Change the seed and confirm that transactions vary while business constraints still hold.
- Check IDs, references, conversions, territories, allocation shares, lifecycle boundaries and complete date coverage.
- Recalculate monthly controls from exported rows. Check daily stock conservation at both levels, continuity between days and orders in transit at the cutoff. Physical stock cannot go negative.
- Trace one shared-source SKU through customer purchases and replenishment. Show why an order was triggered, how the order multiple affected its size and when it arrived.
- Compare monthly activity for the same SKU at store and province level over the same dates. Identify a seasonal example with three complete training years and a full holdout year. Report the evidence without assuming which forecast grain will win.

The implementer must request review, resolve findings and request another review after corrections. The goal can finish only when the reviewer explicitly passes all checks for the final revision.

## Scope limits

Exclude deliberate errors, corrected deliveries, Excel, Access, monetary costing, expiry simulation and backend implementation. Leave the planning specifications unchanged. Actual AutoARIMA evaluation and policy comparison belong to the later HTTP workflows. Do not add unit tests, performance targets or extra HTTP workflows.
