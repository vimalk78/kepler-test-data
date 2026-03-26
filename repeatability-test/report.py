#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 The Kepler Authors
# SPDX-License-Identifier: Apache-2.0

"""
Generate an HTML report from repeatability test results.

Reads one or more JSON outputs from run.py, queries Thanos for time-series
data, and generates a self-contained tabbed HTML report with Chart.js charts.
Stability metrics (CV%, sigma) are emphasized over raw values.

Usage:
    # Single test
    python3 report.py results.json -o report.html

    # Multiple tests as tabs
    python3 report.py -o report.html \\
      --test "CPU 8w@75%" results-8w75.json \\
      --test "CPU 16w@90%" results-16w90.json
"""

import argparse
import datetime
import json
import math
import subprocess
import sys
import urllib3

try:
    import requests
except ImportError:
    print("ERROR: 'requests' package required. Install with: pip install requests")
    sys.exit(1)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

METRIC_LABELS = {
    "rapl_w": "RAPL Power (W)",
    "active_w": "Attributed Power (W)",
    "idle_w": "Unattributed Power (W)",
    "cpu_ratio": "CPU Usage Ratio",
    "cpu_user": "CPU User %",
    "cpu_sys": "CPU System %",
    "freq_mhz": "CPU Freq (MHz)",
    "pod_w": "Pod Power (W)",
}

CHART_GROUPS = [
    {
        "id": "node-power",
        "title": "Node Power \u2014 RAPL {rapl_zones} (Watts)",
        "metrics": ["rapl_w", "idle_w"],
        "colors": ["#e74c3c", "#3498db"],
    },
    {
        "id": "workload-power",
        "title": "Workload Power \u2014 Kepler attribution (Watts)",
        "metrics": ["active_w", "pod_w"],
        "colors": ["#e67e22", "#2ecc71"],
    },
    {
        "id": "cpu-ratio",
        "title": "CPU Usage Ratio",
        "metrics": ["cpu_ratio"],
        "colors": ["#9b59b6"],
    },
    {
        "id": "cpu-util",
        "title": "CPU Utilization (User + System)",
        "metrics": ["cpu_user", "cpu_sys"],
        "colors": ["#1abc9c", "#f39c12"],
    },
    {
        "id": "freq",
        "title": "CPU Frequency (MHz)",
        "metrics": ["freq_mhz"],
        "colors": ["#34495e"],
    },
]

# Seconds trimmed from end of each run window for CV calculation, to exclude
# wind-down transients and termination artifacts (e.g. 0W pod power).
CV_END_TRIM = 5

SUMMARY_METRICS = ["rapl_w", "active_w", "idle_w", "pod_w",
                   "cpu_ratio", "cpu_user", "cpu_sys", "freq_mhz"]
# Cards shown after each chart group
CHART_CARDS = {
    "node-power": ["rapl_w", "idle_w"],
    "workload-power": ["active_w", "pod_w"],
    "cpu-ratio": ["cpu_ratio"],
    "cpu-util": ["cpu_user", "cpu_sys"],
    "freq": ["freq_mhz"],
}


def get_token() -> str:
    result = subprocess.run(["oc", "whoami", "-t"], capture_output=True, text=True, timeout=30)
    return result.stdout.strip()


def query_range(thanos_url: str, token: str, promql: str,
                start: float, end: float, step: str = "15s") -> list:
    """Query Thanos for time-series data. Returns list of [timestamp, value] pairs."""
    try:
        resp = requests.get(
            f"{thanos_url}/api/v1/query_range",
            params={"query": promql, "start": start, "end": end, "step": step},
            headers={"Authorization": f"Bearer {token}"},
            verify=False,
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        print(f"  WARNING: range query failed: {e}", file=sys.stderr)
        return []

    if data.get("status") != "success":
        return []

    results = data.get("data", {}).get("result", [])
    if not results:
        return []

    if len(results) == 1:
        return [[v[0], float(v[1])] for v in results[0]["values"]
                if v[1] != "NaN"]

    by_ts = {}
    for series in results:
        for ts, val in series["values"]:
            if val != "NaN":
                by_ts.setdefault(ts, 0.0)
                by_ts[ts] += float(val)
    return [[ts, v] for ts, v in sorted(by_ts.items())]


def compute_stats(values: list) -> dict:
    if not values:
        return {"mean": 0, "stddev": 0, "cv_pct": 0, "min": 0, "max": 0}
    n = len(values)
    mean = sum(values) / n
    if n > 1:
        variance = sum((x - mean) ** 2 for x in values) / (n - 1)
        stddev = math.sqrt(variance)
    else:
        stddev = 0.0
    cv_pct = (stddev / mean * 100) if mean != 0 else 0.0
    return {"mean": mean, "stddev": stddev, "cv_pct": cv_pct,
            "min": min(values), "max": max(values)}


def cv_color(cv: float) -> str:
    if cv < 5:
        return "#27ae60"
    if cv < 10:
        return "#f39c12"
    return "#e74c3c"


def cv_label(cv: float) -> str:
    if cv < 5:
        return "Stable"
    if cv < 10:
        return "Moderate"
    return "Unstable"


def fmt(key: str, val: float) -> str:
    if key == "freq_mhz":
        return f"{val:.0f}"
    if key in ("cpu_ratio", "cpu_user", "cpu_sys"):
        return f"{val:.4f}"
    return f"{val:.2f}"


def auto_label(config: dict) -> str:
    """Generate a tab label from test config."""
    # New pi-calc format
    iters = config.get("iterations")
    if iters is not None:
        digits = config.get("pi_digits", "?")
        n_runs = len(iters) if isinstance(iters, list) else "?"
        workers = config.get("workers", 1)
        suffix = f" ({workers}w)" if workers > 1 else ""
        return f"Pi {digits}d x{n_runs} runs{suffix}"
    # Legacy stress-ng format
    w = config.get("cpu_workers", "?")
    load = config.get("cpu_load", "?")
    d = config.get("duration", "?")
    return f"CPU {w}w@{load}% ({d}s)"


def summarize_from_timeseries(timeseries: dict, runs: list) -> dict:
    """Compute summary stats from time-series points within steady-state windows.

    Uses all time-series data points from [during_snapshot, load_end] for each
    run — the period after stabilization when metrics have settled. This
    excludes ramp-up/ramp-down transients that would inflate CV%.
    Falls back to the original per-run instant snapshots if timeseries
    data is unavailable.
    """
    # Build list of steady-state intervals (after stabilize, before wind-down)
    intervals = []
    for r in runs:
        # Use the "during" snapshot timestamp as the start (taken after stabilize)
        during_ts = r.get("during", {}).get("timestamp", 0)
        end = r.get("load_end", 0)
        if during_ts and end:
            intervals.append((during_ts, end))

    summary = {}
    for key in SUMMARY_METRICS:
        points = timeseries.get(key, [])
        if points and intervals:
            # Collect values within any steady-state load window, trimming
            # 15s from the end to exclude wind-down / termination artifacts.
            values = [v for ts, v in points
                      if any(s <= ts < (e - CV_END_TRIM) for s, e in intervals)]
        else:
            # Fallback: instant snapshots from run data
            values = [r["during"][key] for r in runs if key in r.get("during", {})]

        stats = compute_stats(values)
        stats["n_samples"] = len(values)
        summary[key] = stats

    return summary


def generate_tab_content(idx: int, data: dict, timeseries: dict) -> str:
    """Generate HTML content for one test tab."""
    config = data["config"]
    runs = data["runs"]
    summary = summarize_from_timeseries(timeseries, runs)
    test_start = data.get("test_start", 0)
    duration_total = data.get("test_end", 0) - test_start
    node_str = config.get("node") or "all nodes"

    # Build run phase annotations using actual load timestamps when available
    annotations = []
    cv_windows = []
    for r in runs:
        load_start = r.get("load_start", 0)
        load_end = r.get("load_end", 0)
        during_ts = r.get("during", {}).get("timestamp", 0)
        if load_start and load_end:
            annotations.append({
                "run": r["run"],
                "start": load_start - test_start,
                "end": load_end - test_start,
            })
        # CV window: [during_snapshot, load_end - CV_END_TRIM]
        if during_ts and load_end:
            cv_windows.append({
                "run": r["run"],
                "start": during_ts - test_start,
                "end": (load_end - CV_END_TRIM) - test_start,
            })

    # Convert timeseries to relative timestamps, inserting null points where
    # gaps exceed 2× the median step so Chart.js (with spanGaps: false) breaks
    # the line instead of drawing a misleading connection across cooldown gaps.
    ts_datasets = {}
    for key, points in timeseries.items():
        # Detect actual step from the data
        if len(points) >= 2:
            deltas = sorted(p[0] - points[i][0] for i, p in enumerate(points[1:]))
            median_step = deltas[len(deltas) // 2]
        else:
            median_step = 15
        gap_threshold = median_step * 2.5

        converted = []
        for i, p in enumerate(points):
            if i > 0 and (p[0] - points[i - 1][0]) > gap_threshold:
                converted.append({"x": points[i - 1][0] - test_start + median_step, "y": None})
            converted.append({"x": p[0] - test_start, "y": p[1]})
        ts_datasets[key] = converted

    html = ""

    # Determine RAPL zone from config (selected at test time)
    rapl_zone = config.get("rapl_zone", "")
    if rapl_zone:
        zones_str = rapl_zone
        rapl_warning = ""
    else:
        # Fallback: try to pick from rapl_zones list (older data)
        rapl_zones = config.get("rapl_zones", [])
        zone_names = [z.replace("aggregated-", "") for z in rapl_zones]
        if "package" in zone_names:
            zones_str = rapl_zones[zone_names.index("package")]
        elif "core" in zone_names:
            zones_str = rapl_zones[zone_names.index("core")]
        elif rapl_zones:
            zones_str = ", ".join(rapl_zones)
        else:
            zones_str = "unknown"

        if zones_str == "unknown":
            rapl_warning = (' <span style="color:#e74c3c;font-weight:600">'
                            '&#9888; No package or core zone detected</span>')
        else:
            rapl_warning = ""

    # Test config summary — handle both pi-calc and legacy stress-ng formats
    node_cpus = config.get("node_cpus", 0)
    node_cpus_str = f" ({node_cpus} CPUs)" if node_cpus else ""

    iters = config.get("iterations")
    if iters is not None:
        # Pi-calc format
        digits = config.get("pi_digits", "?")
        stabilize = config.get("stabilize", "?")
        cooldown = config.get("cooldown", "?")
        workers = config.get("workers", 1)
        iters_str = ", ".join(str(x) for x in iters) if isinstance(iters, list) else str(iters)
        n_runs = len(iters) if isinstance(iters, list) else "?"
        workers_str = f"Workers: {workers}" if workers > 1 else "Workers: 1"
        if node_cpus and workers:
            workers_str += f" (~{workers/node_cpus*100:.0f}% CPU)"
        html += f"""<div class="test-meta">
  Node: {node_str}{node_cpus_str} &nbsp;|&nbsp;
  Runs: {n_runs} &nbsp;|&nbsp;
  {workers_str} &nbsp;|&nbsp;
  Pi digits: {digits} &nbsp;|&nbsp;
  Iterations: [{iters_str}] &nbsp;|&nbsp;
  Stabilize: {stabilize}s &nbsp;|&nbsp;
  Cooldown: {cooldown}s &nbsp;|&nbsp;
  Total: {duration_total:.0f}s &nbsp;|&nbsp;
  RAPL zones: {zones_str}{rapl_warning}
</div>
"""
    else:
        # Legacy stress-ng format
        workers = config.get("cpu_workers", "?")
        load_pct = config.get("cpu_load", "?")
        try:
            effective_cores = workers * load_pct / 100
            workers_str = f"{workers}/{node_cpus}" if node_cpus else str(workers)
            node_load_str = f" = {effective_cores:.0f} cores ({effective_cores/node_cpus*100:.0f}% node load)" if node_cpus else ""
        except (TypeError, ZeroDivisionError):
            workers_str = str(workers)
            node_load_str = ""
        html += f"""<div class="test-meta">
  Node: {node_str}{node_cpus_str} &nbsp;|&nbsp;
  Runs: {config.get('runs', '?')} &nbsp;|&nbsp;
  Duration: {config.get('duration', '?')}s &nbsp;|&nbsp;
  Cooldown: {config.get('cooldown', '?')}s &nbsp;|&nbsp;
  Workers: {workers_str} @ {load_pct}%{node_load_str} &nbsp;|&nbsp;
  Total: {duration_total:.0f}s
</div>
"""

    # --- Charts + CV cards grouped together ---
    for group in CHART_GROUPS:
        chart_id = f"{group['id']}-{idx}"
        group_title = group["title"].replace("{rapl_zones}", zones_str)
        datasets_js = []
        for i, metric_key in enumerate(group["metrics"]):
            points = ts_datasets.get(metric_key, [])
            color = group["colors"][i]
            label = METRIC_LABELS.get(metric_key, metric_key)
            datasets_js.append(
                f'{{ label: "{label}", data: {json.dumps(points)}, '
                f'borderColor: "{color}", backgroundColor: "{color}20", '
                f'borderWidth: 1.5, pointRadius: 2, fill: false, tension: 0, spanGaps: false }}'
            )

        annotation_js = []
        for ann in annotations:
            annotation_js.append(
                f'{{ type: "box", xMin: {ann["start"]:.1f}, xMax: {ann["end"]:.1f}, '
                f'backgroundColor: "rgba(231,76,60,0.08)", borderColor: "rgba(231,76,60,0.3)", '
                f'borderWidth: 1, label: {{ display: true, content: "Run {ann["run"]}", '
                f'position: "start", font: {{ size: 10 }} }} }}'
            )
        # CV window markers: vertical dashed lines showing the data range used
        # for CV% calculation (after stabilize, before wind-down trim)
        for cw in cv_windows:
            annotation_js.append(
                f'{{ type: "line", xMin: {cw["start"]:.1f}, xMax: {cw["start"]:.1f}, '
                f'borderColor: "rgba(46,204,113,0.6)", borderWidth: 1.5, '
                f'borderDash: [4, 4] }}'
            )
            annotation_js.append(
                f'{{ type: "line", xMin: {cw["end"]:.1f}, xMax: {cw["end"]:.1f}, '
                f'borderColor: "rgba(46,204,113,0.6)", borderWidth: 1.5, '
                f'borderDash: [4, 4] }}'
            )

        html += f"""<div class="section">
  <h2>{group_title}</h2>
  <div class="chart-container">
    <canvas id="chart-{chart_id}"></canvas>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-{chart_id}'), {{
  type: 'line',
  data: {{ datasets: [{', '.join(datasets_js)}] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'linear', title: {{ display: true, text: 'Time (s)' }},
           ticks: {{ callback: v => v + 's' }} }},
      y: {{ title: {{ display: true, text: '{group_title}' }}, beginAtZero: false }}
    }},
    plugins: {{
      annotation: {{ annotations: [{', '.join(annotation_js)}] }},
      legend: {{ position: 'top' }},
      tooltip: {{ mode: 'index', intersect: false }}
    }},
    interaction: {{ mode: 'nearest', axis: 'x', intersect: false }}
  }}
}});
</script>

"""

        # CV cards for this chart group
        card_keys = CHART_CARDS.get(group["id"], [])
        if card_keys:
            html += '<div class="grid">\n'
            for key in card_keys:
                if key not in summary:
                    continue
                s = summary[key]
                color = cv_color(s["cv_pct"])
                stability = cv_label(s["cv_pct"])
                n = s.get("n_samples", 0)
                html += f"""  <div class="card">
    <div class="card-label">{METRIC_LABELS[key]}</div>
    <div class="card-cv" style="color:{color}">CV {s['cv_pct']:.1f}%</div>
    <div class="card-stability" style="background:{color}">{stability}</div>
    <div class="card-mean">&mu; {fmt(key, s['mean'])} &plusmn; {fmt(key, s['stddev'])}</div>
    <div class="card-range">{fmt(key, s['min'])} &mdash; {fmt(key, s['max'])}</div>
    <div class="card-range">n={n} samples</div>
  </div>
"""
            html += '</div>\n\n'

    # --- Per-run bar chart ---
    run_labels = [f"Run {r['run']}" for r in runs]
    bar_metrics = ["rapl_w", "active_w", "pod_w"]
    bar_colors = ["#e74c3c", "#e67e22", "#2ecc71"]
    bar_datasets = []
    for i, key in enumerate(bar_metrics):
        values = [r["during"][key] for r in runs]
        bar_datasets.append(
            f'{{ label: "{METRIC_LABELS[key]}", data: {json.dumps(values)}, '
            f'backgroundColor: "{bar_colors[i]}CC" }}'
        )

    html += f"""<div class="section">
  <h2>Per-Run Comparison (During Load)</h2>
  <div class="chart-container">
    <canvas id="chart-bar-{idx}"></canvas>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-bar-{idx}'), {{
  type: 'bar',
  data: {{
    labels: {json.dumps(run_labels)},
    datasets: [{', '.join(bar_datasets)}]
  }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{ y: {{ beginAtZero: false, title: {{ display: true, text: 'Watts' }} }} }},
    plugins: {{ legend: {{ position: 'top' }} }}
  }}
}});
</script>

"""

    # --- Summary stats table ---
    html += """<div class="section">
  <h2>Summary Statistics (During Load)</h2>
  <table>
    <thead>
      <tr><th>Metric</th><th>CV%</th><th>StdDev (&sigma;)</th><th>Mean (&mu;)</th><th>Min</th><th>Max</th><th>Samples</th></tr>
    </thead>
    <tbody>
"""
    for key in SUMMARY_METRICS:
        if key not in summary:
            continue
        s = summary[key]
        color = cv_color(s["cv_pct"])
        n = s.get("n_samples", 0)
        html += (
            f'      <tr><td>{METRIC_LABELS[key]}</td>'
            f'<td><span class="cv-badge" style="background:{color}">{s["cv_pct"]:.1f}%</span></td>'
            f'<td>{fmt(key, s["stddev"])}</td>'
            f'<td>{fmt(key, s["mean"])}</td>'
            f'<td>{fmt(key, s["min"])}</td>'
            f'<td>{fmt(key, s["max"])}</td>'
            f'<td>{n}</td></tr>\n'
        )

    html += """    </tbody>
  </table>
</div>

"""

    # --- Detailed per-run table ---
    html += """<div class="section">
  <h2>Detailed Results (All Phases)</h2>
  <table>
    <thead>
      <tr><th>Run</th><th>Phase</th><th>RAPL(W)</th><th>Active(W)</th><th>Idle(W)</th>
          <th>CPU%</th><th>User%</th><th>Sys%</th><th>Freq(MHz)</th><th>Pod(W)</th></tr>
    </thead>
    <tbody>
"""
    for r in runs:
        for phase in ("before", "during", "after"):
            snap = r[phase]
            css = f"phase-{phase}"
            html += (
                f'      <tr class="{css}"><td>{r["run"]}</td><td>{phase}</td>'
                f'<td>{fmt("rapl_w", snap["rapl_w"])}</td>'
                f'<td>{fmt("active_w", snap["active_w"])}</td>'
                f'<td>{fmt("idle_w", snap["idle_w"])}</td>'
                f'<td>{fmt("cpu_ratio", snap["cpu_ratio"])}</td>'
                f'<td>{fmt("cpu_user", snap["cpu_user"])}</td>'
                f'<td>{fmt("cpu_sys", snap["cpu_sys"])}</td>'
                f'<td>{fmt("freq_mhz", snap["freq_mhz"])}</td>'
                f'<td>{fmt("pod_w", snap["pod_w"])}</td></tr>\n'
            )

    html += """    </tbody>
  </table>
</div>
"""
    return html


def generate_html(tests: list) -> str:
    """Generate the full HTML report with tabs for multiple tests."""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    num_tests = len(tests)

    # --- Tab bar labels ---
    tab_labels_html = ""
    for i, t in enumerate(tests):
        checked = "checked" if i == 0 else ""
        tab_labels_html += (
            f'    <input type="radio" name="tabs" id="tab-{i}" {checked}>'
            f'<label for="tab-{i}">{t["label"]}</label>\n'
        )

    # --- Tab contents ---
    tab_contents_html = ""
    for i, t in enumerate(tests):
        tab_contents_html += f'    <div class="tab-content">\n'
        tab_contents_html += t["html"]
        tab_contents_html += f'    </div>\n'

    # --- Data Sources table from actual queries ---
    exporter_map = {
        "rapl_w": "Kepler", "active_w": "Kepler", "idle_w": "Kepler",
        "pod_w": "Kepler", "cpu_ratio": "Kepler",
        "cpu_user": "node-exporter", "cpu_sys": "node-exporter",
        "freq_mhz": "node-exporter",
    }
    queries = tests[0]["data"].get("queries", {}) if tests else {}
    ds_rows = ""
    for key in SUMMARY_METRICS:
        label = METRIC_LABELS.get(key, key)
        exporter = exporter_map.get(key, "unknown")
        promql = queries.get(key, "N/A")
        # Escape HTML angle brackets
        promql_esc = promql.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        ds_rows += f"      <tr><td>{label}</td><td>{exporter}</td><td><code>{promql_esc}</code></td></tr>\n"
    data_sources_html = f"""<div class="background">
  <h2>Data Sources</h2>
  <table style="font-size:13px;">
    <thead>
      <tr><th>Metric</th><th>Exporter</th><th>PromQL (actual query)</th></tr>
    </thead>
    <tbody>
{ds_rows}    </tbody>
  </table>
</div>"""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Kepler Repeatability Test Report</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<script src="https://cdn.jsdelivr.net/npm/chartjs-plugin-annotation@3"></script>
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #f5f6fa; color: #2c3e50; padding: 24px; }}

  /* Header */
  .header {{ background: linear-gradient(135deg, #2c3e50, #3498db); color: white;
             padding: 32px; border-radius: 12px; margin-bottom: 24px; }}
  .header h1 {{ font-size: 24px; margin-bottom: 4px; }}
  .header .meta {{ opacity: 0.85; font-size: 13px; }}

  /* Tabs */
  .tabs {{ margin-bottom: 24px; }}
  .tabs input[type="radio"] {{ display: none; }}
  .tabs label {{ display: inline-block; padding: 10px 24px; cursor: pointer;
                 background: #ecf0f1; border-radius: 8px 8px 0 0; margin-right: 4px;
                 font-weight: 600; font-size: 14px; color: #95a5a6; border: 2px solid transparent;
                 border-bottom: none; transition: all 0.2s; }}
  .tabs label:hover {{ background: #dfe6e9; color: #636e72; }}
  .tabs input[type="radio"]:checked + label {{
    background: #2c3e50; color: white; border-color: #2c3e50; }}
  .tabs .tab-content {{ display: none; background: transparent; }}

  /* Show active tab — CSS-only for up to 10 tabs */
  {_generate_tab_css(num_tests)}

  /* Test meta */
  .test-meta {{ background: #dfe6e9; padding: 12px 16px; border-radius: 8px;
                font-size: 13px; color: #636e72; margin-bottom: 20px; }}

  /* Cards grid */
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
           gap: 16px; margin-bottom: 24px; }}
  .card {{ background: white; border-radius: 10px; padding: 20px; text-align: center;
           box-shadow: 0 2px 8px rgba(0,0,0,0.06); }}
  .card-label {{ font-size: 11px; color: #7f8c8d; text-transform: uppercase;
                 letter-spacing: 0.5px; margin-bottom: 8px; }}
  .card-cv {{ font-size: 36px; font-weight: 800; line-height: 1.1; }}
  .card-stability {{ display: inline-block; padding: 2px 10px; border-radius: 12px;
                     color: white; font-size: 11px; font-weight: 600; margin: 6px 0; }}
  .card-mean {{ font-size: 14px; color: #636e72; margin-top: 4px; }}
  .card-range {{ font-size: 12px; color: #95a5a6; }}

  /* Sections */
  .section {{ background: white; border-radius: 10px; padding: 24px;
              box-shadow: 0 2px 8px rgba(0,0,0,0.06); margin-bottom: 24px; }}
  .section h2 {{ font-size: 18px; margin-bottom: 16px; color: #2c3e50; }}
  .chart-container {{ position: relative; height: 300px; margin-bottom: 8px; }}

  /* Tables */
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th {{ background: #f8f9fa; padding: 10px 12px; text-align: left;
       font-weight: 600; border-bottom: 2px solid #dee2e6; }}
  td {{ padding: 8px 12px; border-bottom: 1px solid #eee; }}
  tr:hover td {{ background: #f8f9fa; }}
  .phase-before {{ color: #3498db; }}
  .phase-during {{ color: #e74c3c; font-weight: 600; }}
  .phase-after {{ color: #7f8c8d; }}
  .cv-badge {{ display: inline-block; padding: 3px 10px; border-radius: 12px;
               color: white; font-size: 12px; font-weight: 700; }}

  /* Background section */
  .background {{ background: white; border-radius: 10px; padding: 24px;
                 box-shadow: 0 2px 8px rgba(0,0,0,0.06); margin-bottom: 24px; }}
  .background h2 {{ font-size: 18px; margin-bottom: 12px; color: #2c3e50; }}
  .background h3 {{ font-size: 14px; margin: 12px 0 6px; color: #34495e; }}
  .background p, .background li {{ font-size: 13px; line-height: 1.6; color: #636e72; }}
  .background ul {{ margin-left: 20px; }}
  .bg-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-top: 12px; }}
  @media (max-width: 700px) {{ .bg-grid {{ grid-template-columns: 1fr; }} }}

  .footer {{ text-align: center; color: #95a5a6; font-size: 12px; margin-top: 24px; }}
</style>
</head>
<body>

<div class="header">
  <h1>Kepler Workload Repeatability Test</h1>
  <div class="meta">Generated: {now_str} &nbsp;|&nbsp; Tests: {num_tests}</div>
</div>

<div class="background">
  <h2>Test Background</h2>
  <div class="bg-grid">
    <div>
      <h3>Objective</h3>
      <p>Assess the repeatability and stability of Kepler power measurements by running
         identical workloads multiple times under the same conditions. The key question:
         given the same workload, how consistent are the reported power values?</p>
      <h3>Components &amp; Data Sources</h3>
      <ul>
        <li><strong>Kepler</strong> &mdash; RAPL power, attributed/unattributed
            power split, pod power, CPU usage ratio</li>
        <li><strong>node-exporter</strong> &mdash; CPU user/system utilization (rate), CPU frequency</li>
        <li><strong>User Workload Monitoring (UWM)</strong> &mdash; OpenShift Prometheus stack
            scraping Kepler metrics into Thanos Querier</li>
        <li><strong>Pi calculator</strong> &mdash; Deterministic CPU workload (Chudnovsky algorithm)
            deployed as Kubernetes Jobs using python:3-slim</li>
        <li><strong>Thanos Querier</strong> &mdash; Federated query endpoint aggregating both
            platform and user workload metrics</li>
      </ul>
    </div>
    <div>
      <h3>Methodology</h3>
      <p>Each test runs N identical iterations of the following cycle:</p>
      <ol style="margin-left:20px; font-size:13px; line-height:1.8; color:#636e72;">
        <li>Capture <em>baseline</em> metrics (idle state)</li>
        <li>Deploy pi-calculation Job (N iterations at configured precision)</li>
        <li>Wait for stabilization period</li>
        <li>Capture <em>during-load</em> metrics via instant PromQL queries</li>
        <li>Wait for job to complete naturally</li>
        <li>Delete the Job and wait for cooldown</li>
        <li>Capture <em>post-load</em> metrics (return to idle)</li>
      </ol>
      <h3>Stability Metric</h3>
      <p>Coefficient of Variation (CV%) = &sigma; / &mu; &times; 100. Measures relative
         variability across runs. <span style="color:#27ae60;font-weight:600">&lt;5% = Stable</span>,
         <span style="color:#f39c12;font-weight:600">5-10% = Moderate</span>,
         <span style="color:#e74c3c;font-weight:600">&gt;10% = Unstable</span>.</p>
    </div>
  </div>
</div>

<div class="tabs">
{tab_labels_html}
{tab_contents_html}
</div>

<div class="background">
  <h2>Known Artifacts</h2>
  <dl style="font-size:13px; line-height:1.7; color:#636e72;">
    <dt style="font-weight:600; color:#2c3e50; margin-top:10px;">Power spike at chart edges</dt>
    <dd>When tests run back-to-back in a suite, the trailing data from one test may overlap
        with the start of the next test. To avoid showing misleading spikes, the time-series
        for each test is clipped to <code>[test_start &minus; 60s, test_end]</code>. This means
        the chart may end abruptly at the loaded power level without showing the return to idle.</dd>
    <dt style="font-weight:600; color:#2c3e50; margin-top:10px;">Pod power stays flat during cooldown</dt>
    <dd>When a pod completes, Kepler stops emitting <code>kepler_pod_cpu_watts</code> for it.
        However, Prometheus retains the last reported value for up to 5 minutes (staleness window).
        Since cooldown between runs is typically 30s, the stale pod power value persists across gaps.
        Node-level metrics like <em>Attributed Power</em> are not affected because Kepler continues
        updating them regardless of pod lifecycle.</dd>
  </dl>
</div>

{data_sources_html}

<div class="footer">
  Generated by Kepler Repeatability Test &mdash; hack/repeatability-test/report.py
</div>

</body>
</html>"""

    return html


def _generate_tab_css(n: int) -> str:
    """Generate CSS rules to show the active tab content for n tabs."""
    # Each radio input is followed by a label, then eventually tab-content divs appear.
    # We use nth-of-type to target the correct tab-content.
    rules = []
    for i in range(n):
        # Selector: when tab-{i} is checked, show the (i+1)th .tab-content
        rules.append(
            f'  .tabs input#tab-{i}:checked ~ .tab-content:nth-of-type({i + 1}) '
            f'{{ display: block; }}'
        )
    return '\n'.join(rules)


def fetch_timeseries(data: dict) -> dict:
    """Fetch time-series data from Thanos for a test."""
    thanos_url = data.get("thanos_url", "")
    queries = data.get("queries", {})
    test_start = data.get("test_start", 0)
    test_end = data.get("test_end", 0)

    if not (thanos_url and test_start and test_end):
        return {}

    token = get_token()
    pre_margin = 60
    post_margin = 60
    timeseries = {}
    for key, promql in queries.items():
        print(f"    {key}...", end=" ", flush=True)
        timeseries[key] = query_range(thanos_url, token, promql,
                                      test_start - pre_margin,
                                      test_end + post_margin, "5s")
        print(f"{len(timeseries[key])} pts")
    return timeseries


def main():
    parser = argparse.ArgumentParser(
        description="Generate HTML report from repeatability test results",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            'Examples:\n'
            '  python3 report.py results.json -o report.html\n'
            '  python3 report.py -o report.html \\\n'
            '    --test "CPU 8w@75%" r1.json --test "CPU 16w@90%" r2.json\n'
        ),
    )
    parser.add_argument("input", nargs="?", default=None,
                        help="JSON results file (single-test shorthand)")
    parser.add_argument("-o", "--output", default="report.html",
                        help="Output HTML file (default: report.html)")
    parser.add_argument("--test", nargs=2, action="append", metavar=("LABEL", "FILE"),
                        help="Add a test tab: --test 'Label' results.json (repeatable)")
    args = parser.parse_args()

    # Build test list
    test_inputs = []
    if args.test:
        for label, filepath in args.test:
            test_inputs.append((label, filepath))
    elif args.input:
        test_inputs.append((None, args.input))
    else:
        parser.error("Provide a JSON file or use --test LABEL FILE")

    # Load data and fetch timeseries
    tests = []
    for label, filepath in test_inputs:
        print(f"Loading {filepath}...")
        with open(filepath) as f:
            data = json.load(f)

        if label is None:
            label = auto_label(data.get("config", {}))

        # Use cached timeseries if present, otherwise fetch and save back
        if data.get("timeseries"):
            print(f"  Using cached time-series for '{label}'")
            timeseries = data["timeseries"]
        else:
            print(f"  Fetching time-series for '{label}'...")
            timeseries = fetch_timeseries(data)
            if timeseries:
                data["timeseries"] = timeseries
                with open(filepath, "w") as f:
                    json.dump(data, f, indent=2)
                print(f"  Saved time-series to {filepath}")

        tests.append({
            "label": label,
            "data": data,
            "timeseries": timeseries,
            "html": "",  # filled below
        })

    # Generate per-tab HTML content
    for i, t in enumerate(tests):
        t["html"] = generate_tab_content(i, t["data"], t["timeseries"])

    print("Generating HTML report...")
    html = generate_html(tests)

    with open(args.output, "w") as f:
        f.write(html)
    print(f"Report written to {args.output}")


if __name__ == "__main__":
    main()
