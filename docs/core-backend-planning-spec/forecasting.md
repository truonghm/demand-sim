# Forecasting package

## Public contract

Expose `analyze_grain`, `prepare_demand`, `adjust_events`, `forecast`, `evaluate` and `disaggregate`. Each accepts a Polars frame and typed settings, plus reference frames where needed. Return named frames and diagnostics. A caller can start with prepared demand, raw mapped history or an external forecast for allocation.

Use the latest stable Nixtla StatsForecast release at implementation time. Version 2.1.1 was the reference for this design. Lock and record the resolved version. Use real `AutoARIMA` for the primary method. Keep library column names private to the package.

```json
{
  "date_column":"date", "target_column":"quantity",
  "group_by":["product_id"],
  "frequency":"month", "horizon":3, "method":"auto_arima",
  "season_length":12, "prediction_intervals":[80,95],
  "missing_policy":"error", "negative_policy":"error",
  "fallback":"naive", "nonnegative":true
}
```

Required settings are group_by, frequency and positive horizon. Default date and target columns, method and policies are shown above. Default intervals are empty and season length is 1 unless specified. Require a positive integer season length. Use day, week, month, quarter or year with period-start output dates. Require a consistent unit within a series. Require a common last observed period or an explicit cutoff and missing policy.

## Prepare and inspect

1. Join requested dimension attributes with many-to-one validation. Reject null group keys. Normalize units, align dates and sum quantities at the requested grain. Keep an observed mask and the coverage evidence from [intake](intake.md).
2. If events are selected, run this adjustment before the aggregation in step 1. Work at the original customer-product grain. For an additive uplift subtract the incremental quantity. For a percent uplift divide by `1 + value/100`. Reject values at or below -100 percent and overlapping adjustments without an explicit order. Save observed minus baseline as adjustment quantity. Keep both series available.
3. Create a complete period grid. Missing periods default to an error. Allow explicit zero fill or exclusion of incomplete series. Preserve the original mask. A recorded zero remains observed. For negative totals allow error, keep, or clip to zero with impact totals. Apply approved policies only.
4. Return a linear trend slope per period, lag correlation at the requested season length when at least two cycles exist, and deviations from the preceding 3 and 6 observed periods. Flag deviations exceeding 3 prior standard deviations when variance is positive. For a constant prior window flag a changed value separately. Return unavailable for insufficient evidence. These are diagnostics.
5. Build a reversible lookup from group values and unit to a unique series ID. Pass `unique_id`, `ds`, `y` to StatsForecast. Map day, Monday week, month, quarter and year to `D`, `W-MON`, `MS`, `QS-JAN` and `YS-JAN`. Sort by series and time. Reject duplicate timestamps after preparation.

## Fit and return

- `auto_arima` uses `AutoARIMA(season_length=m)` and `StatsForecast.forecast` with horizon and requested confidence levels. If fewer than two seasonal cycles are available, use a nonseasonal fit and report the change. For fewer than 4 points or a failed fit, use the configured fallback or report failure. A data contract error never triggers fallback.
- `naive` repeats the last observation. `seasonal_naive` repeats the last full cycle. `moving_average` repeats the mean of the last configured window, default 3. Require sufficient observations for the requested window. Only allow `naive` or `error` as fallback.
- Return one `fact_forecast` row per successful series per future period starting immediately after cutoff. Restore original dimensions and unit. Use `forecast_quantity`, `method_used`, `lower_80`, `upper_80` and equivalent requested levels. Return null bounds with a warning when unavailable. If nonnegative output is selected, clamp negative quantities and bounds to zero and record the adjustment.
- Return diagnostics per series including training dates, row count, requested and actual method, actual season length, imputed count, warnings and failures. A failed series must remain visible. Fail the job if no series succeeds.

## Evaluate and compare

Hold out the final `h` observed calendar periods. Train only through the prior cutoff. Fit transformations, allocation weights and outlier statistics using training data alone. Report missing actuals and exclude them from scoring. For different planning grains, align predictions to the same evaluation grain and horizon first. Show the evaluated volume and sample count.

Let `e = prediction - actual`. Compute MAE as mean absolute error and RMSE as square root of mean squared error. Report percentage metrics on a 0 to 100 scale for a ratio of 0 to 1.

- MAPE is 100 times mean absolute error divided by absolute actual, calculated as individual ratios excluding zero actuals. Return null if none qualify.
- SMAPE is the mean of `200 * abs(e) / (abs(actual) + abs(prediction))`. A zero pair contributes zero.
- WMAPE is `100 * sum(abs(e)) / sum(abs(actual))`. Return null when total actual magnitude is zero.

Compute overall metrics from pooled observations. Include the naive benchmark alongside the selected method.

## Allocate a forecast

Accept parent forecast rows, target child keys, a weight source and target dates. Use supplied shares or positive historical volume shares within each parent over an explicit lookback. For a zero denominator require approved equal weights or report unresolved. Normalize accepted shares to sum to one. Distribute across calendar days uniformly or by historical weekday weights normalized over actual dates in the period.

Multiply parent quantity by child and day weights. For whole units floor allocations and distribute remaining units by descending fractional remainder with date and child ID as stable tie breakers. For decimal units apply the same procedure at the declared precision. Verify conservation per parent before returning daily demand. Preserve the parent key and allocation method in lineage.
