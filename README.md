# Predictive Inventory Shortage Detection & Procurement Planning System for Defence Depots

Forecasts monthly demand for every component at every depot, detects upcoming shortages, and plans
reorder points and purchase-order timing. A Dify assistant answers questions on top of it.
**All data is synthetic.**

## How it works
1. `data/Defence_Depot_Inventory_Synthetic_Dataset.xlsx` – inventory history (50 items × 6 depots × 36 months), POs, stock snapshot.
2. `engine/forecast.py` – for each of the 300 item-depot series, compares Moving Average (3/6), AR(1), AR(2), MA(1), ARMA(1,1), ARIMA(0,1,1), ARIMA(1,1,1) and two SARIMA models; selects by rolling-origin validation, tests on the last 6 months, forecasts 12 months with 90% intervals.
3. `engine/planner.py` – safety stock (by criticality service level), reorder point, inventory position, projected stockout date, order-by date, order quantity, 12-month procurement timeline, and a backtest of the policy.
4. `engine/run_pipeline.py` – runs everything → `outputs/`.
5. `engine/export_static.py` – builds the website and a static JSON API (`/api/...`) + OpenAPI schema for Dify.
6. `.github/workflows/deploy.yml` – on every push (e.g. a new dataset in `data/`) re-runs the models and publishes to GitHub Pages.
7. `dify/` – assistant instructions and knowledge-base document. `api/main.py` – optional FastAPI server version.

## Update the data
Replace the Excel file in `data/` (same sheet layout) and commit; the site and API refresh in ~3 minutes.

## Connect the Dify chatbot to the website
Repository Settings → Secrets and variables → Actions → Variables: set `DIFY_TOKEN` (from Dify → Publish → Embed) and re-run the workflow.
