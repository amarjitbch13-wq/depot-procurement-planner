"""Export the dashboard + a static JSON API (for GitHub Pages) from outputs/results.json.

Usage: python engine/export_static.py <site_dir> <public_base_url>
Static API layout (all GET, JSON):
  /api/summary.json
  /api/depot-summary.json
  /api/alerts/{depot}/{criticality}.json        depot = ALL|DPT-01..DPT-06, criticality = all|critical|high|medium
  /api/item/{item_id}/{depot}.json              item_id = COMP-001..COMP-050, depot = ALL|DPT-01..DPT-06
  /api/procurement/{depot}/{month}.json         month = YYYY-MM (12 planning months)
  /api/openapi.json                             OpenAPI 3.0 schema for the Dify custom tool
"""
from __future__ import annotations

import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "site")
BASE = (sys.argv[2] if len(sys.argv) > 2 else "https://example.github.io/repo").rstrip("/")
RESULTS = os.path.join(ROOT, "outputs", "results.json")

PLAN_FIELDS = ["Item_ID", "Item_Name", "Category", "Criticality", "Depot_ID", "Depot_Name", "Current_Stock",
               "Backorder", "open_order_qty", "Next_3M_Forecast", "lead_time_days", "safety_stock", "reorder_point",
               "projected_stockout_date", "days_to_stockout", "order_by_date", "recommended_order_qty",
               "recommended_order_value_inr", "expected_arrival_date", "expected_shortfall_before_arrival",
               "status", "action", "Model"]
ALERT_FIELDS = ["Item_ID", "Item_Name", "Criticality", "Depot_ID", "Current_Stock", "Backorder", "status",
                "projected_stockout_date", "order_by_date", "recommended_order_qty", "recommended_order_value_inr",
                "expected_arrival_date", "expected_shortfall_before_arrival"]


ALIASES: dict = {}  # canonical path segment -> extra spellings an LLM might send


def w(path, obj):
    """Write JSON at `path`, plus copies under every alias spelling of its path segments."""
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    variants = [[]]
    for seg in path.split("/"):
        stem, ext = (seg[:-5], ".json") if seg.endswith(".json") else (seg, "")
        opts = [stem] + ALIASES.get(stem, [])
        variants = [v + [o + ext] for v in variants for o in opts]
    for v in variants:
        full = os.path.join(SITE, *v)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(data)


def build_aliases(depots_meta):
    for dp in depots_meta:
        code, name, region = dp["Depot_ID"], dp["Depot_Name"], dp["Region"]
        short = name.replace(" Depot", "")
        ALIASES[code] = sorted({f"{code} {short}", short, name, region, code.lower()} - {code})
    ALIASES["ALL"] = ["all", "All"]
    for c in ["critical", "high", "medium"]:
        ALIASES[c] = [c.capitalize(), c.upper()]
    ALIASES["all"] = ["All", "ALL"]


def main():
    d = json.load(open(RESULTS))
    k, plan = d["kpis"], d["plan"]
    pidx = {(r["Item_ID"], r["Depot_ID"]): r for r in plan}
    sidx = {(s["item"], s["depot"]): s for s in d["series"]}
    depots = [dp["Depot_ID"] for dp in d["depots"]]
    build_aliases(d["depots"])
    for it_meta in d["items"]:
        ALIASES[it_meta["Item_ID"]] = [it_meta["Item_Name"], it_meta["Item_ID"].lower()]
    pd_ = k["plan_date"]

    if os.path.exists(SITE):
        shutil.rmtree(SITE)
    os.makedirs(os.path.join(SITE, "data"))
    shutil.copy(os.path.join(ROOT, "web", "index.html"), os.path.join(SITE, "index.html"))
    shutil.copy(RESULTS, os.path.join(SITE, "data", "results.json"))
    # browser-side engine (Pyodide) for uploaded datasets
    shutil.copy(os.path.join(ROOT, "web", "worker.js"), os.path.join(SITE, "worker.js"))
    os.makedirs(os.path.join(SITE, "engine"))
    for f in ["forecast.py", "planner.py", "pipeline.py"]:
        shutil.copy(os.path.join(ROOT, "engine", f), os.path.join(SITE, "engine", f))
    xlsx_out = os.path.join(ROOT, "outputs", "results.xlsx")
    if os.path.exists(xlsx_out):
        shutil.copy(xlsx_out, os.path.join(SITE, "data", "results.xlsx"))
    sample = os.path.join(ROOT, "data", "Defence_Depot_Inventory_Synthetic_Dataset.xlsx")
    if os.path.exists(sample):
        shutil.copy(sample, os.path.join(SITE, "data", os.path.basename(sample)))
    cfg = {"difyToken": os.environ.get("DIFY_TOKEN", ""), "difyUploadToken": os.environ.get("DIFY_UPLOAD_TOKEN", ""),
           "difyBase": os.environ.get("DIFY_BASE", "https://udify.app")}
    open(os.path.join(SITE, "config.js"), "w").write("window.APP_CONFIG=" + json.dumps(cfg) + ";")
    open(os.path.join(SITE, ".nojekyll"), "w").write("")

    w("api/summary.json", {k2: v for k2, v in k.items()})

    ds = {}
    for r in plan:
        o = ds.setdefault(r["Depot_ID"], {"Depot_ID": r["Depot_ID"], "Depot_Name": r["Depot_Name"], "status_counts": {},
                                          "inventory_value_inr": 0.0, "first_order_value_inr": 0.0})
        o["status_counts"][r["status"]] = o["status_counts"].get(r["status"], 0) + 1
        o["inventory_value_inr"] += r["Current_Stock"] * r["Unit_Cost_INR"]
        o["first_order_value_inr"] += r["recommended_order_value_inr"] or 0
    for o in ds.values():
        o["inventory_value_inr"] = round(o["inventory_value_inr"], 2)
        o["first_order_value_inr"] = round(o["first_order_value_inr"], 2)
    w("api/depot-summary.json", {"plan_date": pd_, "depots": [ds[x] for x in sorted(ds)]})

    for dep in ["ALL"] + depots:
        for crit in ["all", "critical", "high", "medium"]:
            rows = [r for r in plan if r["status"] != "OK" and (dep == "ALL" or r["Depot_ID"] == dep)
                    and (crit == "all" or r["Criticality"].lower() == crit)]
            counts = {}
            for r in rows:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
            w(f"api/alerts/{dep}/{crit}.json", {"plan_date": pd_, "depot": dep, "criticality": crit,
                                               "total_matching": len(rows), "status_counts": counts,
                                               "most_urgent_25": [{f: r[f] for f in ALERT_FIELDS} for r in rows[:25]]})

    items = sorted({r["Item_ID"] for r in plan})
    for it in items:
        compact = []
        for dep in depots:
            p, s = pidx[(it, dep)], sidx[(it, dep)]
            full = {f: p[f] for f in PLAN_FIELDS}
            full.update({
                "service_level": p["service_level"], "model_test_MAE": p["Test_MAE"], "model_test_MAPE": p["Test_MAPE"],
                "baseline_MAE": p["Baseline_MAE"],
                "forecast": [{"month": m, "forecast": f, "lower90": lo, "upper90": hi}
                             for m, f, lo, hi in zip(d["fc_months"], s["forecast"], s["lower90"], s["upper90"])],
                "last_6m_actual": dict(zip(d["hist_months"][-6:], s["history"][-6:])),
                "planned_orders_12m": [{"order_date": o["order_date"], "arrival_date": o["arrival_date"],
                                        "qty": o["qty"], "value_inr": o["value_inr"]} for o in s["orders"]],
            })
            w(f"api/item/{it}/{dep}.json", {"plan_date": pd_, "result": full})
            c = {f: p[f] for f in PLAN_FIELDS}
            c["next_3_months_forecast"] = full["forecast"][:3]
            c["next_order"] = (full["planned_orders_12m"] or [None])[0]
            compact.append(c)
        w(f"api/item/{it}/ALL.json", {"plan_date": pd_, "results": compact})

    for dep in ["ALL"] + depots:
        for mon in d["fc_months"]:
            rows = []
            for s in d["series"]:
                if dep != "ALL" and s["depot"] != dep:
                    continue
                p = pidx[(s["item"], s["depot"])]
                for o in s["orders"]:
                    if o["order_date"][:7] == mon:
                        rows.append({"order_date": o["order_date"], "Item_ID": s["item"], "Item_Name": p["Item_Name"],
                                     "Depot_ID": s["depot"], "Criticality": p["Criticality"], "qty": o["qty"],
                                     "value_inr": o["value_inr"], "arrival_date": o["arrival_date"], "Supplier": p["Supplier"]})
            rows.sort(key=lambda r: (r["order_date"], {"Critical": 0, "High": 1, "Medium": 2}.get(r["Criticality"], 3)))
            w(f"api/procurement/{dep}/{mon}.json", {"depot": dep, "month": mon, "orders": len(rows),
                                                    "total_qty": sum(r["qty"] for r in rows),
                                                    "total_value_inr": round(sum(r["value_inr"] for r in rows), 2),
                                                    "first_40_orders": rows[:40]})

    dep_enum = ["ALL"] + depots

    def pp(name, desc, enum=None, pattern=None):
        sch = {"type": "string"}
        if enum:
            sch["enum"] = enum
        if pattern:
            sch["pattern"] = pattern
        return {"name": name, "in": "path", "required": True, "description": desc, "schema": sch}

    depot_p = pp("depot", "Depot code only, exactly one of: ALL, DPT-01, DPT-02, DPT-03, DPT-04, DPT-05, DPT-06 (DPT-01=Northern, DPT-02=Western, DPT-03=Southern, DPT-04=Eastern, DPT-05=Central, DPT-06=Northeastern)", dep_enum)
    ok = {"200": {"description": "JSON"}}
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "Defence Depot Procurement Planner", "version": "1.0.0",
                 "description": "Forecasts (best of Moving Avg/AR/MA/ARMA/ARIMA/SARIMA per item-depot) and reorder-point procurement plans for 50 components across 6 depots. Synthetic data."},
        "servers": [{"url": BASE + "/api"}],
        "paths": {
            "/summary.json": {"get": {"operationId": "getSummary", "summary": "Network KPIs: status counts, forecast accuracy, backtest, spend, assumptions", "responses": ok}},
            "/depot-summary.json": {"get": {"operationId": "getDepotSummary", "summary": "Per-depot status counts, inventory value and first-order value", "responses": ok}},
            "/alerts/{depot}/{criticality}.json": {"get": {
                "operationId": "getShortageAlerts", "summary": "Stockout/reorder alerts, most urgent first (top 25 + totals)",
                "parameters": [depot_p, pp("criticality", "Exactly one of: all, critical, high, medium (lowercase)", ["all", "critical", "high", "medium"])],
                "responses": ok}},
            "/item/{item_id}/{depot}.json": {"get": {
                "operationId": "getItemPlan",
                "summary": "One component: forecast, model, safety stock, reorder point, stockout & order-by dates, order qty, 12-month order timeline. depot=ALL compares all depots",
                "parameters": [pp("item_id", "Item code COMP-001 to COMP-050 only (Item_Name COM-004 means COMP-004)", pattern="^COMP-[0-9]{3}$"), depot_p],
                "responses": ok}},
            "/procurement/{depot}/{month}.json": {"get": {
                "operationId": "getProcurementPlan", "summary": "Purchase orders to raise in a planning month, with totals",
                "parameters": [depot_p, pp("month", "Planning month YYYY-MM, one of " + ", ".join(d["fc_months"]), d["fc_months"])],
                "responses": ok}},
        },
    }
    w("api/openapi.json", spec)
    n = sum(len(f) for _, _, f in os.walk(SITE))
    print(f"static site written to {SITE}: {n} files, base {BASE}")


if __name__ == "__main__":
    main()
