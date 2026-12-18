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

## Analyse your own dataset (upload on the website)
Click **Upload dataset (.xlsx)** on the website. The workbook (same 5 sheets as the sample: Item_Master, Depot_Master,
Monthly_Inventory with ≥ 24 months, Procurement_Transactions, Latest_Stock_Snapshot) is processed **entirely in the
browser**: `web/worker.js` loads Python via [Pyodide](https://pyodide.org) and runs the same `engine/pipeline.py`,
`forecast.py` and `planner.py` in 1–4 parallel web workers. The dashboard switches to the uploaded results,
**Download results (Excel)** exports the plan, and **Assistant brief** produces a file for the
**Uploaded Data Assistant** (second Dify app, https://udify.app/chat/zGbXoX5X9ojlvVKu). While an uploaded dataset is shown,
the website's chat bubble switches to that assistant: attach the brief with the paperclip and ask. The chatflow
(`dify/uploaded_data_assistant.yml`, importable via Dify → Import DSL) reads the file with a Document Extractor, keeps it
in a conversation variable for follow-up questions, and answers only from it. Nothing is sent to a server.

## Daily shortage alert agent (email)
`engine/daily_alert.py` + `.github/workflows/daily-alert.yml` run every morning at 07:47 IST. The agent reads the
plan the website is serving, decides what needs attention today (stockouts expected in the next 7 days, purchase
orders due this week, lines already out of stock, planned orders past their order-by date) and **emails** it.
It uses no AI model and no Dify credits. The website shows the same alert in the **Today's alerts** panel,
computed in the browser, so it also works for uploaded datasets.

Email setup (repository Settings → Secrets and variables → Actions → New repository secret):
- `SMTP_USER`: the Gmail address that sends the alert
- `SMTP_PASSWORD`: a 16-character Gmail **app password** for that address (Google Account → Security → 2-Step Verification → App passwords), not the normal password
- `ALERT_EMAIL_TO`: recipient address(es), comma-separated
- optional `SMTP_HOST` / `SMTP_PORT` for another mail server (default smtp.gmail.com / 465)

Without these secrets the job runs but only warns that no email was sent.
Send one now: Actions → Daily shortage alert → Run workflow. Locally: `python engine/daily_alert.py outputs/results.json --date 2026-12-18`.

## Update the built-in data
Replace the Excel file in `data/` (same sheet layout) and commit; the site and API refresh in ~4 minutes.

## Dify assistant
The Dify agent app *Depot Procurement Planning Assistant* uses the custom tool *DepotPlanner* imported from `/api/openapi.json`. Its public chat is https://udify.app/chat/MzsSVaVzmViut1jN and it is embedded on the website as a chat bubble. To point the site at another Dify app, set the repository variable `DIFY_TOKEN` (Settings → Secrets and variables → Actions → Variables) and re-run the workflow.

Live site: https://amarjitbch13-wq.github.io/depot-procurement-planner/
