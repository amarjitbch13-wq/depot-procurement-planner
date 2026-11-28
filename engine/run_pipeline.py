"""Command-line pipeline: Excel dataset -> forecasts -> reorder plan -> outputs/.

Usage:  python engine/run_pipeline.py [path/to/dataset.xlsx]
The same functions (engine/pipeline.py) run in the browser for uploaded datasets.
"""
from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import pipeline as PL  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "data", "Defence_Depot_Inventory_Synthetic_Dataset.xlsx")
OUT = os.path.join(ROOT, "outputs")


def main():
    t0 = time.time()
    ds = PL.load_workbook(DATA)
    keys, ys = PL.extract_series(ds)
    with ProcessPoolExecutor(max_workers=max(1, os.cpu_count() or 1)) as ex:
        fres = dict(zip(keys, ex.map(PL.forecast_one, ys, chunksize=8)))
    print(f"forecasting {len(keys)} series done in {time.time()-t0:.0f}s")

    out = PL.assemble(ds, fres)
    res = out["results"]
    os.makedirs(OUT, exist_ok=True)
    out["plan_df"].to_csv(os.path.join(OUT, "reorder_plan.csv"), index=False)
    out["orders_df"].to_csv(os.path.join(OUT, "procurement_timeline.csv"), index=False)
    out["bt_df"].to_csv(os.path.join(OUT, "policy_backtest.csv"), index=False)
    fc_rows = [{"Item_ID": r["item"], "Depot_ID": r["depot"], "Month": res["fc_months"][i], "Forecast": r["forecast"][i],
                "Lower90": r["lower90"][i], "Upper90": r["upper90"][i]}
               for r in res["series"] for i in range(len(res["fc_months"]))]
    pd.DataFrame(fc_rows).to_csv(os.path.join(OUT, "forecasts.csv"), index=False)
    with open(os.path.join(OUT, "results.xlsx"), "wb") as f:
        f.write(PL.results_excel(out))
    with open(os.path.join(OUT, "results.json"), "w") as f:
        f.write(PL.results_json(res))
    print(json.dumps(res["kpis"], indent=1, default=str, ensure_ascii=False))
    print(f"total {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
