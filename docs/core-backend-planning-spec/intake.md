# File intake and mapping

## Read a delivery

Accept one file per upload. Return a manifest with format, content hash, available parts, headers, sample rows, row count when known and parse warnings. A part is a CSV file, sheet or Access table. Let callers select multiple parts and map them independently. Preserve the original bytes. A failed read must leave the current dataset version unchanged.

- **CSV.** Detect a byte order mark, try strict UTF-8, then offer a detected encoding for confirmation. Support encoding, delimiter, quote, header row, decimal and thousands separator overrides. Respect quoted delimiters, embedded newlines and escaped quotes. Report malformed records with line numbers. Do not silently substitute broken characters.
- **Excel.** Read `.xlsx` with openpyxl and `.xls` with xlrd. List sheets and visibility. Allow a sheet, range, header rows and first data row. Expand merged cells within selected headers only. Join header levels with an underscore. For merged data cells, preserve blanks and offer an explicit fill-down operation. Honor workbook date systems. Read cached formula values and flag missing caches. Never execute macros or formulas.
- **Access.** Read `.mdb` and `.accdb` with MDB Tools. Enumerate user tables with `mdb-tables -1`, inspect column metadata and export selected tables with `mdb-export`. Use a subprocess argument list, a generated local filename, exact manifest table names, a timeout and bounded output. Use ISO date and datetime formats, a distinct null marker checked for collisions and a quoting-aware CSV reader. Preserve names with spaces and Unicode. Report locked, encrypted or unsupported files and unsupported field types explicitly.

Limit upload size, expanded workbook size, rows, columns and processing time using deployment settings. Reject invalid signatures and empty selections. Use a generated internal column ID for duplicate headers and require disambiguation before mapping.

Keep source file ID, part, original heading and record position. Use one-based worksheet rows, CSV record and starting line, and Access primary key or export row ordinal within the immutable import. Preserve raw strings such as `0007`. For numeric Excel identifiers with a zero mask, retain display text and the underlying value. Keep parse failures distinguishable from missing cells.

## Profile before changing data

For each part, return row count, candidate types and parse rates, null and distinct counts, example values, minimum, maximum and duplicate key counts. Use a bounded sample for previews and label its size. Recompute final checks on the full selected version.

For a proposed grain, join product and facility attributes and retain unmatched rows in the exception report. Group by the requested dimensions and period. Show the following for each series and the selection overall.

- First and last observed dates, requested window, expected periods, observed periods, explicitly zero periods, missing dates, negative quantities and total volume.
- Coverage equals distinct observed periods divided by expected periods in the inclusive window. Use the same window across candidate grains. A brand period with one reporting SKU counts as observed. Also report contributing versus expected active SKU counts so partial reporting remains visible.
- Flag pairs with no positive sales in the configured recent window as potentially inactive. Report their volume separately. Exclude them only through an explicit operation.
- Show examples of duplicate rows, missing references and losses from a proposed join. A many-to-one lookup that multiplies rows blocks the operation.

## Map columns and tables

A mapping has a source part, target table, declared source grain, ordered column bindings, keys and optional lookups. Suggest exact names and saved aliases first. Normalize case, whitespace and punctuation for matching only. Return ambiguous and unmapped columns with examples. Keep unused columns in the raw version.

```json
{
  "part": "Sales",
  "target": "fact_sales_out",
  "source_grain": ["Invoice", "Line"],
  "columns": [
    {"source":"Invoice","target":"sale_id","type":"string"},
    {"source":"Line","target":"line_id","type":"string"},
    {"source":"Sold","target":"date","type":"date","format":"%d/%m/%Y"},
    {"source":"SKU","target":"product_id","type":"string"},
    {"source":"Outlet","target":"customer_id","type":"string"},
    {"source":"Dealer","target":"distributor_id","type":"string"},
    {"source":"Qty","target":"quantity","type":"decimal","thousands":","},
    {"source":"UOM","target":"unit","type":"string"}
  ]
}
```

- Combine customer, distributor and facility lists into `dim_facility`. Assign role from the approved mapping. Resolve conflicting IDs explicitly and persist the source-to-canonical ID mapping.
- Build `fact_demand` from sales out grouped by period, customer, product and normalized unit. Sum quantity, gross and net values separately. Convert currency first or report mixed currencies. Preserve unknown amounts. Direct demand takes its own input role. Never add both sources together.
- Build `fact_distributor_balance` by separately aggregating sales in, sales out and closing snapshots to distributor, product, period and unit. Use the distributor side of each sale. Select the last applicable snapshot. Full-join the three aggregates and flag missing components.
- Build `fact_product_value` from effective-dated price and cost columns. Unpivot each value type. Use the selected date, facility, product, unit and currency to look up a price. Multiply quantity by price or divide value by a positive price. Label derived values.
- Expose a dependency report. Missing product attributes block the affected grouping. Missing snapshots block stock projection unless a prior balance and all subsequent flows allow reconstruction. Missing prices block valuation only. Missing routes block order sourcing.

## Reusable transformations

Represent steps as an ordered list of operation name, columns, typed parameters and optional row predicate. Allow only registered operations. Save their versions. Each operation returns a new frame, source lineage and row-level changes.

- Trim whitespace, normalize explicitly selected empty tokens such as `n/a`, `--` and `?`, rename, cast, parse numbers and dates, split or combine columns, fill down, filter, deduplicate by approved keys and aggregate. Do not apply token replacement globally to IDs.
- Convert units with `quantity * source_factor / target_factor`. The base unit has factor 1. Convert money at the transaction date. Keep raw quantity, unit and rate in the change record.
- Apply product replacements as of a chosen planning date. Follow active links to the final successor, multiply factors, reject cycles and aggregate once. Preserve original codes in lineage. Do not combine predecessor and successor histories without confirmation.
- Estimate distributor shares from positive sales out over a chosen window. Divide each distributor's volume by customer-product total and multiply by 100. A zero denominator creates an open item. Retain supplied shares as a separate option.

Apply the [change and approval protocol](quality.md) to every persisted mapping and transformation.
