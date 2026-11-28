"""End-to-end pipeline: Excel dataset -> forecasts -> reorder plan -> outputs/.

Usage:  python engine/run_pipeline.py [path/to/dataset.xlsx]
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import forecast as F  # noqa: E402
import planner as P  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "data", "Defence_Depot_Inventory_Synthetic_Dataset.xlsx")
OUT = os.path.join(ROOT, "outputs")
TEST_LEN = 6
HORIZON = 12
OPEN_PO_WINDOW_DAYS = 90       # delayed/partial POs older than this are treated as cancelled
OVERDUE_EXTRA_DAYS = 30        # an open PO is assumed to arrive LT + 30 days after ordering


def _job(args):
    key, y = args
    return key, F.evaluate_series(np.asarray(y, dtype=float), test_len=TEST_LEN, horizon=HORIZON)


def main():
    t0 = time.time()
    xl = pd.ExcelFile(DATA)
    items = xl.parse("Item_Master")
    depots = xl.parse("Depot_Master")
    m = xl.parse("Monthly_Inventory").sort_values(["Item_ID", "Depot_ID", "Month"])
    po = xl.parse("Procurement_Transactions")
    snap = xl.parse("Latest_Stock_Snapshot")

    months = sorted(m.Month.unique())
    last_month = pd.Timestamp(months[-1])
    plan_date = last_month + pd.offsets.MonthBegin(1)  # first day after the snapshot month
    fc_months = [(plan_date + pd.DateOffset(months=i)).strftime("%Y-%m") for i in range(HORIZON)]
    hist_months = [pd.Timestamp(x).strftime("%Y-%m") for x in months]
    n_hist = len(months)

    series = {k: g.Actual_Demand_Qty.values.tolist() for k, g in m.groupby(["Item_ID", "Depot_ID"])}

    # ---------- forecasting (parallel) ----------
    with ProcessPoolExecutor(max_workers=max(1, os.cpu_count() or 1)) as ex:
        fres = dict(ex.map(_job, series.items(), chunksize=8))
    print(f"forecasting done in {time.time()-t0:.0f}s")

    # ---------- lead-time statistics from purchase orders ----------
    po["actual_lt"] = (po.Actual_Receipt_Date - po.Order_Date).dt.days
    lt_stats = po.dropna(subset=["actual_lt"]).groupby(["Item_ID", "Depot_ID"]).actual_lt.agg(["mean", "std"])
    lt_global_std = po.actual_lt.std()

    # open purchase orders (outstanding qty on recent delayed / partially received POs)
    open_po = po[po.Procurement_Status.isin(["Delayed", "Partially Received"])
                 & (po.Order_Date >= plan_date - pd.Timedelta(days=OPEN_PO_WINDOW_DAYS))].copy()
    open_po["outstanding"] = open_po.Ordered_Qty - open_po.Received_Qty
    open_po = open_po[open_po.outstanding > 0]

    imeta = items.set_index("Item_ID")
    snap_i = snap.set_index(["Item_ID", "Depot_ID"])
    delay_rate = m[m.Month < months[n_hist - TEST_LEN]].groupby(["Item_ID", "Depot_ID"]).Procurement_Delay_Flag.mean()

    delay_all = m.groupby(["Item_ID", "Depot_ID"]).Procurement_Delay_Flag.mean()
    rows, orders, records, backtest_rows = [], [], [], []
    for (item, depot), y in series.items():
        r = fres[(item, depot)]
        it = imeta.loc[item]
        s = snap_i.loc[(item, depot)]
        lt_mean = float(lt_stats.loc[(item, depot), "mean"]) if (item, depot) in lt_stats.index else float(s.Lead_Time_Days)
        lt_std = lt_stats.loc[(item, depot), "std"] if (item, depot) in lt_stats.index else lt_global_std
        lt_std = float(lt_std) if pd.notna(lt_std) else float(lt_global_std)

        pipe = []
        for _, p in open_po[(open_po.Item_ID == item) & (open_po.Depot_ID == depot)].iterrows():
            arr = p.Order_Date + pd.Timedelta(days=lt_mean + OVERDUE_EXTRA_DAYS)
            day = max(15, (arr - plan_date).days)
            pipe.append((day, float(p.outstanding)))

        rmse = r["test_metrics"]["RMSE"]
        plan = P.plan_series(forecast=r["forecast"], rmse=rmse, stock=int(s.Current_Stock_Qty),
                             backorder=int(s.Backorder_Qty), criticality=it.Criticality,
                             lt_mean=lt_mean, lt_std=lt_std, unit_cost=float(it.Unit_Cost_INR),
                             pipeline=pipe, plan_date=plan_date,
                             delay_prob=float(delay_all.get((item, depot), 0.1)))

        # ---------- policy backtest on the test window ----------
        g = m[(m.Item_ID == item) & (m.Depot_ID == depot)].reset_index(drop=True)
        k = n_hist - TEST_LEN
        lt_months = max(1, math.ceil(lt_mean / P.DAYS_PER_MONTH))
        bt = P.backtest_policy(actual=g.Actual_Demand_Qty.values[k:].astype(float), test_forecast=r["test_pred"],
                               rmse=rmse, opening_stock=g.Opening_Stock_Qty[k], opening_backorder=g.Backorder_Qty[k - 1],
                               committed_receipts=g.Actual_Receipt_Qty.values[k:k + lt_months].astype(float),
                               criticality=it.Criticality, lt_mean=lt_mean, lt_std=lt_std,
                               delay_prob=float(delay_rate.get((item, depot), 0.1)))
        backtest_rows.append({
            "Item_ID": item, "Depot_ID": depot, "Criticality": it.Criticality,
            "policy_stockout_months": bt["stockout_months"], "actual_stockout_months": int((g.Unfulfilled_Demand_Qty[k:] > 0).sum()),
            "policy_avg_backorder": round(bt["avg_backorder"], 1), "actual_avg_backorder": round(float(g.Backorder_Qty[k:].mean()), 1),
            "policy_avg_on_hand": round(bt["avg_on_hand"], 1), "actual_avg_on_hand": round(float(g.Closing_Stock_Qty[k:].mean()), 1),
            "unit_cost": float(it.Unit_Cost_INR),
            "ctrl_months": TEST_LEN - bt["controllable_from"],
            "policy_stockout_ctrl": int(sum(bt["flags"][bt["controllable_from"]:])),
            "actual_stockout_ctrl": int((g.Unfulfilled_Demand_Qty[k + bt["controllable_from"]:] > 0).sum()),
        })

        row = {
            "Item_ID": item, "Item_Name": it.Item_Name, "Category": it.Category, "Criticality": it.Criticality,
            "Demand_Profile": it.Demand_Profile, "Depot_ID": depot, "Depot_Name": s.Depot_Name, "Region": s.Region,
            "Supplier": it.Primary_Supplier, "Unit_Cost_INR": float(it.Unit_Cost_INR),
            "Current_Stock": int(s.Current_Stock_Qty), "Backorder": int(s.Backorder_Qty),
            "Model": r["model"], "Test_MAE": round(r["test_metrics"]["MAE"], 2), "Test_RMSE": round(rmse, 2),
            "Test_MAPE": round(r["test_metrics"]["MAPE"], 1) if r["test_metrics"]["MAPE"] is not None else None,
            "Baseline_MAE": round(r["baseline_test_metrics"]["MAE"], 2),
            "Next_3M_Forecast": round(sum(r["forecast"][:3]), 1),
            **{k2: v for k2, v in plan.items() if k2 != "orders_12m"},
        }
        rows.append(row)
        for o in plan["orders_12m"]:
            orders.append({"Item_ID": item, "Item_Name": it.Item_Name, "Depot_ID": depot, "Criticality": it.Criticality, **o})
        records.append({
            "item": item, "depot": depot,
            "history": [int(v) for v in y],
            "test_pred": [round(v, 1) for v in r["test_pred"]],
            "forecast": [round(v, 1) for v in r["forecast"]],
            "lower90": [round(v, 1) for v in r["lower90"]],
            "upper90": [round(v, 1) for v in r["upper90"]],
            "val_mae": {k2: round(v, 2) for k2, v in r["val_mae"].items()},
            "orders": plan["orders_12m"],
        })

    plan_df = pd.DataFrame(rows)
    status_order = {"STOCKOUT NOW": 0, "STOCKOUT ≤30 DAYS": 1, "STOCKOUT BEFORE LT": 2, "ORDER NOW": 3,
                    "ORDER ≤30 DAYS": 4, "PLAN 31–90 DAYS": 5, "OK": 6}
    crit_order = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
    plan_df["_s"] = plan_df.status.map(status_order)
    plan_df["_c"] = plan_df.Criticality.map(crit_order)
    plan_df = plan_df.sort_values(["_s", "_c", "days_to_order", "recommended_order_value_inr"],
                                  ascending=[True, True, True, False]).drop(columns=["_s", "_c"])
    orders_df = pd.DataFrame(orders).sort_values(["order_date", "Criticality"])
    bt_df = pd.DataFrame(backtest_rows)

    # ---------- KPIs ----------
    acc = plan_df.groupby("Model").agg(series=("Item_ID", "size"), MAE=("Test_MAE", "mean"), MAPE=("Test_MAPE", "mean")).round(2)
    prof = plan_df.groupby("Demand_Profile").agg(MAE=("Test_MAE", "mean"), MAPE=("Test_MAPE", "mean"),
                                                 Baseline_MAE=("Baseline_MAE", "mean")).round(2)
    n_series = len(bt_df) * TEST_LEN
    kpis = {
        "plan_date": plan_date.date().isoformat(),
        "history": f"{hist_months[0]} to {hist_months[-1]}",
        "series": len(plan_df), "items": int(items.shape[0]), "depots": int(depots.shape[0]),
        "status_counts": plan_df.status.value_counts().to_dict(),
        "orders_next_30d_value_inr": round(float(orders_df[pd.to_datetime(orders_df.order_date) < plan_date + pd.Timedelta(days=30)].value_inr.sum()), 2),
        "orders_12m_count": int(len(orders_df)), "orders_12m_value_inr": round(float(orders_df.value_inr.sum()), 2),
        "current_inventory_value_inr": round(float((plan_df.Current_Stock * plan_df.Unit_Cost_INR).sum()), 2),
        "accuracy": {
            "MAE": round(plan_df.Test_MAE.mean(), 2), "RMSE": round(plan_df.Test_RMSE.mean(), 2),
            "MAPE": round(plan_df.Test_MAPE.mean(), 2), "Baseline_MAE": round(plan_df.Baseline_MAE.mean(), 2),
            "improvement_vs_baseline_pct": round((1 - plan_df.Test_MAE.mean() / plan_df.Baseline_MAE.mean()) * 100, 1),
        },
        "accuracy_by_model": acc.reset_index().to_dict(orient="records"),
        "accuracy_by_profile": prof.reset_index().to_dict(orient="records"),
        "backtest": {
            "window": f"{hist_months[-TEST_LEN]} to {hist_months[-1]}",
            "policy_stockout_rate_pct": round(bt_df.policy_stockout_months.sum() / n_series * 100, 1),
            "actual_stockout_rate_pct": round(bt_df.actual_stockout_months.sum() / n_series * 100, 1),
            "controllable_window_note": "Months after the first lead time, when receipts depend on the policy's own orders",
            "policy_stockout_rate_ctrl_pct": round(bt_df.policy_stockout_ctrl.sum() / bt_df.ctrl_months.sum() * 100, 1),
            "actual_stockout_rate_ctrl_pct": round(bt_df.actual_stockout_ctrl.sum() / bt_df.ctrl_months.sum() * 100, 1),
            "policy_avg_backorder": round(bt_df.policy_avg_backorder.mean(), 2),
            "actual_avg_backorder": round(bt_df.actual_avg_backorder.mean(), 2),
            "policy_avg_inventory_value_inr": round(float((bt_df.policy_avg_on_hand * bt_df.unit_cost).sum()), 2),
            "actual_avg_inventory_value_inr": round(float((bt_df.actual_avg_on_hand * bt_df.unit_cost).sum()), 2),
            "by_criticality": bt_df.groupby("Criticality").apply(lambda d: pd.Series({
                "policy_stockout_rate_pct": round(d.policy_stockout_months.sum() / (len(d) * TEST_LEN) * 100, 1),
                "actual_stockout_rate_pct": round(d.actual_stockout_months.sum() / (len(d) * TEST_LEN) * 100, 1),
                "policy_stockout_rate_ctrl_pct": round(d.policy_stockout_ctrl.sum() / d.ctrl_months.sum() * 100, 1),
                "actual_stockout_rate_ctrl_pct": round(d.actual_stockout_ctrl.sum() / d.ctrl_months.sum() * 100, 1)}),
                include_groups=False).reset_index().to_dict(orient="records"),
        },
        "assumptions": [
            f"Planning date {plan_date.date()} (day after the latest stock snapshot).",
            "Lead time = actual Order_Date to Actual_Receipt_Date from purchase orders (mean and std per item-depot).",
            f"Open orders = outstanding qty on Delayed/Partially Received POs placed in the last {OPEN_PO_WINDOW_DAYS} days; assumed to arrive lead time + {OVERDUE_EXTRA_DAYS} days after ordering.",
            "Service level by criticality: Critical 99%, High 95%, Medium 90%.",
            "Safety stock = z * sqrt(LT*RMSE^2 + d^2*sigma_LT^2 + p_delay*d^2): forecast error (6-month out-of-sample RMSE), lead-time variability and historical supplier-delay risk.",
            "Order-up-to level covers lead time + 30-day review period + safety stock.",
            "Backtest applies a monthly-review order-up-to version of the policy to the last 6 months of actual demand, with supplier delays sampled at each series' historical delay rate.",
        ],
    }

    os.makedirs(OUT, exist_ok=True)
    plan_df.to_csv(os.path.join(OUT, "reorder_plan.csv"), index=False)
    orders_df.to_csv(os.path.join(OUT, "procurement_timeline.csv"), index=False)
    bt_df.to_csv(os.path.join(OUT, "policy_backtest.csv"), index=False)
    fc_rows = [{"Item_ID": rec["item"], "Depot_ID": rec["depot"], "Month": fc_months[i], "Forecast": rec["forecast"][i],
                "Lower90": rec["lower90"][i], "Upper90": rec["upper90"][i]} for rec in records for i in range(HORIZON)]
    pd.DataFrame(fc_rows).to_csv(os.path.join(OUT, "forecasts.csv"), index=False)

    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        if isinstance(o, (np.integer,)):
            return int(o)
        if isinstance(o, (np.floating, float)):
            return None if (o != o) else round(float(o), 4)
        return o

    results = {"kpis": kpis, "hist_months": hist_months, "test_months": hist_months[-TEST_LEN:], "fc_months": fc_months,
               "plan": plan_df.to_dict(orient="records"), "series": records,
               "items": items.to_dict(orient="records"), "depots": depots.to_dict(orient="records")}
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(clean(results), f, separators=(",", ":"), default=str)
    print(json.dumps(clean(kpis), indent=1, default=str))
    print(f"total {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
