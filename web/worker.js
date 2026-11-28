/* Runs the Python forecasting/planning engine inside the browser with Pyodide.
 * Roles: "main" (reads the workbook, assembles the plan, writes the Excel export) and
 * "forecast" (fits models for a batch of series). Messages: init, parse, forecast, assemble.
 */
const PYODIDE_VERSION = "0.27.7";
importScripts(`https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/pyodide.js`);

let py = null;

async function init(role, base) {
  py = await loadPyodide();
  await py.loadPackage(["numpy", "pandas", "statsmodels", "micropip"]);
  if (role === "main") {
    const micropip = py.pyimport("micropip");
    await micropip.install(["openpyxl"]);
  }
  py.FS.mkdirTree("/engine");
  for (const f of ["forecast.py", "planner.py", "pipeline.py"]) {
    const r = await fetch(new URL(`engine/${f}`, base), { cache: "no-cache" });
    if (!r.ok) throw new Error(`Could not load engine/${f} (${r.status})`);
    py.FS.writeFile(`/engine/${f}`, await r.text());
  }
  await py.runPythonAsync(`
import sys, json, io, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, "/engine")
import pipeline as PL
_DS = None
`);
}

function send(type, payload = {}) { postMessage({ type, ...payload }); }

self.onmessage = async (ev) => {
  const msg = ev.data;
  try {
    if (msg.type === "init") {
      await init(msg.role, msg.base);
      send("ready");
    } else if (msg.type === "parse") {
      py.globals.set("_xlsx_bytes", py.toPy(new Uint8Array(msg.buffer)));
      const out = await py.runPythonAsync(`
_DS = PL.load_workbook(io.BytesIO(bytes(_xlsx_bytes)))
_keys, _ys = PL.extract_series(_DS)
json.dumps({"keys": [list(k) for k in _keys], "ys": _ys,
            "months": len(_ys[0]) if _ys else 0,
            "items": int(_DS["Item_Master"]["Item_ID"].nunique()),
            "depots": int(_DS["Depot_Master"]["Depot_ID"].nunique())})
`);
      send("parsed", { data: JSON.parse(out) });
    } else if (msg.type === "forecast") {
      const results = [];
      for (const job of msg.jobs) {
        py.globals.set("_y", py.toPy(job.y));
        const r = await py.runPythonAsync(`json.dumps(PL.forecast_one(list(_y)), default=float)`);
        results.push({ key: job.key, r: JSON.parse(r) });
        send("progress", { done: 1 });
      }
      send("forecasted", { results });
    } else if (msg.type === "assemble") {
      py.globals.set("_fres_json", JSON.stringify(msg.fres));
      const json = await py.runPythonAsync(`
_fres = {tuple(k.split("|", 1)): v for k, v in json.loads(_fres_json).items()}
_out = PL.assemble(_DS, _fres)
_xlsx_out = PL.results_excel(_out)
PL.results_json(_out["results"])
`);
      const xlsx = py.globals.get("_xlsx_out").toJs();
      postMessage({ type: "assembled", json, xlsx }, [xlsx.buffer]);
    }
  } catch (e) {
    let m = String(e && e.message || e);
    const dsErr = m.match(/DatasetError: ([^\n]+)/);
    send("error", { message: dsErr ? dsErr[1] : m.split("\n").slice(-3).join(" ") });
  }
};
