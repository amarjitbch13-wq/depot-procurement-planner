"""Demand forecasting engine for defence depot inventory.

For every Item x Depot series it evaluates a set of candidate models
(Moving Average baselines, AR, MA, ARMA, ARIMA, SARIMA), selects the best by
rolling-origin validation inside the training window, reports out-of-sample
accuracy on a held-out test window, then refits on all data and forecasts ahead.
"""
from __future__ import annotations

import warnings
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

from statsmodels.tsa.statespace.sarimax import SARIMAX  # noqa: E402

# name -> spec.  ("mavg", k) = moving-average baseline; ("sarimax", order, seasonal_order, trend)
CANDIDATES: dict[str, tuple] = {
    "Moving Avg (3)": ("mavg", 3),
    "Moving Avg (6)": ("mavg", 6),
    "AR(1)": ("sarimax", (1, 0, 0), (0, 0, 0, 0), "c"),
    "AR(2)": ("sarimax", (2, 0, 0), (0, 0, 0, 0), "c"),
    "MA(1)": ("sarimax", (0, 0, 1), (0, 0, 0, 0), "c"),
    "ARMA(1,1)": ("sarimax", (1, 0, 1), (0, 0, 0, 0), "c"),
    "ARIMA(0,1,1)": ("sarimax", (0, 1, 1), (0, 0, 0, 0), "n"),
    "ARIMA(1,1,1)": ("sarimax", (1, 1, 1), (0, 0, 0, 0), "n"),
    "SARIMA(1,0,0)(1,0,0,12)": ("sarimax", (1, 0, 0), (1, 0, 0, 12), "c"),
    "SARIMA(0,0,1)(0,1,0,12)": ("sarimax", (0, 0, 1), (0, 1, 0, 12), "n"),
}
BASELINE = "Moving Avg (3)"
Z90 = 1.645


def _fit_predict(spec: tuple, y: np.ndarray, h: int):
    """Return (mean forecast, lower90, upper90) arrays of length h."""
    if spec[0] == "mavg":
        k = spec[1]
        level = y[-k:].mean()
        # one-step-ahead residuals of the moving average over history
        res = [y[i] - y[i - k:i].mean() for i in range(k, len(y))]
        sd = np.std(res, ddof=1) if len(res) > 2 else y.std()
        mean = np.full(h, level)
        width = Z90 * sd * np.sqrt(1 + np.arange(h) / k)
        return mean, mean - width, mean + width
    _, order, sorder, trend = spec
    model = SARIMAX(y.astype(float), order=order, seasonal_order=sorder, trend=trend,
                    enforce_stationarity=False, enforce_invertibility=False)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fit = model.fit(disp=False, maxiter=200)
    fc = fit.get_forecast(h)
    mean = np.asarray(fc.predicted_mean)
    ci = np.asarray(fc.conf_int(alpha=0.10))
    if not np.all(np.isfinite(mean)) or np.any(np.abs(mean) > 20 * max(y.max(), 1)):
        raise ValueError("unstable forecast")
    return mean, ci[:, 0], ci[:, 1]


def _metrics(actual: np.ndarray, pred: np.ndarray) -> dict:
    err = actual - pred
    nz = actual != 0
    return {
        "MAE": float(np.mean(np.abs(err))),
        "RMSE": float(np.sqrt(np.mean(err ** 2))),
        "MAPE": float(np.mean(np.abs(err[nz] / actual[nz])) * 100) if nz.any() else None,
        "Bias": float(np.mean(pred - actual)),
    }


def evaluate_series(y: np.ndarray, test_len: int = 6, val_origins=None, horizon: int = 12) -> dict:
    """Full pipeline for one series. y = full history (>= 24 months).

    Validation origins default to 6 and 3 months before the test window (months 24 and 27 for 36 months).
    """
    n = len(y)
    train_end = n - test_len
    if val_origins is None:
        val_origins = (train_end - 6, train_end - 3)
    # 1) model selection by rolling-origin validation inside the training window
    val_scores = {}
    for name, spec in CANDIDATES.items():
        maes = []
        try:
            for o in val_origins:
                h = min(test_len, train_end - o)
                m, _, _ = _fit_predict(spec, y[:o], h)
                maes.append(np.mean(np.abs(y[o:o + h] - np.clip(m, 0, None))))
            val_scores[name] = float(np.mean(maes))
        except Exception:
            continue
    ranked = sorted(val_scores, key=val_scores.get)

    # 2) out-of-sample test on the final `test_len` months (first model that fits)
    chosen, test_pred = None, None
    for name in ranked:
        try:
            m, _, _ = _fit_predict(CANDIDATES[name], y[:train_end], test_len)
            chosen, test_pred = name, np.clip(m, 0, None)
            break
        except Exception:
            continue
    if chosen is None:
        chosen = BASELINE
        test_pred = _fit_predict(CANDIDATES[BASELINE], y[:train_end], test_len)[0]
    test_actual = y[train_end:]
    test_metrics = _metrics(test_actual, test_pred)
    base_pred = _fit_predict(CANDIDATES[BASELINE], y[:train_end], test_len)[0]
    base_metrics = _metrics(test_actual, base_pred)

    # 3) refit on full history and forecast forward
    try:
        mean, lo, hi = _fit_predict(CANDIDATES[chosen], y, horizon)
    except Exception:
        chosen_final = BASELINE
        mean, lo, hi = _fit_predict(CANDIDATES[BASELINE], y, horizon)
    else:
        chosen_final = chosen
    return {
        "history": [float(v) for v in y],
        "model": chosen_final,
        "val_mae": val_scores,
        "test_pred": test_pred.tolist(),
        "test_metrics": test_metrics,
        "baseline_test_metrics": base_metrics,
        "forecast": np.clip(mean, 0, None).tolist(),
        "lower90": np.clip(lo, 0, None).tolist(),
        "upper90": np.clip(hi, 0, None).tolist(),
    }
