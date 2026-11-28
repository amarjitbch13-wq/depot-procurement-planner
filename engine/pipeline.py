"""Reusable pipeline: workbook -> series -> forecasts -> procurement plan + KPIs.

Pure functions with no file output or multiprocessing, so the same code runs in
GitHub Actions (engine/run_pipeline.py) and in the browser (Pyodide, web/worker.js).
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd

import forecast as F
import planner as P

TEST_LEN = 6
HORIZON = 12
MIN_MONTHS = 24
OPEN_PO_WINDOW_DAYS = 90       # delayed/partial POs older than this are treated as cancelled
OVERDUE_EXTRA_DAYS = 30        # an open PO is assumed to arrive LT + 30 days after ordering

REQUIRED = {
    "Item_Master": ["Item_ID", "Item_Name", "Criticality", "Unit_Cost_INR"],
    "Depot_Master": ["Depot_ID", "Depot_Name"],
    "Monthly_Inventory": ["Month", "Item_ID", "Depot_ID", "Actual_Demand_Qty"],
    "Procurement_Transactions": ["Item_ID", "Depot_ID", "Order_Date", "Actual_Receipt_Date",
                                 "Ordered_Qty", "Received_Qty", "Procurement_Status"],
    "Latest_Stock_Snapshot": ["Item_ID", "Depot_ID", "Current_Stock_Qty", "Backorder_Qty"],
}
OPTIONAL_DEFAULTS = {
    "Item_Master": {"Category": "Unspecified", "Demand_Profile": "Unspecified", "Primary_Supplier": "-"},
    "Depot_Master": {"Region": ""},
    "Monthly_Inventory": {"Opening_Stock_Qty": np.nan, "Actual_Receipt_Qty": 0, "Unfulfilled_Demand_Qty": 0,
                          "Backorder_Qty": 0, "Closing_Stock_Qty": np.nan, "Procurement_Delay_Flag": 0},
    "Latest_Stock_Snapshot": {"Lead_Time_Days": np.nan},
}


class DatasetError(ValueError):
    pass


def load_workbook(path_or_buffer) -> dict:
    """Read and validate the workbook; returns dict of DataFrames. Raises DatasetError with readable messages."""
    try:
        xl = pd.ExcelFile(path_or_buffer)
    except Exception as e:  # noqa: BLE001
        raise DatasetError(f"Could not read the Excel file ({e}). Upload an .xlsx workbook.")
    problems = []
    missing_sheets = [s for s in REQUIRED if s not in xl.sheet_names]
    if missing_sheets:
        raise DatasetError("Missing sheet(s): " + ", ".join(missing_sheets) +
                           ". Found: " + ", ".join(xl.sheet_names))
    ds = {}
    for sheet, cols in REQUIRED.items():
        df = xl.parse(sheet)
        df.columns = [str(c).strip() for c in df.columns]
        miss = [c for c in cols if c not in df.columns]
        if miss:
            problems.append(f"Sheet '{sheet}' is missing column(s): {', '.join(miss)}")
        for c, default in OPTIONAL_DEFAULTS.get(sheet, {}).items():
            if c not in df.columns:
                df[c] = default
        ds[sheet] = df
    if problems:
        raise DatasetError("; ".join(problems))

    m = ds["Monthly_Inventory"]
    m["Month"] = pd.to_datetime(m["Month"], errors="coerce")
    if m["Month"].isna().any():
        raise DatasetError("Monthly_Inventory.Month has values that are not dates.")
    m["Actual_Demand_Qty"] = pd.to_numeric(m["Actual_Demand_Qty"], errors="coerce").fillna(0).clip(lower=0)
    m["Month"] = m["Month"].dt.to_period("M").dt.to_timestamp()
    po = ds["Procurement_Transactions"]
    for c in ["Order_Date", "Actual_Receipt_Date"]:
        po[c] = pd.to_datetime(po[c], errors="coerce")
    n_months = m["Month"].nunique()
    if n_months < MIN_MONTHS:
        raise DatasetError(f"Monthly_Inventory has {n_months} months of history; at least {MIN_MONTHS} are needed.")
    ds["Monthly_Inventory"] = m.sort_values(["Item_ID", "Depot_ID", "Month"]).reset_index(drop=True)
    return ds


def extract_series(ds: dict) -> tuple[list, list]:
    """Return (keys, demand lists) with every series aligned to the full month range (gaps filled with 0)."""
    m = ds["Monthly_Inventory"]
    months = sorted(m["Month"].unique())
    piv = m.pivot_table(index=["Item_ID", "Depot_ID"], columns="Month", values="Actual_Demand_Qty",
                        aggfunc="sum").reindex(columns=months).fillna(0)
    keys = [tuple(k) for k in piv.index]
    return keys, piv.values.tolist()


def forecast_one(y) -> dict:
    return F.evaluate_series(np.asarray(y, dtype=float), test_len=TEST_LEN, horizon=HORIZON)


def clean(o):
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating, float)):
        return None if (o != o) else round(float(o), 4)
    if isinstance(o, (pd.Timestamp,)):
        return o.isoformat()
    return o


def assemble(ds: dict, fres: dict) -> dict:
    """Combine forecasts with stock, lead times and POs into the plan, backtest and KPIs.

    fres: {(item, depot): evaluate_series result}
    """
    items, depots = ds["Item_Master"], ds["Depot_Master"]
    m, po, snap = ds["Monthly_Inventory"], ds["Procurement_Transactions"].copy(), ds["Latest_Stock_Snapshot"]

    months = sorted(m["Month"].unique())
    last_month = pd.Timestamp(months[-1])
    plan_date = last_month + pd.offsets.MonthBegin(1)
    fc_months = [(plan_date + pd.DateOffset(months=i)).strftime("%Y-%m") for i in range(HORIZON)]
    hist_months = [pd.Timestamp(x).strftime("%Y-%m") for x in months]
    n_hist = len(months)
    test_start = months[n_hist - TEST_LEN]

    po["actual_lt"] = (po["Actual_Receipt_Date"] - po["Order_Date"]).dt.days
    lt_valid = po.dropna(subset=["actual_lt"])
    lt_valid = lt_valid[lt_valid["actual_lt"] >= 0]
    lt_stats = lt_valid.groupby(["Item_ID", "Depot_ID"])["actual_lt"].agg(["mean", "std"])
    lt_global_mean = float(lt_valid["actual_lt"].mean()) if len(lt_valid) else 60.0
    lt_global_std = float(lt_valid["actual_lt"].std()) if len(lt_valid) > 1 else 10.0

    open_po = po[po["Procurement_Status"].astype(str).isin(["Delayed", "Partially Received"])
                 & (po["Order_Date"] >= plan_date - pd.Timedelta(days=OPEN_PO_WINDOW_DAYS))].copy()
    open_po["outstanding"] = pd.to_numeric(open_po["Ordered_Qty"], errors="coerce").fillna(0) - \
        pd.to_numeric(open_po["Received_Qty"], errors="coerce").fillna(0)
    open_po = open_po[open_po["outstanding"] > 0]
    open_by_key = {k: g for k, g in open_po.groupby(["Item_ID", "Depot_ID"])}

    imeta = items.drop_duplicates("Item_ID").set_index("Item_ID")
    dmeta = depots.drop_duplicates("Depot_ID").set_index("Depot_ID")
    snap_i = snap.drop_duplicates(["Item_ID", "Depot_ID"]).set_index(["Item_ID", "Depot_ID"])
    delay_rate = m[m["Month"] < test_start].groupby(["Item_ID", "Depot_ID"])["Procurement_Delay_Flag"].mean()
    delay_all = m.groupby(["Item_ID", "Depot_ID"])["Procurement_Delay_Flag"].mean()
    hist_by_key = {k: g.sort_values("Month").reset_index(drop=True) for k, g in m.groupby(["Item_ID", "Depot_ID"])}

    def num(x, default=0.0):
        try:
            v = float(x)
            return default if v != v else v
        except (TypeError, ValueError):
            return default

    rows, orders, records, backtest_rows, skipped = [], [], [], [], []
    for (item, depot), r in fres.items():
        if item not in imeta.index:
            skipped.append(f"{item}/{depot}: not in Item_Master")
            continue
        it = imeta.loc[item]
        g = hist_by_key[(item, depot)]
        if (item, depot) in snap_i.index:
            s = snap_i.loc[(item, depot)]
            stock, backorder = int(num(s["Current_Stock_Qty"])), int(num(s["Backorder_Qty"]))
            nominal_lt = num(s.get("Lead_Time_Days", np.nan), np.nan)
        else:  # fall back to the last month of history
            stock, backorder = int(num(g["Closing_Stock_Qty"].iloc[-1])), int(num(g["Backorder_Qty"].iloc[-1]))
            nominal_lt = np.nan
        if (item, depot) in lt_stats.index:
            lt_mean = float(lt_stats.loc[(item, depot), "mean"])
            lt_std = num(lt_stats.loc[(item, depot), "std"], lt_global_std)
        else:
            lt_mean = nominal_lt if nominal_lt == nominal_lt else lt_global_mean
            lt_std = lt_global_std
        crit = str(it["Criticality"])
        unit_cost = num(it["Unit_Cost_INR"])

        pipe = []
        if (item, depot) in open_by_key:
            for _, p in open_by_key[(item, depot)].iterrows():
                arr = p["Order_Date"] + pd.Timedelta(days=lt_mean + OVERDUE_EXTRA_DAYS)
                pipe.append((max(15, (arr - plan_date).days), float(p["outstanding"])))

        rmse = r["test_metrics"]["RMSE"]
        plan = P.plan_series(forecast=r["forecast"], rmse=rmse, stock=stock, backorder=backorder, criticality=crit,
                             lt_mean=lt_mean, lt_std=lt_std, unit_cost=unit_cost, pipeline=pipe, plan_date=plan_date,
                             delay_prob=num(delay_all.get((item, depot), 0.1), 0.1))

        k = n_hist - TEST_LEN
        if len(g) == n_hist:
            lt_months = max(1, math.ceil(lt_mean / P.DAYS_PER_MONTH))
            opening = num(g["Opening_Stock_Qty"][k], num(g["Closing_Stock_Qty"][k - 1]))
            bt = P.backtest_policy(actual=g["Actual_Demand_Qty"].values[k:].astype(float), test_forecast=r["test_pred"],
                                   rmse=rmse, opening_stock=opening, opening_backorder=num(g["Backorder_Qty"][k - 1]),
                                   committed_receipts=pd.to_numeric(g["Actual_Receipt_Qty"], errors="coerce").fillna(0).values[k:k + lt_months].astype(float),
                                   criticality=crit, lt_mean=lt_mean, lt_std=lt_std,
                                   delay_prob=num(delay_rate.get((item, depot), 0.1), 0.1))
            unf = pd.to_numeric(g["Unfulfilled_Demand_Qty"], errors="coerce").fillna(0)
            backtest_rows.append({
                "Item_ID": item, "Depot_ID": depot, "Criticality": crit,
                "policy_stockout_months": bt["stockout_months"], "actual_stockout_months": int((unf[k:] > 0).sum()),
                "policy_avg_backorder": round(bt["avg_backorder"], 1),
                "actual_avg_backorder": round(float(pd.to_numeric(g["Backorder_Qty"][k:], errors="coerce").fillna(0).mean()), 1),
                "policy_avg_on_hand": round(bt["avg_on_hand"], 1),
                "actual_avg_on_hand": round(float(pd.to_numeric(g["Closing_Stock_Qty"][k:], errors="coerce").fillna(0).mean()), 1),
                "unit_cost": unit_cost,
                "ctrl_months": TEST_LEN - bt["controllable_from"],
                "policy_stockout_ctrl": int(sum(bt["flags"][bt["controllable_from"]:])),
                "actual_stockout_ctrl": int((unf[k + bt["controllable_from"]:] > 0).sum()),
            })

        dep_name = str(dmeta.loc[depot, "Depot_Name"]) if depot in dmeta.index else str(depot)
        region = str(dmeta.loc[depot, "Region"]) if depot in dmeta.index else ""
        rows.append({
            "Item_ID": item, "Item_Name": str(it["Item_Name"]), "Category": str(it["Category"]), "Criticality": crit,
            "Demand_Profile": str(it["Demand_Profile"]), "Depot_ID": depot, "Depot_Name": dep_name, "Region": region,
            "Supplier": str(it["Primary_Supplier"]), "Unit_Cost_INR": unit_cost,
            "Current_Stock": stock, "Backorder": backorder,
            "Model": r["model"], "Test_MAE": round(r["test_metrics"]["MAE"], 2), "Test_RMSE": round(rmse, 2),
            "Test_MAPE": round(r["test_metrics"]["MAPE"], 1) if r["test_metrics"]["MAPE"] is not None else None,
            "Baseline_MAE": round(r["baseline_test_metrics"]["MAE"], 2),
            "Next_3M_Forecast": round(sum(r["forecast"][:3]), 1),
            **{k2: v for k2, v in plan.items() if k2 != "orders_12m"},
        })
        for o in plan["orders_12m"]:
            orders.append({"Item_ID": item, "Item_Name": str(it["Item_Name"]), "Depot_ID": depot, "Criticality": crit, **o})
        records.append({
            "item": item, "depot": depot,
            "history": [int(round(v)) for v in r["history"]],
            "test_pred": [round(v, 1) for v in r["test_pred"]],
            "forecast": [round(v, 1) for v in r["forecast"]],
            "lower90": [round(v, 1) for v in r["lower90"]],
            "upper90": [round(v, 1) for v in r["upper90"]],
            "val_mae": {k2: round(v, 2) for k2, v in r["val_mae"].items()},
            "orders": plan["orders_12m"],
        })

    if not rows:
        raise DatasetError("No item-depot series could be planned. Check that Item_IDs match across sheets.")

    plan_df = pd.DataFrame(rows)
    status_order = {"STOCKOUT NOW": 0, "STOCKOUT ≤30 DAYS": 1, "STOCKOUT BEFORE LT": 2, "ORDER NOW": 3,
                    "ORDER ≤30 DAYS": 4, "PLAN 31–90 DAYS": 5, "OK": 6}
    crit_order = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
    plan_df["_s"] = plan_df["status"].map(status_order)
    plan_df["_c"] = plan_df["Criticality"].map(crit_order).fillna(4)
    plan_df["_d"] = plan_df["days_to_order"].fillna(10 ** 6)
    plan_df = plan_df.sort_values(["_s", "_c", "_d", "recommended_order_value_inr"],
                                  ascending=[True, True, True, False]).drop(columns=["_s", "_c", "_d"])
    orders_df = pd.DataFrame(orders, columns=["Item_ID", "Item_Name", "Depot_ID", "Criticality", "order_day", "order_date",
                                              "arrival_date", "qty", "value_inr", "ip_at_order", "rop_at_order"])
    orders_df = orders_df.sort_values(["order_date", "Criticality"])
    bt_df = pd.DataFrame(backtest_rows)

    acc = plan_df.groupby("Model").agg(series=("Item_ID", "size"), MAE=("Test_MAE", "mean"),
                                       MAPE=("Test_MAPE", "mean")).round(2)
    prof = plan_df.groupby("Demand_Profile").agg(MAE=("Test_MAE", "mean"), MAPE=("Test_MAPE", "mean"),
                                                 Baseline_MAE=("Baseline_MAE", "mean")).round(2)

    def pct(a, b):
        return round(float(a) / float(b) * 100, 1) if b else None

    backtest = {"window": f"{hist_months[-TEST_LEN]} to {hist_months[-1]}",
                "controllable_window_note": "Months after the first lead time, when receipts depend on the policy's own orders"}
    if len(bt_df):
        n_obs = len(bt_df) * TEST_LEN
        by_crit = []
        for crit, d in bt_df.groupby("Criticality"):
            by_crit.append({"Criticality": crit,
                            "policy_stockout_rate_pct": pct(d.policy_stockout_months.sum(), len(d) * TEST_LEN),
                            "actual_stockout_rate_pct": pct(d.actual_stockout_months.sum(), len(d) * TEST_LEN),
                            "policy_stockout_rate_ctrl_pct": pct(d.policy_stockout_ctrl.sum(), d.ctrl_months.sum()),
                            "actual_stockout_rate_ctrl_pct": pct(d.actual_stockout_ctrl.sum(), d.ctrl_months.sum())})
        backtest.update({
            "policy_stockout_rate_pct": pct(bt_df.policy_stockout_months.sum(), n_obs),
            "actual_stockout_rate_pct": pct(bt_df.actual_stockout_months.sum(), n_obs),
            "policy_stockout_rate_ctrl_pct": pct(bt_df.policy_stockout_ctrl.sum(), bt_df.ctrl_months.sum()),
            "actual_stockout_rate_ctrl_pct": pct(bt_df.actual_stockout_ctrl.sum(), bt_df.ctrl_months.sum()),
            "policy_avg_backorder": round(bt_df.policy_avg_backorder.mean(), 2),
            "actual_avg_backorder": round(bt_df.actual_avg_backorder.mean(), 2),
            "policy_avg_inventory_value_inr": round(float((bt_df.policy_avg_on_hand * bt_df.unit_cost).sum()), 2),
            "actual_avg_inventory_value_inr": round(float((bt_df.actual_avg_on_hand * bt_df.unit_cost).sum()), 2),
            "by_criticality": by_crit,
        })

    next30 = orders_df[pd.to_datetime(orders_df["order_date"]) < plan_date + pd.Timedelta(days=30)]
    kpis = {
        "plan_date": plan_date.date().isoformat(),
        "history": f"{hist_months[0]} to {hist_months[-1]}",
        "series": len(plan_df), "items": int(plan_df["Item_ID"].nunique()), "depots": int(plan_df["Depot_ID"].nunique()),
        "status_counts": plan_df["status"].value_counts().to_dict(),
        "orders_next_30d_value_inr": round(float(next30["value_inr"].sum()), 2),
        "orders_12m_count": int(len(orders_df)), "orders_12m_value_inr": round(float(orders_df["value_inr"].sum()), 2),
        "current_inventory_value_inr": round(float((plan_df["Current_Stock"] * plan_df["Unit_Cost_INR"]).sum()), 2),
        "accuracy": {
            "MAE": round(plan_df["Test_MAE"].mean(), 2), "RMSE": round(plan_df["Test_RMSE"].mean(), 2),
            "MAPE": round(plan_df["Test_MAPE"].mean(), 2), "Baseline_MAE": round(plan_df["Baseline_MAE"].mean(), 2),
            "improvement_vs_baseline_pct": round((1 - plan_df["Test_MAE"].mean() / plan_df["Baseline_MAE"].mean()) * 100, 1),
        },
        "accuracy_by_model": acc.reset_index().to_dict(orient="records"),
        "accuracy_by_profile": prof.reset_index().to_dict(orient="records"),
        "backtest": backtest,
        "skipped": skipped,
        "assumptions": [
            f"Planning date {plan_date.date()} (day after the latest month of history).",
            "Lead time = actual Order_Date to Actual_Receipt_Date from purchase orders (mean and std per item-depot).",
            f"Open orders = outstanding qty on Delayed/Partially Received POs placed in the last {OPEN_PO_WINDOW_DAYS} days; assumed to arrive lead time + {OVERDUE_EXTRA_DAYS} days after ordering.",
            "Service level by criticality: Critical 99%, High 95%, Medium 90%, Low 85%.",
            "Safety stock = z * sqrt(LT*RMSE^2 + d^2*sigma_LT^2 + p_delay*d^2): forecast error (6-month out-of-sample RMSE), lead-time variability and historical supplier-delay risk.",
            "Order-up-to level covers lead time + 30-day review period + safety stock.",
            "Backtest applies a monthly-review order-up-to version of the policy to the last 6 months of actual demand, with supplier delays sampled at each series' historical delay rate.",
        ],
    }
    items_out = items.copy()
    depots_out = depots.copy()
    results = {"kpis": kpis, "hist_months": hist_months, "test_months": hist_months[-TEST_LEN:], "fc_months": fc_months,
               "plan": plan_df.to_dict(orient="records"), "series": records,
               "items": items_out.astype(object).where(items_out.notna(), None).to_dict(orient="records"),
               "depots": depots_out.astype(object).where(depots_out.notna(), None).to_dict(orient="records")}
    return {"results": clean(results), "plan_df": plan_df, "orders_df": orders_df, "bt_df": bt_df}


def results_json(results: dict) -> str:
    return json.dumps(results, separators=(",", ":"), default=str, ensure_ascii=False)


def results_excel(out: dict) -> bytes:
    """Excel export of the results (Summary, Reorder_Plan, Procurement_Timeline, Forecasts, Policy_Backtest)."""
    import io
    r, k = out["results"], out["results"]["kpis"]
    summary = [("Plan date", k["plan_date"]), ("History", k["history"]), ("Item-depot series", k["series"]),
               ("Forecast MAE (units/month)", k["accuracy"]["MAE"]),
               ("Baseline MAE (3-month moving average)", k["accuracy"]["Baseline_MAE"]),
               ("Improvement vs baseline %", k["accuracy"]["improvement_vs_baseline_pct"]),
               ("Orders due in 30 days (INR)", k["orders_next_30d_value_inr"]),
               ("Orders next 12 months (INR)", k["orders_12m_value_inr"]),
               ("Current inventory value (INR)", k["current_inventory_value_inr"])]
    summary += [("Status: " + s_, n) for s_, n in k["status_counts"].items()]
    fc = pd.DataFrame([{"Item_ID": s_["item"], "Depot_ID": s_["depot"], "Month": r["fc_months"][i],
                        "Forecast": s_["forecast"][i], "Lower90": s_["lower90"][i], "Upper90": s_["upper90"][i]}
                       for s_ in r["series"] for i in range(len(r["fc_months"]))])
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        pd.DataFrame(summary, columns=["Metric", "Value"]).to_excel(xw, sheet_name="Summary", index=False)
        out["plan_df"].to_excel(xw, sheet_name="Reorder_Plan", index=False)
        out["orders_df"].to_excel(xw, sheet_name="Procurement_Timeline", index=False)
        fc.to_excel(xw, sheet_name="Forecasts", index=False)
        if len(out["bt_df"]):
            out["bt_df"].to_excel(xw, sheet_name="Policy_Backtest", index=False)
    return buf.getvalue()
