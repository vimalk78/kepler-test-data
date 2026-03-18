#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 The Kepler Authors
# SPDX-License-Identifier: Apache-2.0

"""
Generate an HTML scaling report from multiple worker-level test results.

Reads *w.json files (one per worker level) from a results directory and
generates a single-page HTML report with:
  - Scaling curves (metrics vs worker count)
  - Per-level time-series charts (metrics over time during each test)

Supports two directory layouts:
  - Single config (flat):   results-dir/{1,2,3}w.json
  - Multi config (nested):  results-dir/pi-5k/{1,2,3}w.json, pi-10k/{1,2,3}w.json, ...

Usage:
    # Single config (auto-discovers *w.json files)
    python3 report-scaling.py results-scaling-*/ -o report.html

    # Multi-config (auto-discovers subdirectories)
    python3 report-scaling.py results-scaling-*/ -o report.html

    # Explicit levels
    python3 report-scaling.py --level 1 1w.json --level 5 2w.json -o report.html
"""

import argparse
import datetime
import glob
import json
import os
import re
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

TS_CHART_GROUPS = [
    {
        "id": "node-power",
        "title": "Node Power — RAPL (Watts)",
        "metrics": ["rapl_w", "idle_w"],
        "colors": ["#e74c3c", "#3498db"],
    },
    {
        "id": "workload-power",
        "title": "Workload Power — Kepler attribution (Watts)",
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
]

CONFIG_COLORS = [
    "#e74c3c", "#3498db", "#2ecc71", "#e67e22",
    "#9b59b6", "#1abc9c", "#f39c12", "#34495e",
]


def get_token():
    result = subprocess.run(["oc", "whoami", "-t"], capture_output=True, text=True, timeout=30)
    return result.stdout.strip()


def query_range(thanos_url, token, promql, start, end, step="15s"):
    """Query Thanos for time-series data."""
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


def fetch_timeseries(data):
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
                                      test_end + post_margin, "15s")
        print(f"{len(timeseries[key])} pts")
    return timeseries


def fmt(key, val):
    """Format a metric value for display."""
    if key in ("cpu_ratio", "cpu_user", "cpu_sys"):
        return f"{val:.4f}"
    if key == "freq_mhz":
        return f"{val:.0f}"
    return f"{val:.2f}"


def js_points(xs, ys):
    """Convert parallel x/y lists to Chart.js point format."""
    return json.dumps([{"x": x, "y": round(y, 4)} for x, y in zip(xs, ys)])


def extract_level_data(data):
    """Extract 'during' snapshot averages from a single-level JSON result."""
    runs = data.get("runs", [])
    if not runs:
        return {}

    keys = ["rapl_w", "active_w", "idle_w", "pod_w", "cpu_ratio",
            "cpu_user", "cpu_sys", "freq_mhz"]
    avgs = {}
    for key in keys:
        values = [r["during"][key] for r in runs if key in r.get("during", {})]
        avgs[key] = sum(values) / len(values) if values else 0.0

    config = data.get("config", {})
    avgs["workers"] = config.get("workers", 1)
    avgs["node"] = config.get("node", "")
    avgs["node_cpus"] = config.get("node_cpus", 0)
    avgs["pi_digits"] = config.get("pi_digits", 0)
    avgs["iterations"] = config.get("iterations", [])
    avgs["stabilize"] = config.get("stabilize", 0)
    avgs["cooldown"] = config.get("cooldown", 0)
    avgs["rapl_zone"] = config.get("rapl_zone", "")
    return avgs


def load_config_files(files):
    """Load and process a list of (n_workers, filepath) tuples.

    Returns (levels, all_data) where levels is a list of extracted level dicts
    and all_data is a list of {"data": ..., "timeseries": ...} dicts.
    """
    files = sorted(files, key=lambda x: x[0])
    all_data = []
    levels = []
    for n_workers, filepath in files:
        print(f"Loading {filepath} (workers={n_workers})...")
        with open(filepath) as f:
            data = json.load(f)

        level = extract_level_data(data)
        if not level:
            continue
        level["workers"] = n_workers
        levels.append(level)

        # Use cached timeseries if present, otherwise fetch and save back
        if data.get("timeseries"):
            print(f"  Using cached time-series")
            timeseries = data["timeseries"]
        else:
            print(f"  Fetching time-series...")
            timeseries = fetch_timeseries(data)
            if timeseries:
                data["timeseries"] = timeseries
                with open(filepath, "w") as f:
                    json.dump(data, f, indent=2)
                print(f"  Saved time-series to {filepath}")

        all_data.append({"data": data, "timeseries": timeseries})

    return levels, all_data


def generate_combined_ts_charts(all_data, id_prefix=""):
    """Generate time-series charts on a single continuous timeline.

    All levels ran sequentially on the same node, so the underlying metrics
    are one continuous series. We merge the timeseries from all levels,
    use the earliest test_start as t=0, and add annotations for each
    level's load window.
    """
    prefix = f"{id_prefix}-" if id_prefix else ""

    # Find the global t=0 (earliest test_start)
    t0 = min(e["data"].get("test_start", 0) for e in all_data)
    t_end = max(e["data"].get("test_end", 0) for e in all_data)

    # Merge timeseries across all levels into one continuous series per metric
    merged = {}
    for entry in all_data:
        ts = entry.get("timeseries", {})
        for key, points in ts.items():
            if key not in merged:
                merged[key] = {}
            for p in points:
                # Only keep points within the full test span (with small margin)
                if t0 - 30 <= p[0] <= t_end + 30:
                    merged[key][p[0]] = p[1]

    # Sort by timestamp and convert to relative
    merged_rel = {}
    for key, pts in merged.items():
        merged_rel[key] = [{"x": round(ts - t0, 1), "y": v}
                           for ts, v in sorted(pts.items())]

    # Build annotations for each level's load window
    annotations = []
    for entry in all_data:
        data = entry["data"]
        workers = data.get("config", {}).get("workers", "?")
        for r in data.get("runs", []):
            load_start = r.get("load_start", 0)
            load_end = r.get("load_end", 0)
            if load_start and load_end:
                annotations.append({
                    "label": f"{workers}w",
                    "start": load_start - t0,
                    "end": load_end - t0,
                })

    annotation_js_list = []
    for ann in annotations:
        annotation_js_list.append(
            f'{{ type: "box", xMin: {ann["start"]:.1f}, xMax: {ann["end"]:.1f}, '
            f'backgroundColor: "rgba(231,76,60,0.08)", borderColor: "rgba(231,76,60,0.3)", '
            f'borderWidth: 1, label: {{ display: true, content: "{ann["label"]}", '
            f'position: "start", font: {{ size: 10 }} }} }}'
        )
    annotation_js = ", ".join(annotation_js_list)

    html = ""
    for group in TS_CHART_GROUPS:
        chart_id = f"ts-{prefix}{group['id']}"
        datasets_js = []
        for i, metric_key in enumerate(group["metrics"]):
            points = merged_rel.get(metric_key, [])
            color = group["colors"][i]
            label = METRIC_LABELS.get(metric_key, metric_key)
            datasets_js.append(
                f'{{ label: "{label}", data: {json.dumps(points)}, '
                f'borderColor: "{color}", backgroundColor: "{color}20", '
                f'borderWidth: 1.5, pointRadius: 0, fill: false, tension: 0.2 }}'
            )

        html += f"""<div class="section">
  <h2>{group['title']}</h2>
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
      y: {{ title: {{ display: true, text: '{group["title"]}' }}, beginAtZero: false }}
    }},
    plugins: {{
      annotation: {{ annotations: [{annotation_js}] }},
      legend: {{ position: 'top' }},
      tooltip: {{ mode: 'index', intersect: false }}
    }},
    interaction: {{ mode: 'nearest', axis: 'x', intersect: false }}
  }}
}});
</script>

"""
    return html


def _overlay_chart_html(chart_id, title, y_label, configs, value_fn,
                        begin_at_zero=False):
    """Generate HTML+JS for a scaling curve chart overlaying multiple configs."""
    datasets_js = []
    for i, cfg in enumerate(configs):
        color = CONFIG_COLORS[i % len(CONFIG_COLORS)]
        worker_counts = [l["workers"] for l in cfg["levels"]]
        values = [value_fn(l) for l in cfg["levels"]]
        points = js_points(worker_counts, values)
        datasets_js.append(
            f'{{ label: "{cfg["label"]}", data: {points}, '
            f'borderColor: "{color}", backgroundColor: "{color}20", '
            f'borderWidth: 2, pointRadius: 4, fill: false, tension: 0.2 }}'
        )

    return f"""<div class="section">
  <h2>{title}</h2>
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
      x: {{ type: 'linear', title: {{ display: true, text: 'Workers' }}, ticks: {{ stepSize: 1 }} }},
      y: {{ title: {{ display: true, text: '{y_label}' }}, beginAtZero: {'true' if begin_at_zero else 'false'} }}
    }},
    plugins: {{ legend: {{ position: 'top' }}, tooltip: {{ mode: 'index', intersect: false }} }},
    interaction: {{ mode: 'nearest', axis: 'x', intersect: false }}
  }}
}});
</script>

"""


def _summary_table_html(levels):
    """Generate a summary table for a set of levels."""
    rows = ""
    for l in levels:
        w = l["workers"]
        cpu_pct = l["cpu_ratio"] * 100
        rows += (
            f"      <tr>"
            f"<td>{w}</td>"
            f"<td>{cpu_pct:.1f}%</td>"
            f"<td>{fmt('rapl_w', l['rapl_w'])}</td>"
            f"<td>{fmt('active_w', l['active_w'])}</td>"
            f"<td>{fmt('idle_w', l['idle_w'])}</td>"
            f"<td>{fmt('pod_w', l['pod_w'])}</td>"
            f"<td>{fmt('active_w', l['active_w'] / w)}</td>"
            f"</tr>\n"
        )
    return f"""<div class="section">
  <h2>Summary Table</h2>
  <table>
    <thead>
      <tr><th>Workers</th><th>CPU%</th><th>RAPL (W)</th><th>Active (W)</th><th>Idle (W)</th><th>Pod (W)</th><th>W/worker</th></tr>
    </thead>
    <tbody>
{rows}    </tbody>
  </table>
</div>
"""


def _data_sources_html(all_data):
    """Generate the data sources table from PromQL queries."""
    exporter_map = {
        "rapl_w": "Kepler", "active_w": "Kepler", "idle_w": "Kepler",
        "pod_w": "Kepler", "cpu_ratio": "Kepler",
        "cpu_user": "node-exporter", "cpu_sys": "node-exporter",
        "freq_mhz": "node-exporter",
    }
    queries = all_data[0]["data"].get("queries", {}) if all_data else {}
    ds_rows = ""
    for key in ["rapl_w", "active_w", "idle_w", "pod_w", "cpu_ratio",
                "cpu_user", "cpu_sys", "freq_mhz"]:
        label = METRIC_LABELS.get(key, key)
        exporter = exporter_map.get(key, "unknown")
        promql = queries.get(key, "N/A")
        promql_esc = promql.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        ds_rows += f"      <tr><td>{label}</td><td>{exporter}</td><td><code>{promql_esc}</code></td></tr>\n"

    return f"""<div class="background">
  <h2>Data Sources</h2>
  <table style="font-size:13px;">
    <thead>
      <tr><th>Metric</th><th>Exporter</th><th>PromQL (actual query)</th></tr>
    </thead>
    <tbody>
{ds_rows}    </tbody>
  </table>
</div>
"""


HTML_HEAD = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Kepler Scaling Test Report</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<script src="https://cdn.jsdelivr.net/npm/chartjs-plugin-annotation@3"></script>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #f5f6fa; color: #2c3e50; padding: 24px; }

  .header { background: linear-gradient(135deg, #2c3e50, #27ae60); color: white;
             padding: 32px; border-radius: 12px; margin-bottom: 24px; }
  .header h1 { font-size: 24px; margin-bottom: 4px; }
  .header .meta { opacity: 0.85; font-size: 13px; }

  .test-meta { background: #dfe6e9; padding: 12px 16px; border-radius: 8px;
                font-size: 13px; color: #636e72; margin-bottom: 20px; }

  .section { background: white; border-radius: 10px; padding: 24px;
              box-shadow: 0 2px 8px rgba(0,0,0,0.06); margin-bottom: 24px; }
  .section h2 { font-size: 18px; margin-bottom: 16px; color: #2c3e50; }

  .chart-container { position: relative; height: 350px; margin-bottom: 8px; }

  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th { background: #f8f9fa; padding: 10px 12px; text-align: left;
       font-weight: 600; border-bottom: 2px solid #dee2e6; }
  td { padding: 8px 12px; border-bottom: 1px solid #eee; }
  tr:hover td { background: #f8f9fa; }

  /* Background section */
  .background { background: white; border-radius: 10px; padding: 24px;
                 box-shadow: 0 2px 8px rgba(0,0,0,0.06); margin-bottom: 24px; }
  .background h2 { font-size: 18px; margin-bottom: 12px; color: #2c3e50; }
  .background h3 { font-size: 14px; margin: 12px 0 6px; color: #34495e; }
  .background p, .background li { font-size: 13px; line-height: 1.6; color: #636e72; }
  .background ul { margin-left: 20px; }
  .bg-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-top: 12px; }
  @media (max-width: 700px) { .bg-grid { grid-template-columns: 1fr; } }

  .config-header { background: #34495e; color: white; padding: 14px 20px;
                    border-radius: 8px; margin: 32px 0 16px; font-size: 16px; font-weight: 600; }

  .footer { text-align: center; color: #95a5a6; font-size: 12px; margin-top: 24px; }
</style>
</head>
<body>
"""

HTML_FOOT = """\
<div class="footer">
  Generated by Kepler Scaling Test &mdash; repeatability-test/report-scaling.py
</div>

</body>
</html>"""


def generate_html(levels, all_data):
    """Generate the full HTML scaling report (single config)."""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Sort by worker count
    order = sorted(range(len(levels)), key=lambda i: levels[i]["workers"])
    levels = [levels[i] for i in order]
    all_data = [all_data[i] for i in order]

    worker_counts = [l["workers"] for l in levels]
    rapl_vals = [l["rapl_w"] for l in levels]
    active_vals = [l["active_w"] for l in levels]
    idle_vals = [l["idle_w"] for l in levels]
    pod_vals = [l["pod_w"] for l in levels]
    cpu_vals = [l["cpu_ratio"] for l in levels]
    active_per_w = [l["active_w"] / l["workers"] for l in levels]
    pod_per_w = [l["pod_w"] / l["workers"] if l["pod_w"] > 0 else 0 for l in levels]

    # Metadata from first level
    first = levels[0]
    node = first.get("node", "unknown")
    node_cpus = first.get("node_cpus", 0)
    pi_digits = first.get("pi_digits", 0)
    stabilize = first.get("stabilize", 0)
    cooldown = first.get("cooldown", 0)
    rapl_zone = first.get("rapl_zone", "")
    iters = first.get("iterations", [])
    iters_str = ", ".join(str(x) for x in iters) if isinstance(iters, list) else str(iters)
    node_cpus_str = f" ({node_cpus} CPUs)" if node_cpus else ""

    # Combined time-series (single continuous timeline)
    ts_sections_html = generate_combined_ts_charts(all_data)

    # Summary table
    summary_html = _summary_table_html(levels)

    # Data sources
    ds_html = _data_sources_html(all_data)

    html = HTML_HEAD
    html += f"""
<div class="header">
  <h1>Kepler Scaling Test</h1>
  <div class="meta">Generated: {now_str} &nbsp;|&nbsp; Levels: {len(levels)} ({', '.join(str(w) for w in worker_counts)} workers)</div>
</div>

<div class="test-meta">
  Node: {node}{node_cpus_str} &nbsp;|&nbsp;
  Workload: pi-calc (Chudnovsky, {pi_digits} digits) &nbsp;|&nbsp;
  Iterations: [{iters_str}] &nbsp;|&nbsp;
  Stabilize: {stabilize}s &nbsp;|&nbsp;
  Cooldown: {cooldown}s &nbsp;|&nbsp;
  RAPL zone: {rapl_zone}
</div>

<div class="background">
  <h2>Test Background</h2>
  <div class="bg-grid">
    <div>
      <h3>Objective</h3>
      <p>Measure how Kepler power metrics scale as workload intensity increases.
         Each level deploys N parallel pi-calc pods (1 pod = 1 CPU core at 100%),
         increasing the worker count to observe linear vs non-linear power scaling.</p>
      <h3>Components &amp; Data Sources</h3>
      <ul>
        <li><strong>Kepler</strong> &mdash; RAPL power (package zone), attributed/unattributed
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
      <p>For each worker level, the test runs one instance of the following cycle:</p>
      <ol style="margin-left:20px; font-size:13px; line-height:1.8; color:#636e72;">
        <li>Capture <em>baseline</em> metrics (idle state)</li>
        <li>Deploy pi-calculation Job with N parallel workers</li>
        <li>Wait for stabilization period ({stabilize}s)</li>
        <li>Capture <em>during-load</em> metrics via instant PromQL queries</li>
        <li>Wait for job to complete naturally</li>
        <li>Delete the Job and wait for cooldown ({cooldown}s)</li>
        <li>Capture <em>post-load</em> metrics (return to idle)</li>
      </ol>
      <h3>Power Metrics</h3>
      <p><strong>RAPL zone: {rapl_zone}</strong> &mdash; Running Average Power Limit (RAPL)
         reports CPU package power consumption via hardware counters. This is the total
         electrical power drawn by the CPU package (cores + uncore), not DRAM.
         Kepler reads RAPL via <code>/sys/class/powercap</code> and splits it into
         <em>attributed</em> (workload) and <em>unattributed</em> (idle/overhead) components.</p>
    </div>
  </div>
</div>

{ts_sections_html}

<div class="section">
  <h2>Power Scaling &mdash; RAPL {rapl_zone} (Watts)</h2>
  <div class="chart-container">
    <canvas id="chart-power"></canvas>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-power'), {{
  type: 'line',
  data: {{ datasets: [
    {{ label: 'RAPL Total (W)', data: {js_points(worker_counts, rapl_vals)},
       borderColor: '#e74c3c', backgroundColor: '#e74c3c20', borderWidth: 2, pointRadius: 4, fill: false, tension: 0.2 }},
    {{ label: 'Active / Attributed (W)', data: {js_points(worker_counts, active_vals)},
       borderColor: '#e67e22', backgroundColor: '#e67e2220', borderWidth: 2, pointRadius: 4, fill: false, tension: 0.2 }},
    {{ label: 'Idle / Unattributed (W)', data: {js_points(worker_counts, idle_vals)},
       borderColor: '#3498db', backgroundColor: '#3498db20', borderWidth: 2, pointRadius: 4, fill: false, tension: 0.2 }}
  ] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'linear', title: {{ display: true, text: 'Workers' }}, ticks: {{ stepSize: 1 }} }},
      y: {{ title: {{ display: true, text: 'Watts' }}, beginAtZero: false }}
    }},
    plugins: {{ legend: {{ position: 'top' }}, tooltip: {{ mode: 'index', intersect: false }} }},
    interaction: {{ mode: 'nearest', axis: 'x', intersect: false }}
  }}
}});
</script>

<div class="section">
  <h2>Workload Power &mdash; Kepler pod attribution (Watts)</h2>
  <div class="chart-container">
    <canvas id="chart-pod"></canvas>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-pod'), {{
  type: 'line',
  data: {{ datasets: [
    {{ label: 'Pod Power (W)', data: {js_points(worker_counts, pod_vals)},
       borderColor: '#2ecc71', backgroundColor: '#2ecc7120', borderWidth: 2, pointRadius: 4, fill: false, tension: 0.2 }}
  ] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'linear', title: {{ display: true, text: 'Workers' }}, ticks: {{ stepSize: 1 }} }},
      y: {{ title: {{ display: true, text: 'Watts' }}, beginAtZero: true }}
    }},
    plugins: {{ legend: {{ position: 'top' }}, tooltip: {{ mode: 'index', intersect: false }} }},
    interaction: {{ mode: 'nearest', axis: 'x', intersect: false }}
  }}
}});
</script>

<div class="section">
  <h2>CPU Scaling</h2>
  <div class="chart-container">
    <canvas id="chart-cpu"></canvas>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-cpu'), {{
  type: 'line',
  data: {{ datasets: [
    {{ label: 'CPU Ratio', data: {js_points(worker_counts, cpu_vals)},
       borderColor: '#9b59b6', backgroundColor: '#9b59b620', borderWidth: 2, pointRadius: 4, fill: false, tension: 0.2 }}
  ] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'linear', title: {{ display: true, text: 'Workers' }}, ticks: {{ stepSize: 1 }} }},
      y: {{ title: {{ display: true, text: 'CPU Ratio' }}, beginAtZero: true }}
    }},
    plugins: {{ legend: {{ position: 'top' }}, tooltip: {{ mode: 'index', intersect: false }} }},
    interaction: {{ mode: 'nearest', axis: 'x', intersect: false }}
  }}
}});
</script>

<div class="section">
  <h2>Per-Worker Efficiency</h2>
  <div class="chart-container">
    <canvas id="chart-efficiency"></canvas>
  </div>
</div>
<script>
new Chart(document.getElementById('chart-efficiency'), {{
  type: 'line',
  data: {{ datasets: [
    {{ label: 'Active W / worker', data: {js_points(worker_counts, active_per_w)},
       borderColor: '#e67e22', backgroundColor: '#e67e2220', borderWidth: 2, pointRadius: 4, fill: false, tension: 0.2 }},
    {{ label: 'Pod W / worker', data: {js_points(worker_counts, pod_per_w)},
       borderColor: '#2ecc71', backgroundColor: '#2ecc7120', borderWidth: 2, pointRadius: 4, fill: false, tension: 0.2 }}
  ] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    scales: {{
      x: {{ type: 'linear', title: {{ display: true, text: 'Workers' }}, ticks: {{ stepSize: 1 }} }},
      y: {{ title: {{ display: true, text: 'Watts per Worker' }}, beginAtZero: true }}
    }},
    plugins: {{ legend: {{ position: 'top' }}, tooltip: {{ mode: 'index', intersect: false }} }},
    interaction: {{ mode: 'nearest', axis: 'x', intersect: false }}
  }}
}});
</script>

{summary_html}

<div class="background">
  <h2>Known Artifacts</h2>
  <dl style="font-size:13px; line-height:1.7; color:#636e72;">
    <dt style="font-weight:600; color:#2c3e50; margin-top:10px;">Pod power stays flat during cooldown</dt>
    <dd>When a pod completes, Kepler stops emitting <code>kepler_pod_cpu_watts</code> for it.
        However, Prometheus retains the last reported value for up to 5 minutes (staleness window).
        Since cooldown between levels is typically {cooldown}s, the stale pod power value persists across gaps.
        Node-level metrics like <em>Attributed Power</em> are not affected because Kepler continues
        updating them regardless of pod lifecycle.</dd>
    <dt style="font-weight:600; color:#2c3e50; margin-top:10px;">Idle power baseline drift</dt>
    <dd>The unattributed (idle) power may shift between levels due to thermal effects, frequency
        scaling, or background system activity. This is normal for bare-metal RAPL measurements.</dd>
  </dl>
</div>

{ds_html}
"""
    html += HTML_FOOT
    return html


def _generate_tab_css(n):
    """Generate CSS rules to show the active tab content for n tabs."""
    rules = []
    for i in range(n):
        rules.append(
            f'  .tabs input#tab-{i}:checked ~ .tab-content:nth-of-type({i + 1}) '
            f'{{ display: block; }}'
        )
    return '\n'.join(rules)


def generate_multi_html(configs):
    """Generate a single tabbed HTML report for multiple workload configs.

    Each config has: label, levels (sorted by workers), all_data.
    Tab 0 = "Scaling Curves" (overlay), Tabs 1..N = per-config details.
    """
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Sort configs numerically by pi_digits (not alphabetically by label)
    configs = sorted(configs, key=lambda c: c["levels"][0].get("pi_digits", 0))

    # Sort levels within each config by worker count
    for cfg in configs:
        order = sorted(range(len(cfg["levels"])),
                       key=lambda i: cfg["levels"][i]["workers"])
        cfg["levels"] = [cfg["levels"][i] for i in order]
        cfg["all_data"] = [cfg["all_data"][i] for i in order]

    # Metadata from first config's first level
    first = configs[0]["levels"][0]
    node = first.get("node", "unknown")
    node_cpus = first.get("node_cpus", 0)
    stabilize = first.get("stabilize", 0)
    cooldown = first.get("cooldown", 0)
    rapl_zone = first.get("rapl_zone", "")
    iters = first.get("iterations", [])
    iters_str = ", ".join(str(x) for x in iters) if isinstance(iters, list) else str(iters)
    node_cpus_str = f" ({node_cpus} CPUs)" if node_cpus else ""

    config_labels = [c["label"] for c in configs]
    worker_set = sorted(set(
        l["workers"] for c in configs for l in c["levels"]
    ))

    num_tabs = 1 + len(configs)  # "Scaling Curves" + per-config tabs

    html = HTML_HEAD

    # Inject tab CSS
    tab_css = f"""<style>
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
{_generate_tab_css(num_tabs)}
</style>
"""
    html += tab_css

    # Header
    html += f"""
<div class="header">
  <h1>Kepler Scaling Suite</h1>
  <div class="meta">Generated: {now_str} &nbsp;|&nbsp;
    Configs: {', '.join(config_labels)} &nbsp;|&nbsp;
    Workers: {', '.join(str(w) for w in worker_set)}</div>
</div>

<div class="test-meta">
  Node: {node}{node_cpus_str} &nbsp;|&nbsp;
  Iterations: [{iters_str}] &nbsp;|&nbsp;
  Stabilize: {stabilize}s &nbsp;|&nbsp;
  Cooldown: {cooldown}s &nbsp;|&nbsp;
  RAPL zone: {rapl_zone}
</div>

<div class="background">
  <h2>Test Background</h2>
  <div class="bg-grid">
    <div>
      <h3>Objective</h3>
      <p>Compare how Kepler power metrics scale across different workload intensities.
         Each config uses a different pi-calc precision (digits), and within each config
         the worker count scales to observe power scaling behavior.
         This reveals whether per-core power cost changes with workload intensity.</p>
      <h3>Configs</h3>
      <ul>
"""
    for cfg in configs:
        pi_d = cfg["levels"][0].get("pi_digits", "?")
        workers = ", ".join(str(l["workers"]) for l in cfg["levels"])
        html += f'        <li><strong>{cfg["label"]}</strong> &mdash; {pi_d} digits, workers: [{workers}]</li>\n'

    html += f"""      </ul>
    </div>
    <div>
      <h3>Methodology</h3>
      <p>For each config and worker level, the test runs one instance of the following cycle:</p>
      <ol style="margin-left:20px; font-size:13px; line-height:1.8; color:#636e72;">
        <li>Capture <em>baseline</em> metrics (idle state)</li>
        <li>Deploy pi-calculation Job with N parallel workers</li>
        <li>Wait for stabilization period ({stabilize}s)</li>
        <li>Capture <em>during-load</em> metrics via instant PromQL queries</li>
        <li>Wait for job to complete naturally</li>
        <li>Delete the Job and wait for cooldown ({cooldown}s)</li>
        <li>Capture <em>post-load</em> metrics (return to idle)</li>
      </ol>
      <h3>Power Metrics</h3>
      <p><strong>RAPL zone: {rapl_zone}</strong> &mdash; Running Average Power Limit (RAPL)
         reports CPU package power consumption via hardware counters.
         Kepler reads RAPL via <code>/sys/class/powercap</code> and splits it into
         <em>attributed</em> (workload) and <em>unattributed</em> (idle/overhead) components.</p>
    </div>
  </div>
</div>

"""

    # --- Tabs ---
    html += '<div class="tabs">\n'

    # Tab labels
    html += '    <input type="radio" name="tabs" id="tab-0" checked>'
    html += '<label for="tab-0">Scaling Curves</label>\n'
    for i, cfg in enumerate(configs):
        pi_d = cfg["levels"][0].get("pi_digits", "?")
        html += f'    <input type="radio" name="tabs" id="tab-{i + 1}">'
        html += f'<label for="tab-{i + 1}">{cfg["label"]} ({pi_d}d)</label>\n'

    # Tab 0: Overlay scaling curves
    html += '    <div class="tab-content">\n'

    html += _overlay_chart_html(
        "overlay-rapl", f"RAPL Power Scaling &mdash; {rapl_zone} (Watts)",
        "Watts", configs, lambda l: l["rapl_w"])

    html += _overlay_chart_html(
        "overlay-active", "Attributed Power Scaling (Watts)",
        "Watts", configs, lambda l: l["active_w"])

    html += _overlay_chart_html(
        "overlay-pod", "Pod Power Scaling (Watts)",
        "Watts", configs, lambda l: l["pod_w"], begin_at_zero=True)

    html += _overlay_chart_html(
        "overlay-cpu", "CPU Ratio Scaling",
        "CPU Ratio", configs, lambda l: l["cpu_ratio"], begin_at_zero=True)

    html += _overlay_chart_html(
        "overlay-efficiency", "Per-Worker Active Power (Watts)",
        "Watts per Worker", configs,
        lambda l: l["active_w"] / l["workers"], begin_at_zero=True)

    # Combined summary table for overview tab
    html += '<div class="section">\n  <h2>Summary — All Configs</h2>\n  <table>\n'
    html += '    <thead>\n      <tr><th>Config</th><th>Workers</th><th>CPU%</th>'
    html += '<th>RAPL (W)</th><th>Active (W)</th><th>Idle (W)</th>'
    html += '<th>Pod (W)</th><th>W/worker</th></tr>\n    </thead>\n    <tbody>\n'
    for cfg in configs:
        for l in cfg["levels"]:
            w = l["workers"]
            cpu_pct = l["cpu_ratio"] * 100
            html += (
                f'      <tr><td>{cfg["label"]}</td>'
                f'<td>{w}</td>'
                f'<td>{cpu_pct:.1f}%</td>'
                f'<td>{fmt("rapl_w", l["rapl_w"])}</td>'
                f'<td>{fmt("active_w", l["active_w"])}</td>'
                f'<td>{fmt("idle_w", l["idle_w"])}</td>'
                f'<td>{fmt("pod_w", l["pod_w"])}</td>'
                f'<td>{fmt("active_w", l["active_w"] / w)}</td>'
                f'</tr>\n'
            )
    html += '    </tbody>\n  </table>\n</div>\n'

    html += '    </div>\n'  # close tab-content 0

    # Tabs 1..N: Per-config details
    for cfg in configs:
        html += '    <div class="tab-content">\n'

        # Time-series charts for this config
        html += generate_combined_ts_charts(cfg["all_data"], id_prefix=cfg["label"])

        # Summary table for this config
        html += _summary_table_html(cfg["levels"])

        html += '    </div>\n'

    html += '</div>\n'  # close .tabs

    # Known artifacts (outside tabs)
    html += f"""
<div class="background">
  <h2>Known Artifacts</h2>
  <dl style="font-size:13px; line-height:1.7; color:#636e72;">
    <dt style="font-weight:600; color:#2c3e50; margin-top:10px;">Pod power stays flat during cooldown</dt>
    <dd>When a pod completes, Kepler stops emitting <code>kepler_pod_cpu_watts</code> for it.
        However, Prometheus retains the last reported value for up to 5 minutes (staleness window).
        Since cooldown between levels is typically {cooldown}s, the stale pod power value persists across gaps.</dd>
    <dt style="font-weight:600; color:#2c3e50; margin-top:10px;">Idle power baseline drift</dt>
    <dd>The unattributed (idle) power may shift between levels due to thermal effects, frequency
        scaling, or background system activity. This is normal for bare-metal RAPL measurements.</dd>
  </dl>
</div>

"""

    # Data sources (from first config, outside tabs)
    html += _data_sources_html(configs[0]["all_data"])

    html += HTML_FOOT
    return html


def main():
    parser = argparse.ArgumentParser(
        description="Generate HTML scaling report from worker-level test results",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            'Examples:\n'
            '  python3 report-scaling.py results-scaling-*/ -o report.html\n'
            '  python3 report-scaling.py --level 1 1w.json --level 5 5w.json -o report.html\n'
        ),
    )
    parser.add_argument("input_dir", nargs="?", default=None,
                        help="Directory containing *w.json files (or subdirs with *w.json)")
    parser.add_argument("-o", "--output", default="report.html",
                        help="Output HTML file (default: report.html)")
    parser.add_argument("--level", nargs=2, action="append", metavar=("N", "FILE"),
                        help="Explicit level: --level 1 1w.json (repeatable)")
    args = parser.parse_args()

    # Collect input files
    files = []
    if args.level:
        # Explicit levels — always single config
        for n, filepath in args.level:
            files.append((int(n), filepath))
    elif args.input_dir:
        # Check for multi-config (subdirectories with *w.json)
        multi_configs = []
        for entry in sorted(os.listdir(args.input_dir)):
            subpath = os.path.join(args.input_dir, entry)
            if os.path.isdir(subpath):
                sub_files = []
                for path in sorted(glob.glob(os.path.join(subpath, "*w.json"))):
                    match = re.match(r"(\d+)w\.json$", os.path.basename(path))
                    if match:
                        sub_files.append((int(match.group(1)), path))
                if sub_files:
                    multi_configs.append({"label": entry, "files": sub_files})

        if multi_configs:
            # Multi-config mode
            loaded = []
            for cfg in multi_configs:
                print(f"\n--- Config: {cfg['label']} ---")
                levels, all_data = load_config_files(cfg["files"])
                if levels:
                    loaded.append({
                        "label": cfg["label"],
                        "levels": levels,
                        "all_data": all_data,
                    })

            if not loaded:
                print("ERROR: No valid config data found.", file=sys.stderr)
                sys.exit(1)

            print(f"\nGenerating multi-config scaling report ({len(loaded)} configs)...")
            html = generate_multi_html(loaded)

            with open(args.output, "w") as f:
                f.write(html)
            print(f"Report written to {args.output}")
            return

        # Single config (flat directory)
        pattern = os.path.join(args.input_dir, "*w.json")
        for path in sorted(glob.glob(pattern)):
            basename = os.path.basename(path)
            match = re.match(r"(\d+)w\.json$", basename)
            if match:
                files.append((int(match.group(1)), path))
    else:
        parser.error("Provide a results directory or use --level N FILE")

    if not files:
        print("ERROR: No *w.json files found.", file=sys.stderr)
        sys.exit(1)

    files.sort(key=lambda x: x[0])

    # Load data and fetch timeseries
    levels, all_data = load_config_files(files)

    if not levels:
        print("ERROR: No valid level data extracted.", file=sys.stderr)
        sys.exit(1)

    print(f"Generating scaling report ({len(levels)} levels)...")
    html = generate_html(levels, all_data)

    with open(args.output, "w") as f:
        f.write(html)
    print(f"Report written to {args.output}")


if __name__ == "__main__":
    main()
