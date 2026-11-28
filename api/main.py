"""Defence Depot Inventory Forecasting & Procurement Planning API.

Serves pre-computed forecasts / reorder plans (outputs/results.json) produced by
engine/run_pipeline.py, the dashboard website (web/index.html), and lets an
authorised user upload a new dataset to re-run the whole pipeline.
Designed to be called by a Dify agent as a custom OpenAPI tool.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import datetime
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, Request, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = os.path.join(ROOT, "outputs", "results.json")
DATA = os.path.join(ROOT, "data", "Defence_Depot_Inventory_Synthetic_Dataset.xlsx")
WEB = os.path.join(ROOT, "web", "index.html")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL") or (f"https://{os.environ['SPACE_HOST']}" if os.environ.get("SPACE_HOST") else "")

app = FastAPI(
    title="Defence Depot Procurement Planner API",
    version="1.0.0",
    description=("Demand forecasts (Moving Average / AR / MA / ARIMA / SARIMA, best model per item-depot) and "
                 "reorder-point procurement plans for 50 components across 6 defence depots. Synthetic data."),
    servers=[{"url": PUBLIC_URL}] if PUBLIC_URL else None,
)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

_state = {"data": None, "loaded_at": None, "run": {"status": "idle", "started": None, "finished": None, "log": ""}}
_lock = threading.Lock()


def load():
    with open(RESULTS) as f:
        d = json.load(f)
    d["_plan_idx"] = {(r["Item_ID"], r["Depot_ID"]): r for r in d["plan"]}
    d["_series_idx"] = {(s["item"], s["depot"]): s for s in d["series"]}
    d["_name2id"] = {i["Item_Name"].upper(): i["Item_ID"] for i in d["items"]}
    d["_depot_names"] = {dp["Depot_Name"].upper(): dp["Depot_ID"] for dp in d["depots"]}
    d["_depot_names"].update({dp["Region"].upper(): dp["Depot_ID"] for dp in d["depots"]})
    _state["data"], _state["loaded_at"] = d, datetime.utcnow().isoformat() + "Z"


def D():
    if _state["data"] is None:
        load()
    return _state["data"]


def resolve_item(x: Optional[str]) -> Optional[str]:
    if not x:
        return None
    x = x.strip().upper()
    d = D()
    if x in d["_name2id"]:
        return d["_name2id"][x]
    if x.startswith("COMP-"):
        return x
    if x.isdigit():
        return f"COMP-{int(x):03d}"
    raise HTTPException(404, f"Unknown item '{x}'. Use Item_ID like COMP-004 or Item_Name like COM-004.")


def resolve_depot(x: Optional[str]) -> Optional[str]:
    if not x:
        return None
    x = x.strip().upper()
    d = D()
    if x.startswith("DPT-"):
        return x
    if x.isdigit():
        return f"DPT-{int(x):02d}"
    for k, v in d["_depot_names"].items():
        if x == k or x in k:
            return v
    raise HTTPException(404, f"Unknown depot '{x}'. Use DPT-01..DPT-06 or a name like 'Northern Depot'.")


PLAN_FIELDS = ["Item_ID", "Item_Name", "Category", "Criticality", "Depot_ID", "Depot_Name", "Current_Stock",
               "Backorder", "open_order_qty", "Next_3M_Forecast", "lead_time_days", "safety_stock", "reorder_point",
               "projected_stockout_date", "days_to_stockout", "order_by_date", "recommended_order_qty",
               "recommended_order_value_inr", "expected_arrival_date", "expected_shortfall_before_arrival",
               "status", "action", "Model"]


def slim(r):
    return {k: r.get(k) for k in PLAN_FIELDS}


@app.get("/", include_in_schema=False)
def home():
    if os.path.exists(WEB):
        return FileResponse(WEB)
    return {"service": app.title, "docs": "/docs"}


@app.get("/config.js", include_in_schema=False)
def config_js():
    from fastapi.responses import Response
    cfg = {"difyToken": os.environ.get("DIFY_TOKEN", ""), "difyBase": os.environ.get("DIFY_BASE", "https://udify.app")}
    return Response("window.APP_CONFIG=" + json.dumps(cfg) + ";", media_type="application/javascript")


@app.get("/health", include_in_schema=False)
def health():
    return {"ok": True, "loaded_at": _state["loaded_at"], "run": _state["run"]["status"]}


@app.get("/data/results.json", include_in_schema=False)
def results_file():
    return FileResponse(RESULTS, media_type="application/json")


@app.get("/summary", operation_id="getSummary",
         summary="Network-wide KPIs: shortage status counts, forecast accuracy, backtest, spend")
def summary():
    """Overall KPIs for all depots: counts of items by procurement status, forecast accuracy vs baseline,
    policy backtest results, procurement spend and modelling assumptions."""
    k = D()["kpis"]
    return k


@app.get("/alerts", operation_id="getShortageAlerts",
         summary="Items at risk of stockout or needing an order, most urgent first")
def alerts(depot: Optional[str] = Query(None, description="Depot ID (DPT-01..DPT-06) or name/region, e.g. 'Northern'"),
           criticality: Optional[str] = Query(None, description="Critical, High or Medium"),
           category: Optional[str] = Query(None, description="Electrical, Mechanical, Hydraulic, Communication, Vehicle Spares"),
           within_days: Optional[int] = Query(None, description="Only items whose projected stockout is within N days"),
           limit: int = Query(15, ge=1, le=100, description="Max rows to return")):
    """Shortage / reorder alerts sorted by urgency (STOCKOUT NOW > STOCKOUT ≤30 DAYS > STOCKOUT BEFORE LT >
    ORDER NOW > ORDER ≤30 DAYS > PLAN 31–90 DAYS)."""
    dep = resolve_depot(depot)
    rows = [r for r in D()["plan"] if r["status"] != "OK"]
    if dep:
        rows = [r for r in rows if r["Depot_ID"] == dep]
    if criticality:
        rows = [r for r in rows if r["Criticality"].lower() == criticality.lower()]
    if category:
        rows = [r for r in rows if r["Category"].lower() == category.lower()]
    if within_days is not None:
        rows = [r for r in rows if r["days_to_stockout"] is not None and r["days_to_stockout"] <= within_days]
    return {"plan_date": D()["kpis"]["plan_date"], "total_matching": len(rows), "alerts": [slim(r) for r in rows[:limit]]}


@app.get("/item", operation_id="getItemPlan",
         summary="Forecast, chosen model, reorder point and order timeline for one item at one or all depots")
def item(item: str = Query(..., description="Item_ID e.g. COMP-004, or Item_Name e.g. COM-004"),
         depot: Optional[str] = Query(None, description="Depot ID or name; omit for all depots")):
    """Detailed plan for one component: 12-month demand forecast with 90% interval, selected forecasting model and
    its test accuracy, safety stock, reorder point, projected stockout date, order-by date, quantity and the
    planned purchase orders over the next 12 months."""
    it, dep = resolve_item(item), resolve_depot(depot)
    d = D()
    keys = [k for k in d["_plan_idx"] if k[0] == it and (dep is None or k[1] == dep)]
    if not keys:
        raise HTTPException(404, "No data for that item/depot")
    out = []
    for k in sorted(keys, key=lambda x: x[1]):
        p, s = d["_plan_idx"][k], d["_series_idx"][k]
        out.append({
            **slim(p),
            "model_test_MAE": p["Test_MAE"], "model_test_MAPE": p["Test_MAPE"], "baseline_MAE": p["Baseline_MAE"],
            "service_level": p["service_level"],
            "forecast": [{"month": m, "forecast": f, "lower90": lo, "upper90": hi}
                         for m, f, lo, hi in zip(d["fc_months"], s["forecast"], s["lower90"], s["upper90"])],
            "last_6m_actual": dict(zip(d["hist_months"][-6:], s["history"][-6:])),
            "planned_orders_12m": [{"order_date": o["order_date"], "arrival_date": o["arrival_date"], "qty": o["qty"],
                                    "value_inr": o["value_inr"]} for o in s["orders"]],
        })
    if dep:  # one depot: full detail
        return {"plan_date": d["kpis"]["plan_date"], "result": out[0]}
    # all depots: compact view per depot
    compact = []
    for o in out:
        c = {k2: v for k2, v in o.items() if k2 not in ("forecast", "planned_orders_12m", "last_6m_actual")}
        c["next_3_months_forecast"] = o["forecast"][:3]
        c["next_order"] = (o["planned_orders_12m"] or [None])[0]
        compact.append(c)
    return {"plan_date": d["kpis"]["plan_date"], "results": compact}


@app.get("/procurement-plan", operation_id="getProcurementPlan",
         summary="Purchase orders to raise in a date window (procurement timeline)")
def procurement_plan(depot: Optional[str] = Query(None, description="Depot ID or name"),
                     item: Optional[str] = Query(None, description="Item_ID or Item_Name"),
                     criticality: Optional[str] = Query(None, description="Critical, High or Medium"),
                     from_date: Optional[str] = Query(None, description="YYYY-MM-DD, default plan date"),
                     to_date: Optional[str] = Query(None, description="YYYY-MM-DD, default plan date + 30 days"),
                     limit: int = Query(30, ge=1, le=200)):
    """Planned purchase orders (order date, arrival date, quantity, value) whose order date falls in the window,
    with totals. Use it for 'what should we order this month / next quarter'."""
    d = D()
    dep, it = resolve_depot(depot), resolve_item(item)
    start = from_date or d["kpis"]["plan_date"]
    if to_date is None:
        from datetime import date, timedelta
        to_date = (date.fromisoformat(start) + timedelta(days=30)).isoformat()
    rows = []
    for s in d["series"]:
        if dep and s["depot"] != dep or it and s["item"] != it:
            continue
        p = d["_plan_idx"][(s["item"], s["depot"])]
        if criticality and p["Criticality"].lower() != criticality.lower():
            continue
        for o in s["orders"]:
            if start <= o["order_date"] <= to_date:
                rows.append({"order_date": o["order_date"], "Item_ID": s["item"], "Item_Name": p["Item_Name"],
                             "Depot_ID": s["depot"], "Criticality": p["Criticality"], "qty": o["qty"],
                             "value_inr": o["value_inr"], "arrival_date": o["arrival_date"], "Supplier": p["Supplier"]})
    rows.sort(key=lambda r: (r["order_date"], {"Critical": 0, "High": 1, "Medium": 2}.get(r["Criticality"], 3)))
    return {"window": [start, to_date], "orders": len(rows), "total_qty": sum(r["qty"] for r in rows),
            "total_value_inr": round(sum(r["value_inr"] for r in rows), 2), "rows": rows[:limit]}


@app.get("/depot-summary", operation_id="getDepotSummary",
         summary="Per-depot status counts, stock value and 30-day order value")
def depot_summary():
    """One row per depot: number of items in each status, current inventory value, recommended order value."""
    d = D()
    out = {}
    for r in d["plan"]:
        o = out.setdefault(r["Depot_ID"], {"Depot_ID": r["Depot_ID"], "Depot_Name": r["Depot_Name"], "status_counts": {},
                                           "inventory_value_inr": 0.0, "first_order_value_inr": 0.0})
        o["status_counts"][r["status"]] = o["status_counts"].get(r["status"], 0) + 1
        o["inventory_value_inr"] += r["Current_Stock"] * r["Unit_Cost_INR"]
        o["first_order_value_inr"] += r["recommended_order_value_inr"] or 0
    for o in out.values():
        o["inventory_value_inr"] = round(o["inventory_value_inr"], 2)
        o["first_order_value_inr"] = round(o["first_order_value_inr"], 2)
    return {"plan_date": d["kpis"]["plan_date"], "depots": sorted(out.values(), key=lambda o: o["Depot_ID"])}


def _run_pipeline():
    _state["run"].update(status="running", started=datetime.utcnow().isoformat() + "Z", finished=None, log="")
    p = subprocess.run([sys.executable, os.path.join(ROOT, "engine", "run_pipeline.py"), DATA],
                       capture_output=True, text=True)
    _state["run"]["log"] = (p.stdout[-1500:] + p.stderr[-1500:])
    if p.returncode == 0:
        load()
        _state["run"]["status"] = "done"
    else:
        _state["run"]["status"] = "failed"
    _state["run"]["finished"] = datetime.utcnow().isoformat() + "Z"


@app.post("/admin/upload-dataset", include_in_schema=False)
async def upload(bg: BackgroundTasks, file: UploadFile = File(...), x_admin_key: str = Header("")):
    """Upload a new dataset (same Excel layout) and re-run forecasting + planning (~1 minute)."""
    if not ADMIN_KEY or x_admin_key != ADMIN_KEY:
        raise HTTPException(401, "Admin key required")
    if _state["run"]["status"] == "running":
        raise HTTPException(409, "A run is already in progress")
    content = await file.read()
    with open(DATA, "wb") as f:
        f.write(content)
    bg.add_task(_run_pipeline)
    return {"status": "started", "check": "/health"}


def _simplify(o):
    """Convert FastAPI's OpenAPI 3.1 'anyOf [X, null]' into plain 3.0 types (Dify's parser prefers this)."""
    if isinstance(o, dict):
        if "anyOf" in o and len(o["anyOf"]) == 2 and {"type": "null"} in o["anyOf"]:
            base = [x for x in o["anyOf"] if x != {"type": "null"}][0]
            o = {**{k: v for k, v in o.items() if k != "anyOf"}, **base}
        return {k: _simplify(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_simplify(v) for v in o]
    return o


@app.get("/openapi-dify.json", include_in_schema=False)
def openapi_dify(request: Request):
    spec = _simplify(json.loads(json.dumps(app.openapi())))
    spec["openapi"] = "3.0.3"
    base = PUBLIC_URL or str(request.base_url).rstrip("/")
    if base.startswith("http://") and ".hf.space" in base:
        base = "https://" + base[len("http://"):]
    spec["servers"] = [{"url": base}]
    spec.pop("components", None)
    for path in spec["paths"].values():
        for op in path.values():
            op["responses"] = {"200": {"description": "Successful response (JSON)"}}
            for prm in op.get("parameters", []):
                prm.setdefault("description", prm.get("schema", {}).get("description", ""))
    return JSONResponse(spec)
