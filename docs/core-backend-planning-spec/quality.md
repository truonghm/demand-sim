# Validation, changes and reconciliation

## Standard checks

Run structure checks on raw input, relationship checks on a mapped preview and planning checks on selected versions. Skip irrelevant rules with a reason. Mark a rule blocked when a required dependency is unavailable. A skipped or blocked rule cannot count as a pass.

Use `format` when the intended interpretation is unambiguous. Use `meaning` when a business decision is required. Ambiguous dates, units, identifiers and missing values override a format default. All checks below are errors.

| Code | Default category | Failure condition |
|---|---|---|
| E01 | format | A required column has no binding or approved derivation. |
| E02 | format | A nonempty value fails its declared type or enum. |
| E03 | format | A required cell is blank after approved normalization. |
| E04 | format | A date fails the declared calendar format. |
| E05 | format | Month is outside 1 through 12 or year outside 1900 through 2100. |
| E06 | meaning | A declared key repeats. Report every affected source row. |
| E07 | meaning | A referenced product is absent. |
| E08 | meaning | A customer or distributor is missing or has the wrong role. |
| E09 | meaning | A route has unknown endpoints, a customer as origin, a self-link or ambiguous priority. |
| E10 | meaning | Active shares by customer and product total outside 99.99 to 100.01 inclusive, or one share is outside 0 to 100. Check at every effective boundary. |
| E11 | meaning | In append mode, an incoming period predates the latest loaded period for that series. Equal periods require a duplicate check. |

Also check configured units, conversion factors and domain constraints from the model before calculation.

Return code, severity, category, affected operation, table, column, source row refs, bad value, expected condition, count, up to 20 examples, plain-language explanation and suggested resolution. Persist all failures for pagination. Report counts by rule and distinct affected rows. A row can fail multiple checks. Keep unresolved business questions with their planning impact.

## Change and approval protocol

1. Run each proposal on an isolated copy of selected versions. Return preview ID, input hashes, settings hash, rows before and after, changed, removed and added counts, matched examples, totals by unit and currency, and validation differences. For aggregation retain a source-to-output membership map. Distinguish merged rows from discarded rows.
2. Require technical approval for the exact mapping or transformation revision before applying it to planning data. Require planner confirmation for meaning changes, including assumed units, missing-period treatment, returns, allocation, defaults and product replacement. Record role, reviewer, timestamp, decision, scope, notes and preview hash. Use explicit demo identities.
3. Recheck versions and hashes. Reject stale previews or incomplete approvals. Publish a new version only if the recomputed output matches the preview. Keep old versions available. Repeating apply returns the existing result. Validation-only requests never advance a dataset version.
4. Allow work on intermediate versions with issues. Block the affected planning operation until required checks pass. Label diagnostic experiments on a subset with exclusions and totals. Never label them as a completed full run.

## Control totals

A control specifies a measure, time window, optional dimension filters, unit or currency, expected amount and absolute tolerance. Resolve all filters against the selected version. Compare at the same grain, period and valuation basis. Default tolerance is zero for quantities and one minor currency unit for money. Reject negative tolerances.

- `delta = actual - expected`. Pass when `abs(delta) <= tolerance`. Report the signed delta, matching row count and contributing keys. No matched rows or incomplete measure coverage means unresolved, even if the expected amount is zero.
- Show sales quantity before and after each change. Include gross and net values when available. Mark missing values as unavailable. For unit conversions include totals in a common base unit. Never sum incompatible units or currencies.
- Compare allocated child forecasts with their parent totals. Check distributor stock with `closing = previous_closing + sales_in - sales_out` for periods without adjustments. Reconstruct a missing close only with a known opening and complete flows. Record the derivation and flag discrepancies.
- Report internal checks separately from planner-supplied controls. Require all requested controls to pass for a reconciled result. If none were supplied, report `no_controls`.

## Later deliveries

Save source signatures, grain, mappings, approved steps, rule versions, examples and notes in a client profile. Compare the next delivery with the saved signature and last accepted period. Reuse unchanged approved rules within their recorded scope. Show new columns, missing columns, type changes, unknown products and missing historical references. Stop only affected operations. Never infer that a missing product was discontinued.

For the [demo sales append](testing.md#workflow-c--process-the-next-delivery), check each incoming sale against the latest accepted month for its customer, product and normalized base unit. Check transaction keys across both deliveries. A failed delivery leaves the accepted history unchanged. Validate the corrected incoming file against that same history. Once reconciled and approved, append it once as a new version.

Historical replacement is separate from the demo sequence. For a correction to an already accepted period, use explicit `replace_period` mode with a declared scope. Show removed and inserted rows, revalidate, reconcile and rerun affected forecasts and simulations against the new versions. Keep earlier runs reproducible. New mappings and changes in meaning require fresh decisions. A new approved configuration must work without a deployment.
