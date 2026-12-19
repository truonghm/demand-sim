# Demand sim

## Backend

It's a planning backend for a supply chain team. It turns a client's raw files into checked data, forecasts demand from that data, and simulates how much stock to order under different policies. Its main strength is **traceability**: a planner can follow a number back to the source row and see who approved each change.

### What a planner can do

1. **Prepare data:** upload CSV, Excel or Access files, map their columns, find errors, and preview a correction before applying it. Changes that affect business meaning also need a planner's approval.
2. **Forecast and compare:** forecast demand, split it by customer and day, then compare two stock policies on identical inputs. In the demo, raising distributor safety stock from 4 to 8 days led to 82,536 more units ordered.
3. **Add the next delivery:** reuse the saved setup, reject bad data such as backdated sales, and add the corrected file without changing the original version.

### How it's built

| Part | Role |
|---|---|
| `planning-api/` | The FastAPI web service, data checks, approvals, storage and background worker |
| `packages/forecasting/` | Demand preparation, forecasting, accuracy checks and allocation |
| `packages/simulation/` | Daily stock, orders, shortages and costs |

PostgreSQL stores the records and approvals, Garage stores the files and data tables, and Redis passes long-running jobs to the worker. Data versions are never overwritten. The forecasting and simulation packages also work on their own in Python, without the web service.
