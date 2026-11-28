# Defence Depot Procurement Planner – Methodology

## Data
Fully synthetic dataset: 50 components × 6 depots × 36 months (Nov-2023 to Oct-2026) = 300 monthly demand series (10,800 records). Sheets: Item_Master, Depot_Master, Monthly_Inventory, Procurement_Transactions, Latest_Stock_Snapshot. Forecast target is Actual_Demand_Qty per Item_ID and Depot_ID. 12 items have seasonal demand (peak January–March, trough July–September); 38 are non-seasonal with mild trends.

## Forecasting models
For every item-depot series the system compares ten candidate models:
- Moving Average (3) and Moving Average (6): the mean of the last 3 or 6 months, used as simple baselines.
- AR(1), AR(2): autoregressive models; demand depends on the previous one or two months.
- MA(1): moving-average error model; demand depends on the previous month's forecast error.
- ARMA(1,1): combines AR and MA terms.
- ARIMA(0,1,1), ARIMA(1,1,1): differenced models for series with drift or trend.
- SARIMA(1,0,0)(1,0,0,12) and SARIMA(0,0,1)(0,1,0,12): seasonal models with a 12-month cycle for seasonal items.

Model selection: rolling-origin validation inside the first 30 months (forecast origins at month 24 and 27). The model with the lowest mean absolute error (MAE) is chosen. It is then tested out-of-sample on the final 6 months (May–Oct 2026) and finally refitted on all 36 months to forecast the next 12 months with a 90% prediction interval.

Accuracy metrics: MAE (average absolute error in units), RMSE (penalises large errors), MAPE (percentage error). Results: average MAE 10.25 units vs 12.71 for the 3-month moving-average baseline (19% better). Gains are largest for seasonal items (MAE 12.1 vs 21.0), where SARIMA captures the winter peak.

## Inventory policy
- Lead time (LT): measured from purchase orders as Actual_Receipt_Date minus Order_Date, mean and standard deviation per item-depot (about 49 ± 10 days). Note: the dataset's Lead_Time_Days and Expected_Receipt_Date fields imply about 77–90 days and conflict with actual receipts; actual receipts are used.
- Service level by criticality: Critical 99% (z = 2.33), High 95% (z = 1.65), Medium 90% (z = 1.28).
- Safety stock (SS) = z × √(LT × RMSE² + d² × σ_LT² + p_delay × d²), where RMSE is the model's out-of-sample monthly forecast error, d the forecast monthly demand, σ_LT the lead-time standard deviation (in months) and p_delay the historical probability of a delayed delivery.
- Reorder point (ROP) = forecast demand during the lead time + safety stock.
- Inventory position (IP) = current stock − backorders + open orders. Open orders = outstanding quantity on Delayed or Partially Received POs placed in the last 90 days.
- Order rule: when IP ≤ ROP, place an order that raises IP to the order-up-to level = forecast demand over (lead time + 30-day review period) + safety stock.
- Projected stockout date: the first day the projected stock (current stock − backorders + scheduled receipts − forecast demand) falls below zero if no new order is placed.
- Order-by date: the first day IP reaches the reorder point.
- Expected shortfall before arrival: demand that cannot be met before an order placed today could arrive; it signals the need to expedite or transfer stock from another depot.

## Status categories
STOCKOUT NOW: zero stock or existing backorders. STOCKOUT ≤30 DAYS: projected to run out within 30 days; expedite or transfer. STOCKOUT BEFORE LT: runs out before a normal order can arrive. ORDER NOW: order within 7 days. ORDER ≤30 DAYS. PLAN 31–90 DAYS. OK: no order needed within 90 days.

## Backtest
The ordering policy was replayed on the last 6 months of actual demand with supplier delays sampled at each series' historical rate. In the months the policy controls (after the first lead time), stockout months fell from 29.4% (historical) to 1.4%. Average inventory value rose from about ₹24.6 Cr to ₹47.0 Cr: the historical depots ran very lean: median month-end stock was about half a month of demand, against a lead time of about seven weeks.

## Current situation (plan date 1 Nov 2026)
Most depots hold less stock than the demand expected over one lead time: 98 item-depot lines are already out of stock and 150 more will run out within 30 days. Immediate purchase orders plus expediting or inter-depot transfers are recommended for critical items.

## Limitations
Simplified monthly simulation; no budget constraints, shelf life, item substitution, minimum order quantities or inter-depot transfer modelling. Synthetic data: results show the method, not real depot behaviour.
