#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 The Kepler Authors
# SPDX-License-Identifier: Apache-2.0

"""
Fit power models from scaling test results using raw signals only.

Uses RAPL hardware power (Y) and node-exporter CPU metrics (X):
  - cpu_user: avg per-CPU user-mode utilization (0..1)
  - cpu_sys:  avg per-CPU system-mode utilization (0..1)
  - freq_mhz: avg CPU frequency across all cores

NO Kepler-derived metrics are used (no active_w, idle_w, pod_w, cpu_ratio).

Fits several candidate models:
  1. P = a + b·U                (linear in total CPU)
  2. P = a + b·U + c·U²         (quadratic in total CPU)
  3. P = a + b·U_user + c·U_sys (separate user/system coefficients)
  4. P = a + b·U + c·f          (CPU utilization + frequency)
  5. P = a + b·U_user + c·U_sys + d·f  (full multivariate)

Where U = cpu_user + cpu_sys (total utilization per core, 0..1).

Supports both flat and multi-config directory layouts:
  - Flat:   results-dir/{1,2,3}w.json
  - Nested: results-dir/pi-5k/{1,2,3}w.json  (merges all configs)

Usage:
    python3 model.py results-scaling-*/ -o model-report.html
"""

import argparse
import glob
import json
import math
import os
import re
import sys

try:
    import numpy as np
except ImportError:
    print("ERROR: 'numpy' package required. Install with: pip install numpy")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def discover_json_files(input_dir):
    """Find all *w.json files, handling flat and multi-config layouts."""
    files = []

    for entry in sorted(os.listdir(input_dir)):
        subpath = os.path.join(input_dir, entry)
        if os.path.isdir(subpath):
            for path in sorted(glob.glob(os.path.join(subpath, "*w.json"))):
                match = re.match(r"(\d+)w\.json$", os.path.basename(path))
                if match:
                    files.append((int(match.group(1)), path))

    if files:
        return files

    for path in sorted(glob.glob(os.path.join(input_dir, "*w.json"))):
        match = re.match(r"(\d+)w\.json$", os.path.basename(path))
        if match:
            files.append((int(match.group(1)), path))

    return files


MARGIN_S = 60  # seconds to skip at start/end of load for rate-window stabilization


def _stable_window(load_start, load_end):
    """Return (t_start, t_end) for the stable load period."""
    t_start = load_start + MARGIN_S
    t_end = load_end - MARGIN_S
    if t_start >= t_end:
        t_start, t_end = load_start, load_end
    return t_start, t_end


def _ts_values_in_window(ts_data, t_start, t_end):
    """Return list of values from timeseries within [t_start, t_end]."""
    return [v for t, v in ts_data if t_start <= t <= t_end]


def _ts_avg_during_load(ts_data, load_start, load_end):
    """Average a timeseries over the stable load period."""
    t_start, t_end = _stable_window(load_start, load_end)
    values = _ts_values_in_window(ts_data, t_start, t_end)
    return sum(values) / len(values) if values else None


def _aligned_ts_samples(ts_dict, load_start, load_end, keys):
    """Extract time-aligned samples from multiple timeseries.

    For each timestamp in the stable window where ALL keys have a value,
    produce one data point dict. Timeseries are assumed to share timestamps
    (or very close). We pair by nearest-timestamp matching.
    """
    t_start, t_end = _stable_window(load_start, load_end)

    # Index each timeseries by timestamp
    indexed = {}
    for key in keys:
        if key not in ts_dict:
            return []
        indexed[key] = {t: v for t, v in ts_dict[key]
                        if t_start <= t <= t_end}

    # Use the key with fewest samples as the reference timeline
    ref_key = min(keys, key=lambda k: len(indexed[k]))
    ref_times = sorted(indexed[ref_key].keys())

    samples = []
    for t in ref_times:
        sample = {}
        ok = True
        for key in keys:
            # Find nearest timestamp within 5s
            best_t = min(indexed[key].keys(), key=lambda tt: abs(tt - t),
                         default=None)
            if best_t is None or abs(best_t - t) > 5:
                ok = False
                break
            sample[key] = indexed[key][best_t]
        if ok:
            samples.append(sample)

    return samples


def extract_data_points(files):
    """Load JSON files and extract per-sample data points.

    Uses individual timeseries samples from the stable load period
    (excluding ramp-up/down), giving ~30 points per worker level
    instead of just 1 averaged point.

    Returns (points, meta):
      - points: list of dicts, each a single (timestamp, worker-level) observation
      - meta: dict with node, node_cpus, rapl_zone
    """
    points = []
    node = ""
    node_cpus = 0
    rapl_zone = ""

    for n_workers, filepath in sorted(files, key=lambda x: x[0]):
        with open(filepath) as f:
            data = json.load(f)

        config = data.get("config", {})
        if not node:
            node = config.get("node", "")
            node_cpus = config.get("node_cpus", 0)
            rapl_zone = config.get("rapl_zone", "")

        runs = data.get("runs", [])
        if not runs:
            continue

        ts = data.get("timeseries", {})
        run = runs[0]
        load_start = run.get("load_start", 0)
        load_end = run.get("load_end", 0)

        pi_digits = config.get("pi_digits", 0)
        label = f"{n_workers}w"
        if pi_digits:
            label += f" ({pi_digits}d)"

        # Baseline (before-load) RAPL power
        baseline_vals = [r["before"]["rapl_w"] for r in runs
                         if "rapl_w" in r.get("before", {})]
        baseline_w = (sum(baseline_vals) / len(baseline_vals)
                      if baseline_vals else 0.0)

        # Kepler's attribution values (for comparison, not used in model fitting)
        kepler_active_vals = [r["during"].get("active_w", 0) for r in runs]
        kepler_idle_vals = [r["during"].get("idle_w", 0) for r in runs]
        kepler_active_w = (sum(kepler_active_vals) / len(kepler_active_vals)
                           if kepler_active_vals else 0.0)
        kepler_idle_w = (sum(kepler_idle_vals) / len(kepler_idle_vals)
                         if kepler_idle_vals else 0.0)

        # Try to get per-sample timeseries points
        raw_keys = ("rapl_w", "cpu_user", "cpu_sys", "freq_mhz")
        samples = _aligned_ts_samples(ts, load_start, load_end, raw_keys)

        if samples:
            for s in samples:
                points.append({
                    "rapl_w": s["rapl_w"],
                    "cpu_user": s["cpu_user"],
                    "cpu_sys": s["cpu_sys"],
                    "freq_mhz": s["freq_mhz"],
                    "cpu_total": s["cpu_user"] + s["cpu_sys"],
                    "baseline_w": baseline_w,
                    "workers": n_workers,
                    "label": label,
                    "kepler_active_w": kepler_active_w,
                    "kepler_idle_w": kepler_idle_w,
                })
        else:
            # Fallback: single averaged point from "during" snapshot
            metrics = {}
            for key in raw_keys:
                ts_val = _ts_avg_during_load(ts.get(key, []), load_start, load_end)
                if ts_val is not None:
                    metrics[key] = ts_val
                else:
                    values = [r["during"][key] for r in runs
                              if key in r.get("during", {})]
                    metrics[key] = sum(values) / len(values) if values else 0.0
            metrics["cpu_total"] = metrics["cpu_user"] + metrics["cpu_sys"]
            metrics["baseline_w"] = baseline_w
            metrics["workers"] = n_workers
            metrics["label"] = label
            metrics["kepler_active_w"] = kepler_active_w
            metrics["kepler_idle_w"] = kepler_idle_w
            points.append(metrics)

    meta = {"node": node, "node_cpus": node_cpus, "rapl_zone": rapl_zone}
    return points, meta


# ---------------------------------------------------------------------------
# Model fitting
# ---------------------------------------------------------------------------

def _fit_stats(y, y_pred, k):
    """Compute R², adjusted R², RMSE, AICc for a fitted model."""
    n = len(y)
    y_mean = np.mean(y)
    ss_tot = np.sum((y - y_mean) ** 2)
    ss_res = np.sum((y - y_pred) ** 2)

    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 1.0
    rmse = math.sqrt(ss_res / n)

    if n - k > 0 and ss_tot > 0:
        r2_adj = 1.0 - (ss_res / (n - k)) / (ss_tot / (n - 1))
    else:
        r2_adj = r2

    if ss_res > 0 and n > 0:
        aic = n * math.log(ss_res / n) + 2 * k
        if n - k - 1 > 0:
            aic += 2 * k * (k + 1) / (n - k - 1)
        else:
            aic = float('inf')
    else:
        aic = float('-inf')

    return {"r2": r2, "r2_adj": r2_adj, "rmse": rmse, "aic": aic}


def _predict_poly(coeffs_asc, x):
    """Evaluate polynomial with ascending-order coefficients: c0 + c1*x + c2*x² ..."""
    result = np.zeros_like(x, dtype=float)
    for i, c in enumerate(coeffs_asc):
        result += c * (x ** i)
    return result


def _fmt_term(coeff, var, fmt=".2f"):
    """Format a coefficient term with proper sign: '+ 3.14·U' or '- 2.71·U'."""
    sign = "+" if coeff >= 0 else "-"
    return f"{sign} {abs(coeff):{fmt}}\u00b7{var}"


def _fmt_formula(intercept, terms):
    """Build 'P = 87.3 + 412.5·U - 32.1·U²' style formula."""
    parts = [f"P = {intercept:.2f}"]
    for coeff, var, fmt in terms:
        parts.append(_fmt_term(coeff, var, fmt))
    return " ".join(parts)


def fit_all_models(points):
    """Fit all candidate power models to the data.

    Returns a list of model dicts, each with:
      name, formula, coeffs, k, stats, predict_fn, feature_names
    """
    y = np.array([p["rapl_w"] for p in points])
    u_total = np.array([p["cpu_total"] for p in points])
    u_user = np.array([p["cpu_user"] for p in points])
    u_sys = np.array([p["cpu_sys"] for p in points])
    freq = np.array([p["freq_mhz"] for p in points])
    n = len(y)

    models = []

    # --- Model 1: Linear in total CPU ---
    coeffs = np.polyfit(u_total, y, 1)  # [slope, intercept]
    y_pred = np.polyval(coeffs, u_total)
    c = list(reversed(coeffs))  # [intercept, slope]
    models.append({
        "name": "Linear",
        "formula": _fmt_formula(c[0], [(c[1], "U", ".2f")]),
        "formula_parts": {"a": c[0], "b": c[1]},
        "k": 2,
        "coeffs_asc": c,
        "stats": _fit_stats(y, y_pred, 2),
        "y_pred": y_pred,
        "model_type": "poly1",
    })

    # --- Model 2: Quadratic in total CPU ---
    if n > 3:
        coeffs = np.polyfit(u_total, y, 2)
        y_pred = np.polyval(coeffs, u_total)
        c = list(reversed(coeffs))
        models.append({
            "name": "Quadratic",
            "formula": _fmt_formula(c[0], [(c[1], "U", ".2f"),
                                           (c[2], "U\u00b2", ".2f")]),
            "formula_parts": {"a": c[0], "b": c[1], "c": c[2]},
            "k": 3,
            "coeffs_asc": c,
            "stats": _fit_stats(y, y_pred, 3),
            "y_pred": y_pred,
            "model_type": "poly2",
        })

    # --- Model 3: Separate user + system ---
    if n > 3:
        X = np.column_stack([np.ones(n), u_user, u_sys])
        coeffs, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
        y_pred = X @ coeffs
        models.append({
            "name": "User + System",
            "formula": _fmt_formula(coeffs[0], [(coeffs[1], "U_user", ".2f"),
                                                (coeffs[2], "U_sys", ".2f")]),
            "formula_parts": {"a": coeffs[0], "b_user": coeffs[1],
                              "b_sys": coeffs[2]},
            "k": 3,
            "coeffs_asc": list(coeffs),
            "stats": _fit_stats(y, y_pred, 3),
            "y_pred": y_pred,
            "model_type": "user_sys",
        })

    # --- Model 4: CPU + Frequency ---
    if n > 3:
        X = np.column_stack([np.ones(n), u_total, freq])
        coeffs, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
        y_pred = X @ coeffs
        models.append({
            "name": "CPU + Freq",
            "formula": _fmt_formula(coeffs[0], [(coeffs[1], "U", ".2f"),
                                                (coeffs[2], "f", ".4f")]),
            "formula_parts": {"a": coeffs[0], "b": coeffs[1],
                              "c_freq": coeffs[2]},
            "k": 3,
            "coeffs_asc": list(coeffs),
            "stats": _fit_stats(y, y_pred, 3),
            "y_pred": y_pred,
            "model_type": "cpu_freq",
        })

    # --- Model 5: Full multivariate ---
    if n > 4:
        X = np.column_stack([np.ones(n), u_user, u_sys, freq])
        coeffs, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
        y_pred = X @ coeffs
        models.append({
            "name": "Full (U_user + U_sys + Freq)",
            "formula": _fmt_formula(coeffs[0], [(coeffs[1], "U_user", ".2f"),
                                                (coeffs[2], "U_sys", ".2f"),
                                                (coeffs[3], "f", ".4f")]),
            "formula_parts": {"a": coeffs[0], "b_user": coeffs[1],
                              "b_sys": coeffs[2], "c_freq": coeffs[3]},
            "k": 4,
            "coeffs_asc": list(coeffs),
            "stats": _fit_stats(y, y_pred, 4),
            "y_pred": y_pred,
            "model_type": "full",
        })

    return models


def select_best(models, n_points):
    """Select best model using AICc with parsimony preference.

    Constraint: at least 3 observations per parameter.
    Among eligible models within 2 AICc of minimum, pick simplest.
    """
    max_params = n_points // 3
    eligible = [m for m in models if m["k"] <= max_params]
    if not eligible:
        eligible = [models[0]]

    min_aic = min(m["stats"]["aic"] for m in eligible)
    for m in eligible:
        if m["stats"]["aic"] - min_aic < 2.0:
            return m
    return min(eligible, key=lambda m: m["stats"]["aic"])


def fit_dynamic_models(points):
    """Fit active power models (through origin) after subtracting idle baseline.

    Decomposes total power into: P_total = P_idle + P_active(U)
    where P_idle is the measured baseline and P_active(0) = 0.
    """
    y_dyn = np.array([p["rapl_w"] - p["baseline_w"] for p in points])
    u_total = np.array([p["cpu_total"] for p in points])
    n = len(y_dyn)

    baselines = np.array([p["baseline_w"] for p in points])
    p_idle = float(np.mean(baselines))
    p_idle_std = float(np.std(baselines))

    models = []

    # Active Linear: P_active = b·U (through origin)
    X = u_total.reshape(-1, 1)
    c_lin, _, _, _ = np.linalg.lstsq(X, y_dyn, rcond=None)
    y_pred = (X @ c_lin).flatten()
    b = float(c_lin[0])
    models.append({
        "name": "Active Linear",
        "formula": "P_active = %.2f\u00b7U" % b,
        "coeffs_asc": [0.0, b],
        "k": 1,
        "stats": _fit_stats(y_dyn, y_pred, 1),
        "y_pred": y_pred,
    })

    # Active Quadratic: P_active = b·U + c·U² (through origin)
    if n > 2:
        X2 = np.column_stack([u_total, u_total ** 2])
        c_q, _, _, _ = np.linalg.lstsq(X2, y_dyn, rcond=None)
        y_pred2 = (X2 @ c_q).flatten()
        b2, c2 = float(c_q[0]), float(c_q[1])
        sign = "+" if c2 >= 0 else "-"
        models.append({
            "name": "Active Quadratic",
            "formula": "P_active = %.2f\u00b7U %s %.2f\u00b7U\u00b2" % (
                b2, sign, abs(c2)),
            "coeffs_asc": [0.0, b2, c2],
            "k": 2,
            "stats": _fit_stats(y_dyn, y_pred2, 2),
            "y_pred": y_pred2,
        })

    # Prefer simpler if within 2 AICc
    best_dyn = models[0]
    if len(models) > 1:
        min_aic = min(m["stats"]["aic"] for m in models)
        for m in models:
            if m["stats"]["aic"] - min_aic < 2.0:
                best_dyn = m
                break

    return {
        "p_idle": p_idle,
        "p_idle_std": p_idle_std,
        "models": models,
        "best": best_dyn,
    }


def _aggregate_by_worker(points):
    """Group points by worker level and compute mean/std for display."""
    from collections import defaultdict
    groups = defaultdict(list)
    for p in points:
        groups[p["workers"]].append(p)

    summaries = []
    for w in sorted(groups):
        pts = groups[w]
        n = len(pts)
        mean = lambda key: sum(p[key] for p in pts) / n
        std = lambda key: (sum((p[key] - mean(key))**2 for p in pts) / n) ** 0.5
        summaries.append({
            "workers": w,
            "label": pts[0]["label"],
            "n_samples": n,
            "cpu_total": mean("cpu_total"),
            "cpu_total_std": std("cpu_total"),
            "cpu_user": mean("cpu_user"),
            "cpu_sys": mean("cpu_sys"),
            "freq_mhz": mean("freq_mhz"),
            "rapl_w": mean("rapl_w"),
            "rapl_w_std": std("rapl_w"),
            "baseline_w": mean("baseline_w"),
            "kepler_active_w": mean("kepler_active_w"),
            "kepler_idle_w": mean("kepler_idle_w"),
        })
    return summaries


# ---------------------------------------------------------------------------
# Console output
# ---------------------------------------------------------------------------

def print_summary(points, models, best, meta, dyn):
    """Print model comparison to stdout."""
    u_pct = [p["cpu_total"] * 100 for p in points]
    worker_levels = len(set(p["workers"] for p in points))

    print(f"\n{'=' * 70}")
    print(f"  Power Model Fit — Raw Signals (RAPL + node-exporter)")
    print(f"{'=' * 70}")
    print(f"Node:        {meta['node']}")
    print(f"CPUs:        {meta['node_cpus']}")
    print(f"RAPL zone:   {meta['rapl_zone']}")
    print(f"Data points: {len(points)} samples across {worker_levels} worker levels "
          f"(utilization range: {min(u_pct):.1f}% — {max(u_pct):.1f}%)")
    print(f"\nSignals: Y = rapl_w (RAPL hardware)")
    print(f"         X = cpu_user, cpu_sys, freq_mhz (node-exporter)")

    print(f"\n{'─' * 70}")
    print(f"  {'Model':<30s} {'R²':>7s} {'adj.R²':>7s} {'RMSE':>8s} {'AICc':>8s} {'k':>3s}")
    print(f"{'─' * 70}")
    for m in models:
        marker = " ◀ best" if m is best else ""
        print(f"  {m['name']:<30s} {m['stats']['r2']:>7.4f} "
              f"{m['stats']['r2_adj']:>7.4f} {m['stats']['rmse']:>7.2f}W "
              f"{m['stats']['aic']:>8.1f} {m['k']:>3d}{marker}")

    print(f"\n{'─' * 70}")
    print(f"Best model: {best['name']}")
    print(f"  {best['formula']}")
    print(f"  R² = {best['stats']['r2']:.4f}, "
          f"adj.R² = {best['stats']['r2_adj']:.4f}, "
          f"RMSE = {best['stats']['rmse']:.2f}W")

    # Decomposed model
    dyn_best = dyn["best"]
    print(f"\n{'─' * 70}")
    print(f"Power Decomposition: P_total = P_idle + P_active(U)")
    print(f"  P_idle   = {dyn['p_idle']:.1f} \u00b1{dyn['p_idle_std']:.1f} W (measured baseline)")
    print(f"  {dyn_best['formula']}")
    print(f"  Active R² = {dyn_best['stats']['r2']:.4f}, "
          f"RMSE = {dyn_best['stats']['rmse']:.2f}W")
    p_active_100 = sum(c * (1.0 ** i) for i, c in
                        enumerate(dyn_best["coeffs_asc"]))
    print(f"  P_total(100%) = {dyn['p_idle']:.1f} + {p_active_100:.1f} "
          f"= {dyn['p_idle'] + p_active_100:.1f} W")

    # Per-worker-level summary
    summaries = _aggregate_by_worker(points)
    print(f"\n{'─' * 75}")
    print(f"  {'Level':<15s} {'N':>4s} {'CPU%':>8s} {'±':>5s} "
          f"{'Power(W)':>10s} {'±':>6s} {'Baseline':>10s}")
    print(f"{'─' * 75}")
    for s in summaries:
        print(f"  {s['label']:<15s} {s['n_samples']:>4d} "
              f"{s['cpu_total']*100:>7.2f}% {s['cpu_total_std']*100:>4.1f} "
              f"{s['rapl_w']:>9.2f}W {s['rapl_w_std']:>5.1f} "
              f"{s['baseline_w']:>9.2f}W")

    print()


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------

def generate_html(points, models, best, meta, dyn):
    """Generate HTML report with model comparison."""
    import datetime
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    n = len(points)
    u_total = [p["cpu_total"] for p in points]
    p_idle = dyn["p_idle"]
    dyn_best = dyn["best"]

    # For curve plotting, use total utilization as x-axis
    x_min, x_max = min(u_total), max(u_total)
    x_range = np.linspace(max(0, x_min - 0.02), min(1.0, x_max + 0.05), 200)

    # Scatter data (total power)
    scatter = json.dumps([{"x": round(p["cpu_total"], 5),
                           "y": round(p["rapl_w"], 2)}
                          for p in points])

    # Decomposition curves
    active_curve_y = _predict_poly(dyn_best["coeffs_asc"], x_range)
    total_curve = json.dumps([
        {"x": round(float(x), 5), "y": round(float(p_idle + y), 2)}
        for x, y in zip(x_range, active_curve_y)])
    active_scatter = json.dumps([
        {"x": round(p["cpu_total"], 5),
         "y": round(p["rapl_w"] - p["baseline_w"], 2)}
        for p in points])
    active_curve = json.dumps([
        {"x": round(float(x), 5), "y": round(float(y), 2)}
        for x, y in zip(x_range, active_curve_y)])
    p_active_100 = sum(c * (1.0 ** i) for i, c in
                        enumerate(dyn_best["coeffs_asc"]))

    # Per-model chart sections (each model gets its own chart)
    _poly_tmpl = (
        '<div class="%(cls)s">\n'
        '  <h3>%(name)s%(badge)s</h3>\n'
        '  <div style="font-size:13px;color:#636e72;margin-bottom:8px;">\n'
        '    <code>%(formula)s</code><br>\n'
        '    R&sup2; = %(r2)s &nbsp;|&nbsp; RMSE = %(rmse)sW</div>\n'
        '  <div class="chart-container-sm"><canvas id="%(id)s"></canvas></div>\n'
        '</div>\n'
        '<script>\n'
        "new Chart(document.getElementById('%(id)s'), {\n"
        "  type: 'scatter',\n"
        "  data: {\n"
        "    datasets: [\n"
        '      { label: "Measured", data: %(scatter)s,\n'
        '        borderColor: "#2c3e5080", backgroundColor: "#2c3e5060",\n'
        '        pointRadius: 2.5, showLine: false },\n'
        '      { label: "%(name)s fit", data: %(curve)s,\n'
        '        borderColor: "%(color)s", borderWidth: 2.5,\n'
        '        pointRadius: 0, showLine: true, fill: false, tension: 0.4 }\n'
        "    ]\n"
        "  },\n"
        "  options: {\n"
        "    responsive: true, maintainAspectRatio: false,\n"
        "    scales: {\n"
        "      x: { type: 'linear', title: { display: true, text: 'CPU Utilization' },\n"
        "           min: 0, ticks: { callback: v => (v * 100).toFixed(0) + '%%' } },\n"
        "      y: { title: { display: true, text: 'RAPL Power (W)' }, beginAtZero: false }\n"
        "    },\n"
        "    plugins: { legend: { display: false } }\n"
        "  }\n"
        "});\n"
        "</script>\n"
    )
    _mv_tmpl = (
        '<div class="%(cls)s">\n'
        '  <h3>%(name)s%(badge)s</h3>\n'
        '  <div style="font-size:13px;color:#636e72;margin-bottom:8px;">\n'
        '    <code>%(formula)s</code><br>\n'
        '    R&sup2; = %(r2)s &nbsp;|&nbsp; RMSE = %(rmse)sW</div>\n'
        '  <div class="chart-container-sm"><canvas id="%(id)s"></canvas></div>\n'
        '</div>\n'
        '<script>\n'
        "new Chart(document.getElementById('%(id)s'), {\n"
        "  type: 'scatter',\n"
        "  data: {\n"
        "    datasets: [\n"
        '      { label: "Actual vs Predicted", data: %(mvp)s,\n'
        '        borderColor: "%(color)s", backgroundColor: "%(color)s80",\n'
        '        pointRadius: 3, showLine: false },\n'
        '      { label: "Perfect fit", data: %(diag)s,\n'
        '        borderColor: "#bdc3c7", borderWidth: 1, borderDash: [4,4],\n'
        '        pointRadius: 0, showLine: true, fill: false }\n'
        "    ]\n"
        "  },\n"
        "  options: {\n"
        "    responsive: true, maintainAspectRatio: false,\n"
        "    scales: {\n"
        "      x: { type: 'linear', title: { display: true, text: 'Measured Power (W)' } },\n"
        "      y: { title: { display: true, text: 'Predicted Power (W)' } }\n"
        "    },\n"
        "    plugins: { legend: { display: false } }\n"
        "  }\n"
        "});\n"
        "</script>\n"
    )
    _poly_colors = {"poly1": "#e74c3c", "poly2": "#3498db"}
    _mv_colors = {"user_sys": "#27ae60", "cpu_freq": "#e67e22", "full": "#8e44ad"}
    model_charts_html = '<div class="model-grid">\n'
    _mv_heading_emitted = False

    for idx, m in enumerate(models):
        vals = {
            "cls": "model-panel",
            "name": m["name"],
            "badge": "",
            "formula": m["formula"],
            "r2": "%.4f" % m["stats"]["r2"],
            "rmse": "%.2f" % m["stats"]["rmse"],
            "id": "chart-model-%d" % idx,
            "scatter": scatter,
        }
        if m["model_type"] in ("poly1", "poly2"):
            y_curve = _predict_poly(m["coeffs_asc"], x_range)
            vals["color"] = _poly_colors[m["model_type"]]
            vals["curve"] = json.dumps([
                {"x": round(float(xv), 5), "y": round(float(yv), 2)}
                for xv, yv in zip(x_range, y_curve)])
            model_charts_html += _poly_tmpl % vals
        else:
            if not _mv_heading_emitted:
                model_charts_html += (
                    '</div>\n'
                    '<h3 style="margin-top:24px;margin-bottom:12px;color:#636e72;">'
                    'Multivariate Models &mdash; Measured vs Predicted</h3>\n'
                    '<p style="font-size:13px;color:#95a5a6;margin-bottom:12px;">'
                    'These models use multiple inputs, so they cannot be drawn as '
                    'curves on a utilization chart. Instead, each chart plots '
                    'measured RAPL power (x) against predicted power (y). '
                    'Points on the diagonal = perfect prediction.</p>\n'
                    '<div class="model-grid">\n'
                )
                _mv_heading_emitted = True
            vals["color"] = _mv_colors.get(m["model_type"], "#7f8c8d")
            vals["mvp"] = json.dumps([
                {"x": round(points[j]["rapl_w"], 2),
                 "y": round(float(m["y_pred"][j]), 2)}
                for j in range(len(points))])
            all_p = ([float(v) for v in m["y_pred"]]
                     + [p["rapl_w"] for p in points])
            vals["diag"] = json.dumps([
                {"x": round(min(all_p) - 5, 0),
                 "y": round(min(all_p) - 5, 0)},
                {"x": round(max(all_p) + 5, 0),
                 "y": round(max(all_p) + 5, 0)}])
            model_charts_html += _mv_tmpl % vals

    model_charts_html += '</div>\n'

    # Residual chart for decomposed model
    sorted_idx = np.argsort(u_total)
    u_arr_for_resid = np.array(u_total)
    dyn_pred = _predict_poly(dyn_best["coeffs_asc"], u_arr_for_resid) + p_idle
    resid_data = json.dumps([
        {"x": round(u_total[i], 5),
         "y": round(float(points[i]["rapl_w"] - dyn_pred[i]), 2)}
        for i in sorted_idx
    ])

    # Frequency vs utilization scatter
    freq_scatter = json.dumps([
        {"x": round(p["cpu_total"], 5), "y": round(p["freq_mhz"], 0)}
        for p in points
    ])

    # Marginal power bar chart: additional watts per additional worker
    sorted_pts = sorted(points, key=lambda p: p["workers"])
    bar_labels = json.dumps([p["label"] for p in sorted_pts])
    bar_power = json.dumps([round(p["rapl_w"], 1) for p in sorted_pts])
    bar_baseline = json.dumps([round(sorted_pts[0]["baseline_w"], 1)] * len(sorted_pts))
    # Delta power from baseline
    base_w = sorted_pts[0]["baseline_w"] if sorted_pts else 0
    bar_delta = json.dumps([round(p["rapl_w"] - base_w, 1) for p in sorted_pts])
    # Watts per worker (marginal efficiency)
    bar_wpw = json.dumps([round((p["rapl_w"] - base_w) / p["workers"], 1)
                          if p["workers"] > 0 else 0 for p in sorted_pts])

    # Model comparison table rows
    model_rows = ""
    for m in models:
        s = m["stats"]
        model_rows += (
            f'      <tr><td>{m["name"]}</td>'
            f'<td><code>{m["formula"]}</code></td>'
            f'<td>{m["k"]}</td>'
            f'<td>{s["r2"]:.4f}</td>'
            f'<td>{s["r2_adj"]:.4f}</td>'
            f'<td>{s["rmse"]:.2f}</td>'
            f'<td>{s["aic"]:.1f}</td></tr>\n'
        )

    # Data points table rows — aggregated by worker level
    summaries = _aggregate_by_worker(points)
    dp_rows = ""
    for s in summaries:
        dp_rows += (
            f'      <tr><td>{s["label"]}</td>'
            f'<td>{s["workers"]}</td>'
            f'<td>{s["n_samples"]}</td>'
            f'<td>{s["cpu_user"]*100:.2f}%</td>'
            f'<td>{s["cpu_sys"]*100:.2f}%</td>'
            f'<td>{s["cpu_total"]*100:.2f}% &plusmn;{s["cpu_total_std"]*100:.1f}</td>'
            f'<td>{s["freq_mhz"]:.0f}</td>'
            f'<td>{s["rapl_w"]:.1f} &plusmn;{s["rapl_w_std"]:.1f}</td>'
            f'<td>{s["baseline_w"]:.1f}</td></tr>\n'
        )

    # Correlation section
    u_arr = np.array(u_total)
    freq_arr = np.array([p["freq_mhz"] for p in points])
    rapl_arr = np.array([p["rapl_w"] for p in points])

    def _corr(a, b):
        if len(a) < 2:
            return 0.0
        return float(np.corrcoef(a, b)[0, 1])

    corr_u_p = _corr(u_arr, rapl_arr)
    corr_f_p = _corr(freq_arr, rapl_arr)
    corr_u_f = _corr(u_arr, freq_arr)

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Power Model — {meta['node']}</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #f5f6fa; color: #2c3e50; padding: 24px; }}

  .header {{ background: linear-gradient(135deg, #2c3e50, #2980b9); color: white;
             padding: 32px; border-radius: 12px; margin-bottom: 24px; }}
  .header h1 {{ font-size: 24px; margin-bottom: 4px; }}
  .header .meta {{ opacity: 0.85; font-size: 13px; }}

  .section {{ background: white; border-radius: 10px; padding: 24px;
              box-shadow: 0 2px 8px rgba(0,0,0,0.06); margin-bottom: 24px; }}
  .section h2 {{ font-size: 18px; margin-bottom: 16px; color: #2c3e50; }}

  .chart-container {{ position: relative; height: 420px; margin-bottom: 8px; }}
  .chart-container-sm {{ position: relative; height: 260px; margin-bottom: 8px; }}

  .profile-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
                    gap: 16px; margin-bottom: 24px; }}
  .profile-card {{ background: white; border-radius: 10px; padding: 20px; text-align: center;
                   box-shadow: 0 2px 8px rgba(0,0,0,0.06); }}
  .profile-card .label {{ font-size: 11px; color: #7f8c8d; text-transform: uppercase;
                          letter-spacing: 0.5px; margin-bottom: 4px; }}
  .profile-card .value {{ font-size: 28px; font-weight: 800; color: #2c3e50; }}
  .profile-card .unit {{ font-size: 14px; color: #7f8c8d; }}

  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th {{ background: #f8f9fa; padding: 10px 12px; text-align: left;
       font-weight: 600; border-bottom: 2px solid #dee2e6; }}
  td {{ padding: 8px 12px; border-bottom: 1px solid #eee; }}
  tr:hover td {{ background: #f8f9fa; }}
  code {{ background: #f1f2f6; padding: 2px 6px; border-radius: 4px; font-size: 12px; }}

  .eq-box {{ background: #f8f9fa; border: 2px solid #2980b9; border-radius: 10px;
             padding: 20px; text-align: center; margin-bottom: 24px; }}
  .eq-box .eq {{ font-size: 22px; font-weight: 700; color: #2c3e50; font-family: monospace; }}
  .eq-box .note {{ font-size: 13px; color: #7f8c8d; margin-top: 6px; }}

  .signal-tag {{ display: inline-block; padding: 2px 10px; border-radius: 12px;
                 font-size: 11px; font-weight: 600; margin-right: 4px; }}
  .tag-rapl {{ background: #ffeaa7; color: #d35400; }}
  .tag-ne {{ background: #dfe6e9; color: #2d3436; }}

  .model-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 20px; }}
  .model-panel {{ background: #fafbfc; border: 1px solid #e1e4e8; border-radius: 10px; padding: 16px; }}
  .model-panel h3 {{ font-size: 15px; margin-bottom: 6px; color: #2c3e50; }}
  .best-panel {{ border: 2px solid #27ae60; background: #f0fff4; }}

  .footer {{ text-align: center; color: #95a5a6; font-size: 12px; margin-top: 24px; }}
</style>
</head>
<body>

<div class="header">
  <h1>Machine Power Model — Raw Signal Analysis</h1>
  <div class="meta">Generated: {now_str} &nbsp;|&nbsp; Node: {meta['node']} ({meta['node_cpus']} CPUs)
    &nbsp;|&nbsp; RAPL zone: {meta['rapl_zone']}
    &nbsp;|&nbsp; {n} samples across {len(summaries)} worker levels</div>
  <div class="meta" style="margin-top:8px;">
    <span class="signal-tag tag-rapl">Y: RAPL power</span>
    <span class="signal-tag tag-ne">X: cpu_user</span>
    <span class="signal-tag tag-ne">X: cpu_sys</span>
    <span class="signal-tag tag-ne">X: freq_mhz</span>
    &mdash; No Kepler-derived metrics used
  </div>
</div>

<div class="eq-box">
  <div class="eq">P<sub>total</sub> = P<sub>idle</sub> + P<sub>active</sub>(U)</div>
  <div class="eq" style="font-size:16px;margin-top:8px;">
    P<sub>idle</sub> = {p_idle:.1f} W &nbsp;&nbsp;|&nbsp;&nbsp;
    {dyn_best['formula']}</div>
  <div class="note">
    Idle: measured baseline &plusmn;{dyn['p_idle_std']:.1f}W &nbsp;|&nbsp;
    Active: R&sup2; = {dyn_best['stats']['r2']:.4f},
    RMSE = {dyn_best['stats']['rmse']:.2f}W
    &nbsp;|&nbsp; {n} data points</div>
</div>

<div class="profile-grid">
  <div class="profile-card">
    <div class="label">Idle Power (measured)</div>
    <div class="value">{p_idle:.1f} <span class="unit">W</span></div>
  </div>
  <div class="profile-card">
    <div class="label">Active at 100%</div>
    <div class="value">{p_active_100:.1f} <span class="unit">W</span></div>
  </div>
  <div class="profile-card">
    <div class="label">Total at 100%</div>
    <div class="value">{p_idle + p_active_100:.0f} <span class="unit">W</span></div>
  </div>
  <div class="profile-card">
    <div class="label">Active R²</div>
    <div class="value">{dyn_best['stats']['r2']:.4f}</div>
  </div>
  <div class="profile-card">
    <div class="label">CPU Range</div>
    <div class="value">{min(u_total)*100:.1f}–{max(u_total)*100:.1f} <span class="unit">%</span></div>
  </div>
  <div class="profile-card">
    <div class="label">Power Range</div>
    <div class="value">{min(p['rapl_w'] for p in points):.0f}–{max(p['rapl_w'] for p in points):.0f} <span class="unit">W</span></div>
  </div>
</div>

<div class="section">
  <h2>Power Decomposition</h2>
  <div style="display:grid; grid-template-columns: 1fr 1fr; gap:24px;">
    <div>
      <h3 style="font-size:14px;color:#636e72;margin-bottom:8px;">Total Power = Idle + Active</h3>
      <div class="chart-container"><canvas id="chart-decomp"></canvas></div>
    </div>
    <div>
      <h3 style="font-size:14px;color:#636e72;margin-bottom:8px;">Active Power (above baseline)</h3>
      <div class="chart-container"><canvas id="chart-active"></canvas></div>
    </div>
  </div>
  <div style="margin-top:16px; font-size:13px; color:#636e72; line-height:1.7;">
    <p><strong>Left</strong>: Total RAPL power with the decomposed model overlaid.
      The dashed red line is P<sub>idle</sub> ({p_idle:.1f}W, measured baseline).
      The blue curve is P<sub>total</sub> = P<sub>idle</sub> + P<sub>active</sub>(U).
      The shaded region between them is the active power component.</p>
    <p style="margin-top:8px;"><strong>Right</strong>: Active power alone
      (each point = measured RAPL &minus; its baseline). The curve is fitted through the
      origin since active power is zero at zero utilization.</p>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-decomp'), {{
  type: 'scatter',
  data: {{
    datasets: [
      {{ label: "Measured (RAPL)", data: {scatter},
         borderColor: "#2c3e5060", backgroundColor: "#2c3e5050",
         pointRadius: 2.5, showLine: false, order: 2 }},
      {{ label: "P_idle = {p_idle:.1f}W", data: [{{x: 0, y: {p_idle:.1f}}}, {{x: 1, y: {p_idle:.1f}}}],
         borderColor: "#e74c3c", borderWidth: 1.5, borderDash: [6, 4],
         pointRadius: 0, showLine: true, fill: false, order: 1 }},
      {{ label: "P_total = P_idle + P_active(U)", data: {total_curve},
         borderColor: "#2980b9", borderWidth: 2.5,
         pointRadius: 0, showLine: true, fill: {{target: 1, above: 'rgba(41,128,185,0.12)'}},
         tension: 0.4, order: 0 }}
    ]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'linear', title: {{ display: true, text: 'CPU Utilization' }},
           min: 0, ticks: {{ callback: v => (v * 100).toFixed(0) + '%' }} }},
      y: {{ title: {{ display: true, text: 'Power (W)' }}, beginAtZero: false }}
    }},
    plugins: {{ legend: {{ position: 'top', labels: {{ font: {{ size: 11 }} }} }} }}
  }}
}});

new Chart(document.getElementById('chart-active'), {{
  type: 'scatter',
  data: {{
    datasets: [
      {{ label: "Active power (RAPL \u2212 baseline)", data: {active_scatter},
         borderColor: "#27ae6080", backgroundColor: "#27ae6060",
         pointRadius: 2.5, showLine: false }},
      {{ label: "{dyn_best['formula']}", data: {active_curve},
         borderColor: "#27ae60", borderWidth: 2.5,
         pointRadius: 0, showLine: true, fill: false, tension: 0.4 }}
    ]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'linear', title: {{ display: true, text: 'CPU Utilization' }},
           min: 0, ticks: {{ callback: v => (v * 100).toFixed(0) + '%' }} }},
      y: {{ title: {{ display: true, text: 'Active Power (W)' }}, beginAtZero: true }}
    }},
    plugins: {{ legend: {{ position: 'top', labels: {{ font: {{ size: 11 }} }} }} }}
  }}
}});
</script>

<div class="section">
  <h2>Kepler Attribution vs Regression Model</h2>
  <p style="font-size:13px; color:#636e72;">
    Kepler attributes power proportionally to CPU time share:
    <code>workload_power = (process_cpu / total_cpu) &times; RAPL</code>.
    At low utilization, most of the power increase caused by the workload lands in
    &ldquo;unattributed&rdquo; (idle) power. The regression model instead measures
    how power <em>changes</em> with utilization, attributing the full marginal cost
    to the workload.
  </p>
  <div style="overflow-x:auto;">
    <table style="width:100%; border-collapse:collapse; font-size:13px; margin:16px 0;">
      <thead>
        <tr style="background:#f5f6fa; border-bottom:2px solid #ddd;">
          <th style="padding:8px; text-align:left;">Workers</th>
          <th style="padding:8px; text-align:right;">CPU %</th>
          <th style="padding:8px; text-align:right;">RAPL (W)</th>
          <th style="padding:8px; text-align:right;">Kepler<br>Attributed</th>
          <th style="padding:8px; text-align:right;">Kepler<br>Unattributed</th>
          <th style="padding:8px; text-align:right;">Regression<br>Attributed</th>
          <th style="padding:8px; text-align:right;">Measured<br>Baseline</th>
        </tr>
      </thead>
      <tbody>"""

    # Build comparison table rows
    summaries = _aggregate_by_worker(points)
    dyn_coeffs = dyn_best["coeffs_asc"]
    for s in summaries:
        u = s["cpu_total"]
        regression_active = sum(c * (u ** i) for i, c in enumerate(dyn_coeffs))
        html += f"""
        <tr style="border-bottom:1px solid #eee;">
          <td style="padding:8px;">{s['workers']}w</td>
          <td style="padding:8px; text-align:right;">{u*100:.1f}%</td>
          <td style="padding:8px; text-align:right;">{s['rapl_w']:.1f}</td>
          <td style="padding:8px; text-align:right; color:#e67e22;">{s['kepler_active_w']:.1f}</td>
          <td style="padding:8px; text-align:right; color:#95a5a6;">{s['kepler_idle_w']:.1f}</td>
          <td style="padding:8px; text-align:right; color:#27ae60;">{regression_active:.1f}</td>
          <td style="padding:8px; text-align:right;">{s['baseline_w']:.1f}</td>
        </tr>"""

    html += f"""
      </tbody>
    </table>
  </div>
  <p style="font-size:12px; color:#95a5a6;">
    <strong>Kepler Attributed</strong>: <code>kepler_node_cpu_active_watts</code> &mdash;
    power assigned to workloads by CPU time ratio.<br>
    <strong>Kepler Unattributed</strong>: <code>kepler_node_cpu_idle_watts</code> &mdash;
    RAPL minus attributed (misleadingly labeled &ldquo;idle&rdquo;).<br>
    <strong>Regression Attributed</strong>: P<sub>active</sub>(U) from the decomposed model
    &mdash; the power increase above measured baseline caused by utilization U.<br>
    <strong>Measured Baseline</strong>: Average RAPL reading before any workload runs
    (true idle power).
  </p>
  <div class="chart-container" style="height:350px;">
    <canvas id="chart-kepler-vs-regression"></canvas>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-kepler-vs-regression'), {{
  type: 'bar',
  data: {{
    labels: {json.dumps([f"{s['workers']}w ({s['cpu_total']*100:.0f}%)" for s in summaries])},
    datasets: [
      {{ label: 'Kepler Attributed (W)',
         data: {json.dumps([round(s['kepler_active_w'], 1) for s in summaries])},
         backgroundColor: 'rgba(230,126,34,0.7)', borderColor: 'rgba(230,126,34,1)', borderWidth: 1 }},
      {{ label: 'Regression Attributed (W)',
         data: {json.dumps([round(sum(c * (s['cpu_total'] ** i) for i, c in enumerate(dyn_coeffs)), 1) for s in summaries])},
         backgroundColor: 'rgba(39,174,96,0.7)', borderColor: 'rgba(39,174,96,1)', borderWidth: 1 }},
      {{ label: 'Actual Increase (RAPL - Baseline)',
         data: {json.dumps([round(s['rapl_w'] - s['baseline_w'], 1) for s in summaries])},
         backgroundColor: 'rgba(52,152,219,0.3)', borderColor: 'rgba(52,152,219,1)', borderWidth: 1 }}
    ]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      y: {{ title: {{ display: true, text: 'Workload Power (W)' }}, beginAtZero: true }}
    }},
    plugins: {{
      legend: {{ position: 'top' }},
      title: {{ display: true, text: 'How much power does the workload consume?',
                font: {{ size: 14 }} }}
    }}
  }}
}});
</script>

<div class="section">
  <h2>How This Works</h2>
  <dl style="font-size:13px; line-height:1.8; color:#636e72;">
    <dt style="font-weight:600; color:#2c3e50;">Why decompose power?</dt>
    <dd>Server power has two components: <em>idle power</em> (consumed even with no workload) and
        <em>active power</em> (driven by the workload). Separating them gives cleaner,
        physically meaningful models &mdash; the idle component is a constant baseline, and the
        active component scales with CPU utilization.</dd>

    <dt style="font-weight:600; color:#2c3e50; margin-top:12px;">Idle Power (P<sub>idle</sub>)</dt>
    <dd>Measured directly &mdash; the average RAPL power reading taken before any workload runs.
        Not modeled, just measured. Shown &plusmn;std to indicate measurement noise:
        <code>P_idle = {p_idle:.1f} &plusmn; {dyn['p_idle_std']:.1f} W</code>.</dd>

    <dt style="font-weight:600; color:#2c3e50; margin-top:12px;">Active Power (P<sub>active</sub>)</dt>
    <dd>Total RAPL power minus the baseline for each measurement. Fitted as a function of CPU
        utilization, <strong>constrained to pass through the origin</strong> (zero utilization = zero
        active power).
        <ul style="margin-top:6px; padding-left:20px;">
          <li><strong>Active Linear</strong>: <code>P_active = b&middot;U</code> &mdash; assumes each
              percent of CPU costs the same watts. Simple, but misses frequency scaling effects.</li>
          <li><strong>Active Quadratic</strong>: <code>P_active = b&middot;U + c&middot;U&sup2;</code>
              &mdash; allows the per-unit cost to change with load. Negative <em>c</em> means
              diminishing returns (sub-linear scaling); positive <em>c</em> means super-linear
              (thermal/frequency effects).</li>
        </ul></dd>

    <dt style="font-weight:600; color:#2c3e50; margin-top:12px;">Model Selection</dt>
    <dd>Uses AICc (Akaike Information Criterion, corrected for small samples) to penalize
        complexity. Between models within 2 AICc, the simpler one is preferred.</dd>

    <dt style="font-weight:600; color:#2c3e50; margin-top:12px;">What U means</dt>
    <dd><code>U = cpu_user + cpu_sys</code> from node-exporter, averaged per core (range 0 to 1).
        This captures total CPU utilization without kernel/user distinction.</dd>
  </dl>
</div>

<div class="section">
  <h2>Alternative: Total-Power Fits</h2>
  <p style="font-size:13px; color:#636e72; margin-bottom:16px; line-height:1.7;">
    These models fit total power directly with a <strong>free intercept</strong> (not fixed to the
    measured baseline). They are shown for reference &mdash; the primary model is the decomposed form
    above. The free intercept may differ from the measured idle power ({p_idle:.1f}W) because the
    regression distributes error differently when the intercept is unconstrained.</p>
{model_charts_html}</div>

<div class="section">
  <h2>Residuals — Decomposed Model (P<sub>idle</sub> + P<sub>active</sub>)</h2>
  <div class="chart-container-sm">
    <canvas id="chart-resid"></canvas>
  </div>
  <p style="margin-top:12px; font-size:13px; color:#636e72; line-height:1.7;">
    Each point is <code>measured RAPL power &minus; predicted power</code>, where
    predicted = P<sub>idle</sub> + P<sub>active</sub>(U) using the decomposed model
    (<code>{dyn_best['formula']}</code>, with P<sub>idle</sub> = {p_idle:.1f}W).
    Points near zero indicate a good fit. Systematic patterns (e.g. residuals curving
    up or down at certain utilization levels) suggest the model is missing structure
    in the data.</p>
</div>
<script>
new Chart(document.getElementById('chart-resid'), {{
  type: 'scatter',
  data: {{
    datasets: [
      {{ label: "Residual (measured − predicted)", data: {resid_data},
         borderColor: "#e74c3c", backgroundColor: "#e74c3c",
         pointRadius: 5, showLine: false }},
      {{ label: "Zero", data: [{{x: 0, y: 0}}, {{x: 1, y: 0}}],
         borderColor: "#bdc3c7", borderWidth: 1, borderDash: [4,4],
         pointRadius: 0, showLine: true, fill: false }}
    ]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'linear', title: {{ display: true, text: 'CPU Utilization' }},
           min: 0, ticks: {{ callback: v => (v * 100).toFixed(0) + '%' }} }},
      y: {{ title: {{ display: true, text: 'Residual (W)' }} }}
    }},
    plugins: {{ legend: {{ display: false }} }}
  }}
}});
</script>

<div class="section">
  <h2>Frequency vs Utilization</h2>
  <p style="font-size:13px; color:#7f8c8d; margin-bottom:12px;">
    Average CPU frequency at each utilization level (steady-state). Higher load triggers higher P-states.</p>
  <div class="chart-container-sm">
    <canvas id="chart-freq-util"></canvas>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-freq-util'), {{
  type: 'scatter',
  data: {{
    datasets: [{{
      label: "Avg Frequency", data: {freq_scatter},
      borderColor: "#9b59b6", backgroundColor: "#9b59b6",
      pointRadius: 6, showLine: true, tension: 0.3, fill: false
    }}]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'linear', title: {{ display: true, text: 'CPU Utilization' }},
           min: 0, ticks: {{ callback: v => (v * 100).toFixed(0) + '%' }} }},
      y: {{ title: {{ display: true, text: 'Frequency (MHz)' }} }}
    }},
    plugins: {{ legend: {{ display: false }} }}
  }}
}});
</script>

<div class="section">
  <h2>Power Scaling</h2>
  <div style="display:grid; grid-template-columns: 1fr 1fr; gap:24px;">
    <div>
      <div class="chart-container-sm"><canvas id="chart-bar-abs"></canvas></div>
    </div>
    <div>
      <div class="chart-container-sm"><canvas id="chart-bar-wpw"></canvas></div>
    </div>
  </div>
  <div style="margin-top:16px; font-size:13px; color:#636e72; line-height:1.7;">
    <p><strong>Total Power</strong> (left): Stacked bar showing baseline power (grey, measured
      before load) and dynamic power (blue, the additional power drawn by the workload).
      The full bar height is the total RAPL power at each worker level.</p>
    <p style="margin-top:8px;"><strong>Watts per Worker</strong> (right): Total dynamic power
      divided by the number of workers &mdash; i.e. how many additional watts each worker
      costs on average: <code>(P_total &minus; P_baseline) / N_workers</code>.
      If this value decreases with more workers, it means each additional worker costs
      less power than the previous one (sub-linear scaling, common due to shared
      infrastructure overhead being amortized). If it increases, each worker costs more
      (super-linear, e.g. from thermal throttling).</p>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-bar-abs'), {{
  type: 'bar',
  data: {{
    labels: {bar_labels},
    datasets: [
      {{ label: "Baseline", data: {bar_baseline},
         backgroundColor: "#bdc3c7", borderRadius: 4 }},
      {{ label: "Dynamic (above baseline)", data: {bar_delta},
         backgroundColor: "#3498db", borderRadius: 4 }}
    ]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ stacked: true, title: {{ display: true, text: 'Worker Level' }} }},
      y: {{ stacked: true, title: {{ display: true, text: 'Power (W)' }}, beginAtZero: true }}
    }},
    plugins: {{ title: {{ display: true, text: 'Total Power by Worker Level' }} }}
  }}
}});

new Chart(document.getElementById('chart-bar-wpw'), {{
  type: 'bar',
  data: {{
    labels: {bar_labels},
    datasets: [{{ label: "W/worker", data: {bar_wpw},
      backgroundColor: "#e67e22", borderRadius: 4 }}]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ title: {{ display: true, text: 'Worker Level' }} }},
      y: {{ title: {{ display: true, text: 'Watts per Worker' }}, beginAtZero: true }}
    }},
    plugins: {{ title: {{ display: true, text: 'Watts per Worker' }} }}
  }}
}});
</script>

<div class="section">
  <h2>Total-Power Model Comparison (reference)</h2>
  <table>
    <thead>
      <tr><th>Model</th><th>Equation</th><th>Params (k)</th>
          <th>R²</th><th>adj.R²</th><th>RMSE (W)</th><th>AICc</th></tr>
    </thead>
    <tbody>
{model_rows}    </tbody>
  </table>
  <div style="margin-top:16px; font-size:13px; color:#636e72; line-height:1.7;">
    <p>These are the total-power models from the &ldquo;Alternative&rdquo; section above.
      The intercept in each model is a <em>free parameter</em> &mdash; it may differ from the
      measured idle power because the regression distributes error differently.</p>
    <p style="margin-top:8px;"><strong>Linear</strong> and <strong>Quadratic</strong>
      fit power as a function of total CPU utilization: <code>P = f(U)</code>, where
      <code>U = cpu_user + cpu_sys</code>.</p>
    <p style="margin-top:8px;"><strong>User + System</strong>, <strong>CPU + Freq</strong>,
      and <strong>Full</strong> are multivariate models shown as measured-vs-predicted
      scatter plots (points on the diagonal = perfect prediction).</p>
  </div>
</div>

<div class="section">
  <h2>Signal Correlations</h2>
  <table style="max-width:400px">
    <thead><tr><th>Pair</th><th>Pearson r</th></tr></thead>
    <tbody>
      <tr><td>CPU Utilization ↔ RAPL Power</td><td>{corr_u_p:.4f}</td></tr>
      <tr><td>Frequency ↔ RAPL Power</td><td>{corr_f_p:.4f}</td></tr>
      <tr><td>CPU Utilization ↔ Frequency</td><td>{corr_u_f:.4f}</td></tr>
    </tbody>
  </table>
  <p style="margin-top:12px; font-size:13px; color:#636e72;">
    If CPU utilization and frequency are highly correlated (r &gt; 0.9),
    adding frequency as a predictor may not add explanatory power — it's
    collinear with CPU usage (both increase together under load).</p>
</div>

<div class="section">
  <h2>Raw Data Points</h2>
  <table>
    <thead>
      <tr><th>Level</th><th>Workers</th><th>Samples</th><th>CPU User</th><th>CPU Sys</th>
          <th>CPU Total</th><th>Freq (MHz)</th><th>RAPL (W)</th><th>Baseline (W)</th></tr>
    </thead>
    <tbody>
{dp_rows}    </tbody>
  </table>
  <p style="margin-top:8px; font-size:12px; color:#95a5a6;">
    CPU user/sys = avg per-core utilization from node-exporter (0–100%).
    RAPL = total package power from hardware. Baseline = before-load RAPL reading.</p>
</div>

<div class="section">
  <h2>Methodology</h2>
  <dl style="font-size:13px; line-height:1.8; color:#636e72;">
    <dt style="font-weight:600; color:#2c3e50;">Data sources</dt>
    <dd><strong>RAPL power</strong>: read from hardware via <code>/sys/class/powercap</code>,
        exposed as <code>kepler_node_cpu_watts</code> (this is a passthrough, not a model).
        <strong>CPU metrics</strong>: from node-exporter (<code>node_cpu_seconds_total</code>,
        <code>node_cpu_frequency_hertz</code>).</dd>

    <dt style="font-weight:600; color:#2c3e50; margin-top:10px;">What we're NOT using</dt>
    <dd>Kepler's derived power decomposition (<code>active_watts</code>, <code>idle_watts</code>,
        <code>pod_watts</code>, <code>cpu_usage_ratio</code>) — these are model outputs
        from Kepler, not raw measurements. We fit our own model from raw signals.</dd>

    <dt style="font-weight:600; color:#2c3e50; margin-top:10px;">Model selection</dt>
    <dd>AICc (small-sample corrected AIC) with parsimony preference: among models within
        2 AICc units of the best, we pick the simplest. Hard constraint: max parameters
        ≤ n_datapoints / 3 to prevent overfitting.</dd>

    <dt style="font-weight:600; color:#2c3e50; margin-top:10px;">Interpretation</dt>
    <dd>The model intercept approximates idle power — the power consumed at zero CPU utilization.
        Compare with the measured baseline (pre-load RAPL reading) for validation.
        If the quadratic term is significant, the power-vs-utilization relationship is
        non-linear (common with frequency scaling — more power per unit of work at high load).</dd>
  </dl>
</div>

<div class="footer">
  Generated by repeatability-test/model.py &mdash; raw signal analysis
</div>

</body>
</html>"""

    return html


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Fit power models from raw signals (RAPL + node-exporter)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            'Examples:\n'
            '  python3 model.py results-scaling-*/ -o model-report.html\n'
            '  python3 model.py results-scaling-*/ --no-html\n'
        ),
    )
    parser.add_argument("input_dir",
                        help="Directory containing *w.json files (or subdirs)")
    parser.add_argument("-o", "--output", default="model-report.html",
                        help="Output HTML file (default: model-report.html)")
    parser.add_argument("--no-html", action="store_true",
                        help="Skip HTML generation, print summary only")
    args = parser.parse_args()

    files = discover_json_files(args.input_dir)
    if not files:
        print("ERROR: No *w.json files found.", file=sys.stderr)
        sys.exit(1)

    points, meta = extract_data_points(files)
    if len(points) < 3:
        print("ERROR: Need at least 3 data points for model fitting.",
              file=sys.stderr)
        sys.exit(1)

    print(f"Loaded {len(points)} data points from {len(files)} files")

    models = fit_all_models(points)
    best = select_best(models, len(points))
    dyn = fit_dynamic_models(points)
    print_summary(points, models, best, meta, dyn)

    if not args.no_html:
        html = generate_html(points, models, best, meta, dyn)
        output_path = args.output
        if not os.path.isabs(output_path) and os.path.isdir(args.input_dir):
            output_path = os.path.join(args.input_dir, output_path)
        with open(output_path, "w") as f:
            f.write(html)
        print(f"Report written to {output_path}")


if __name__ == "__main__":
    main()
