"""Reorder-point and procurement-timeline planner.

Inputs per Item x Depot: monthly demand forecast, forecast error (RMSE), current
stock, backorders, open purchase orders and lead-time statistics.
Outputs: safety stock, reorder point, projected stockout date, order-by date,
recommended order quantity and a 12-month procurement timeline.
"""
from __future__ import annotations

import math
import numpy as np
import pandas as pd

DAYS_PER_MONTH = 30.4375
SERVICE_LEVEL = {"Critical": 0.99, "High": 0.95, "Medium": 0.90, "Low": 0.85}
Z = {0.99: 2.326, 0.95: 1.645, 0.90: 1.282, 0.85: 1.036}
REVIEW_DAYS = 30  # order-up-to covers lead time + one review period


def daily_demand(forecast_months: list[float], start: pd.Timestamp, days: int) -> np.ndarray:
    """Spread monthly forecast evenly over calendar days, starting at `start`."""
    out = np.zeros(days)
    d = 0
    month_start = start
    for f in forecast_months:
        nxt = month_start + pd.offsets.MonthBegin(1)
        ndays = (nxt - month_start).days
        take = min(ndays, days - d)
        out[d:d + take] = f / ndays
        d += take
        month_start = nxt
        if d >= days:
            break
    if d < days:  # extend with the last month's rate
        out[d:] = out[d - 1] if d else 0
    return out


def plan_series(*, forecast, rmse, stock, backorder, criticality, lt_mean, lt_std,
                unit_cost, pipeline, plan_date: pd.Timestamp, delay_prob: float = 0.0,
                horizon_days: int = 365) -> dict:
    """pipeline: list of (arrival_day_offset, qty) for open orders."""
    sl = SERVICE_LEVEL.get(criticality, 0.95)
    z = Z[sl]
    total_days = horizon_days + int(lt_mean) + REVIEW_DAYS + 60
    dd = daily_demand(forecast, plan_date, total_days)
    cum = np.concatenate([[0.0], np.cumsum(dd)])  # cum[t] = demand in [0, t)

    lt = max(1, int(round(lt_mean)))
    lt_m = lt_mean / DAYS_PER_MONTH
    d_m = float(np.mean(forecast[: max(1, math.ceil(lt_m))]))
    # forecast error over LT + lead-time variability + risk of a ~1-month supplier delay
    sigma = math.sqrt(lt_m * rmse ** 2 + (d_m ** 2) * (lt_std / DAYS_PER_MONTH) ** 2 + delay_prob * d_m ** 2)
    ss = z * sigma

    def rop(t):
        return cum[t + lt] - cum[t] + ss

    def order_up_to(t):
        return cum[t + lt + REVIEW_DAYS] - cum[t] + ss

    # ---- simulate the next `horizon_days` with the (s, S) policy ----
    on_hand = stock - backorder  # net stock (negative = backordered)
    arrivals: dict[int, float] = {}
    for day, q in pipeline:
        arrivals[max(0, int(day))] = arrivals.get(max(0, int(day)), 0) + q
    on_order = sum(q for _, q in pipeline)
    orders, stockout_day_no_action, first_order = [], None, None

    # projected stockout if NO new orders are placed (existing pipeline only)
    net = stock - backorder
    for t in range(horizon_days):
        net += sum(q for d, q in pipeline if int(d) == t)
        net -= dd[t]
        if net < 0 and stockout_day_no_action is None and (t > 0 or stock - backorder >= 0):
            stockout_day_no_action = t
            break
    if stock - backorder < 0 or stock == 0:
        stockout_day_no_action = 0

    shortage_days = 0
    for t in range(horizon_days):
        if t in arrivals:
            on_hand += arrivals.pop(t)
        ip = on_hand + sum(arrivals.values())
        if ip <= rop(t):
            qty = math.ceil(max(0.0, order_up_to(t) - ip))
            if qty > 0:
                arr = t + lt
                arrivals[arr] = arrivals.get(arr, 0) + qty
                o = {"order_day": t, "order_date": (plan_date + pd.Timedelta(days=t)).date().isoformat(),
                     "arrival_date": (plan_date + pd.Timedelta(days=arr)).date().isoformat(),
                     "qty": qty, "value_inr": round(qty * unit_cost, 2),
                     "ip_at_order": round(ip, 1), "rop_at_order": round(rop(t), 1)}
                orders.append(o)
                if first_order is None:
                    first_order = o
        on_hand -= dd[t]
        if on_hand < 0:
            shortage_days += 1

    stockout_date = None
    if stockout_day_no_action is not None:
        stockout_date = (plan_date + pd.Timedelta(days=stockout_day_no_action)).date().isoformat()
    ip0 = stock - backorder + sum(q for _, q in pipeline)
    unavoidable = stockout_day_no_action is not None and stockout_day_no_action < lt
    # net stock just before a new order placed today could arrive
    net_at_lt = stock - backorder + sum(q for d, q in pipeline if d < lt) - cum[lt]
    exp_shortfall = max(0.0, -net_at_lt)

    od = first_order["order_day"] if first_order else None
    dts = stockout_day_no_action
    if dts is not None and dts == 0:
        status = "STOCKOUT NOW"            # already at zero / backordered
    elif dts is not None and dts <= 30:
        status = "STOCKOUT ≤30 DAYS"       # expedite / inter-depot transfer
    elif unavoidable and exp_shortfall > 0:
        status = "STOCKOUT BEFORE LT"      # normal order cannot arrive in time
    elif od is not None and od <= 7:
        status = "ORDER NOW"
    elif od is not None and od <= 30:
        status = "ORDER ≤30 DAYS"
    elif od is not None and od <= 90:
        status = "PLAN 31–90 DAYS"
    else:
        status = "OK"
    action = {
        "STOCKOUT NOW": "Expedite / inter-depot transfer now and place order immediately",
        "STOCKOUT ≤30 DAYS": "Expedite or transfer stock; place order immediately",
        "STOCKOUT BEFORE LT": "Place order immediately; consider partial expedite",
        "ORDER NOW": "Raise purchase order this week",
        "ORDER ≤30 DAYS": "Raise purchase order by order-by date",
        "PLAN 31–90 DAYS": "Schedule procurement",
        "OK": "No action",
    }[status]

    return {
        "service_level": sl, "z": z,
        "lead_time_days": round(lt_mean, 1), "lead_time_std_days": round(lt_std, 1),
        "demand_during_lt": round(cum[lt], 1),
        "safety_stock": math.ceil(ss), "reorder_point": math.ceil(rop(0)),
        "inventory_position": round(ip0, 1), "open_order_qty": int(sum(q for _, q in pipeline)),
        "projected_stockout_date": stockout_date,
        "days_to_stockout": stockout_day_no_action,
        "order_by_date": first_order["order_date"] if first_order else None,
        "days_to_order": od,
        "recommended_order_qty": first_order["qty"] if first_order else 0,
        "recommended_order_value_inr": first_order["value_inr"] if first_order else 0.0,
        "expected_arrival_date": first_order["arrival_date"] if first_order else None,
        "expected_shortfall_before_arrival": math.ceil(exp_shortfall),
        "status": status,
        "action": action,
        "orders_12m": orders,
        "projected_shortage_days_with_plan": shortage_days,
    }


def backtest_policy(*, actual, test_forecast, rmse, opening_stock, opening_backorder,
                    committed_receipts, criticality, lt_mean, lt_std, delay_prob, seed=7):
    """Monthly simulation of the ROP policy over the test window using actual demand.

    committed_receipts: receipts already in the pipeline at the start of the test
    window (taken from history for the first months within one lead time).
    """
    rng = np.random.default_rng(seed)
    z = Z[SERVICE_LEVEL.get(criticality, 0.95)]
    lt_m = lt_mean / DAYS_PER_MONTH
    lt_months = max(1, math.ceil(lt_m))
    n = len(actual)
    fc = list(test_forecast) + [test_forecast[-1]] * (lt_months + 2)
    # periodic (monthly) review: protection interval = effective lead time + 1 review month
    prot = lt_months + 1
    d_m = float(np.mean(fc[:prot]))
    sigma = math.sqrt(prot * rmse ** 2 + (d_m ** 2) * (lt_std / DAYS_PER_MONTH) ** 2 + delay_prob * d_m ** 2)
    ss = z * sigma
    on_hand, back = float(opening_stock), float(opening_backorder)
    arrivals = {i: float(q) for i, q in enumerate(committed_receipts)}
    stockout_months, backorder_total, inv, flags = 0, 0.0, [], []
    for t in range(n):
        on_hand += arrivals.pop(t, 0.0)
        ip = on_hand - back + sum(v for k, v in arrivals.items() if k > t)
        S = sum(fc[t:t + prot]) + ss  # order-up-to level
        if ip < S:
            q = math.ceil(S - ip)
            arr = t + lt_months + (1 if rng.random() < delay_prob else 0)
            arrivals[arr] = arrivals.get(arr, 0.0) + q
        need = actual[t] + back
        served = min(on_hand, need)
        on_hand -= served
        unfilled_now = max(0.0, actual[t] - max(0.0, served - back))
        back = need - served
        flags.append(int(unfilled_now > 0))
        if unfilled_now > 0:
            stockout_months += 1
        backorder_total += back
        inv.append(on_hand)
    return {"stockout_months": stockout_months, "avg_backorder": backorder_total / n,
            "avg_on_hand": float(np.mean(inv)), "flags": flags,
            "controllable_from": lt_months}
