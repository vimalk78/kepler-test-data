#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 The Kepler Authors
# SPDX-License-Identifier: Apache-2.0

"""
Workload Repeatability Test for Kepler Power Metrics.

Deploys a deterministic pi-calculation workload N times and captures RAPL
power, CPU usage, and CPU frequency metrics before/during/after each run.
Computes mean, stddev, and CV% across runs to assess measurement
repeatability on bare-metal nodes.

The workload computes pi to a configurable number of digits using the
Chudnovsky algorithm (Python decimal stdlib). Each run loops a specified
number of iterations, producing a finite, single-threaded, 100% CPU-bound
workload that completes naturally.

Prerequisites:
  - Kepler deployed and scraped via UWM (metrics available in Thanos)
  - `oc` logged in with cluster-admin
  - Bare-metal nodes with RAPL access
  - Python 3.9+ with `requests` installed
"""

import argparse
import json
import math
import subprocess
import sys
import textwrap
import time
import urllib3

try:
    import requests
except ImportError:
    print("ERROR: 'requests' package required. Install with: pip install requests")
    sys.exit(1)

# Suppress InsecureRequestWarning for self-signed certs
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# PromQL query templates keyed by short metric name.
# {node_filter} and {ne_filter} are replaced at runtime based on --node.
#   {node_filter} => Kepler metrics (uses node_name label)
#   {ne_filter}   => node-exporter metrics (uses instance label)
QUERY_TEMPLATES = {
    "rapl_w": "kepler_node_cpu_watts{{{node_filter},{path_filter}}}",
    "active_w": "kepler_node_cpu_active_watts{{{node_filter},{path_filter}}}",
    "idle_w": "kepler_node_cpu_idle_watts{{{node_filter},{path_filter}}}",
    "cpu_ratio": "kepler_node_cpu_usage_ratio{{{node_filter}}}",
    "cpu_user": 'avg(rate(node_cpu_seconds_total{{mode="user",{ne_filter}}}[1m]))',
    "cpu_sys": 'avg(rate(node_cpu_seconds_total{{mode="system",{ne_filter}}}[1m]))',
    "freq_mhz": "avg(node_cpu_frequency_hertz{{{ne_filter}}}) / 1e6",
    "pod_w": 'sum(kepler_pod_cpu_watts{{pod_name=~"repeat-picalc.*",{node_filter}}})',
}


def build_queries(node: str, rapl_zone: str = "") -> dict:
    """Build PromQL queries, optionally filtered to a specific node and RAPL zone."""
    if node:
        node_filter = f'node_name="{node}"'
        ne_filter = f'instance="{node}"'
    else:
        node_filter = ""
        ne_filter = ""
    path_filter = f'path="{rapl_zone}"' if rapl_zone else ""
    return {
        key: tmpl.format(node_filter=node_filter, ne_filter=ne_filter,
                         path_filter=path_filter)
        for key, tmpl in QUERY_TEMPLATES.items()
    }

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

METRIC_ORDER = [
    "rapl_w",
    "active_w",
    "idle_w",
    "cpu_ratio",
    "cpu_user",
    "cpu_sys",
    "freq_mhz",
    "pod_w",
]


def run_oc(*args: str) -> str:
    """Run an oc command and return stdout."""
    cmd = ["oc"] + list(args)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        print(f"  oc command failed: {' '.join(cmd)}", file=sys.stderr)
        print(f"  stderr: {result.stderr.strip()}", file=sys.stderr)
    return result.stdout.strip()


def get_thanos_url() -> str:
    """Discover Thanos querier route URL."""
    route = run_oc(
        "get",
        "route",
        "thanos-querier",
        "-n",
        "openshift-monitoring",
        "-o",
        "jsonpath={.spec.host}",
    )
    if not route:
        print("ERROR: Cannot find thanos-querier route.", file=sys.stderr)
        print(
            "  Ensure User Workload Monitoring is enabled and Thanos is accessible.",
            file=sys.stderr,
        )
        sys.exit(1)
    return f"https://{route}"


def get_token() -> str:
    """Get bearer token from oc."""
    token = run_oc("whoami", "-t")
    if not token:
        print("ERROR: Cannot get token. Are you logged in with `oc login`?", file=sys.stderr)
        sys.exit(1)
    return token


def query_thanos(url: str, token: str, promql: str) -> float:
    """Execute an instant PromQL query against Thanos and return a scalar value."""
    try:
        resp = requests.get(
            f"{url}/api/v1/query",
            params={"query": promql},
            headers={"Authorization": f"Bearer {token}"},
            verify=False,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        print(f"  WARNING: query failed for '{promql}': {e}", file=sys.stderr)
        return 0.0

    if data.get("status") != "success":
        print(f"  WARNING: query returned status={data.get('status')} for '{promql}'", file=sys.stderr)
        return 0.0

    results = data.get("data", {}).get("result", [])
    if not results:
        return 0.0

    # For scalar results or single-vector results, return the value
    if data["data"]["resultType"] == "scalar":
        return float(results[1])

    # For vector, sum all values (handles multi-series queries)
    total = 0.0
    for r in results:
        val = float(r["value"][1])
        if not math.isnan(val) and not math.isinf(val):
            total += val
    return total


def discover_rapl_zones(url: str, token: str, node_filter: str) -> list:
    """Discover which RAPL zones are reported by Kepler (e.g. package, dram)."""
    promql = f'kepler_node_cpu_watts{{{node_filter}}}'
    try:
        resp = requests.get(
            f"{url}/api/v1/query",
            params={"query": promql},
            headers={"Authorization": f"Bearer {token}"},
            verify=False,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException:
        return []

    results = data.get("data", {}).get("result", [])
    zones = sorted({r["metric"].get("path", "") for r in results} - {""})
    return zones


def capture_snapshot(thanos_url: str, token: str, queries: dict) -> dict:
    """Capture all metrics as a snapshot dict with timestamp."""
    snap = {"timestamp": time.time()}
    for key, promql in queries.items():
        snap[key] = query_thanos(thanos_url, token, promql)
    return snap


# Inline Python pi-calculation script (Chudnovsky algorithm).
# Passed as a command argument to python3 -c in the container.
PI_CALC_SCRIPT = r"""
import sys, decimal

def chudnovsky_pi(num_digits):
    decimal.getcontext().prec = num_digits + 20
    C = 426880 * decimal.Decimal(10005).sqrt()
    K, M, X, L, S = 6, 1, 1, 13591409, 13591409
    n_terms = num_digits // 14 + 1
    for i in range(1, n_terms):
        M = M * (K**3 - 16*K) // ((i)**3)
        K += 12
        L += 545140134
        X *= -262537412640768000
        S += decimal.Decimal(M * L) / X
    return C / S

n_iters = int(sys.argv[1])
digits = int(sys.argv[2])
for i in range(n_iters):
    pi = chudnovsky_pi(digits)
    if i % 50 == 0:
        print(f"iteration {i}/{n_iters}", flush=True)
print(f"done: {n_iters} iterations, pi={str(pi)[:20]}...")
"""


def job_yaml(run_num: int, namespace: str, iterations: int, pi_digits: int,
             node: str, workers: int = 1) -> str:
    """Generate the pi-calculation Job YAML."""
    node_selector = ""
    if node:
        node_selector = f'      nodeSelector:\n        kubernetes.io/hostname: "{node}"\n'

    # Indent the script for YAML literal block (10 spaces = container.command item indent)
    script_lines = PI_CALC_SCRIPT.strip().split("\n")
    script_block = "\n".join(f"          {line}" for line in script_lines)

    return (
        f"apiVersion: batch/v1\n"
        f"kind: Job\n"
        f"metadata:\n"
        f"  name: repeat-picalc-{run_num}\n"
        f"  namespace: {namespace}\n"
        f"  labels:\n"
        f"    app: repeat-picalc\n"
        f"spec:\n"
        f"  activeDeadlineSeconds: 3600\n"
        f"  backoffLimit: 0\n"
        f"  completions: {workers}\n"
        f"  parallelism: {workers}\n"
        f"  template:\n"
        f"    metadata:\n"
        f"      labels:\n"
        f"        app: repeat-picalc\n"
        f"    spec:\n"
        f"{node_selector}"
        f"      containers:\n"
        f"      - name: picalc\n"
        f"        image: python:3-slim\n"
        f"        command:\n"
        f"        - python3\n"
        f"        - -c\n"
        f"        - |\n"
        f"{script_block}\n"
        f"        args:\n"
        f"        - \"{iterations}\"\n"
        f"        - \"{pi_digits}\"\n"
        f"      restartPolicy: Never\n"
    )


def ensure_namespace(namespace: str):
    """Create namespace if it doesn't exist."""
    result = subprocess.run(
        ["oc", "get", "namespace", namespace],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        print(f"  Creating namespace {namespace}...")
        run_oc("create", "namespace", namespace)


def deploy_job(run_num: int, namespace: str, iterations: int, pi_digits: int,
               node: str, workers: int = 1):
    """Deploy the pi-calculation Job."""
    yaml_content = job_yaml(run_num, namespace, iterations, pi_digits, node, workers)
    result = subprocess.run(
        ["oc", "create", "-f", "-"],
        input=yaml_content,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        print(f"  ERROR deploying job: {result.stderr}", file=sys.stderr)
        return False
    return True


def wait_for_pod_running(namespace: str, run_num: int, workers: int = 1,
                         timeout_secs: int = 120) -> bool:
    """Wait until all pi-calc pods are Running (or already finished)."""
    job_name = f"repeat-picalc-{run_num}"
    deadline = time.time() + timeout_secs
    while time.time() < deadline:
        # Get phases of all pods for this job
        output = run_oc(
            "get", "pods", "-n", namespace,
            "-l", f"job-name={job_name}",
            "-o", "jsonpath={.items[*].status.phase}",
        )
        if not output:
            time.sleep(3)
            continue
        phases = output.split()
        # All pods must be Running or already finished
        if all(p in ("Running", "Succeeded", "Failed") for p in phases) and len(phases) >= workers:
            return True
        time.sleep(3)
    print(f"  WARNING: pods for {job_name} did not reach Running within {timeout_secs}s", file=sys.stderr)
    return False


def wait_for_job_complete(namespace: str, run_num: int, workers: int = 1,
                          timeout_secs: int = 3600) -> bool:
    """Wait until the pi-calc Job completes (all workers succeeded or any failed)."""
    job_name = f"repeat-picalc-{run_num}"
    deadline = time.time() + timeout_secs
    while time.time() < deadline:
        # Check succeeded count
        succeeded = run_oc(
            "get", "job", job_name, "-n", namespace,
            "-o", "jsonpath={.status.succeeded}",
        )
        if succeeded and int(succeeded) >= workers:
            return True
        # Check failed count
        failed = run_oc(
            "get", "job", job_name, "-n", namespace,
            "-o", "jsonpath={.status.failed}",
        )
        if failed and int(failed) >= 1:
            print(f"  WARNING: job {job_name} failed", file=sys.stderr)
            return False
        time.sleep(5)
    print(f"  WARNING: job {job_name} did not complete within {timeout_secs}s", file=sys.stderr)
    return False


def is_job_complete(namespace: str, run_num: int, workers: int = 1) -> bool:
    """Check if the job has already completed (non-blocking)."""
    job_name = f"repeat-picalc-{run_num}"
    succeeded = run_oc(
        "get", "job", job_name, "-n", namespace,
        "-o", "jsonpath={.status.succeeded}",
    )
    if succeeded and int(succeeded) >= workers:
        return True
    failed = run_oc(
        "get", "job", job_name, "-n", namespace,
        "-o", "jsonpath={.status.failed}",
    )
    if failed and int(failed) >= 1:
        return True
    return False


def delete_job(run_num: int, namespace: str):
    """Delete the pi-calc Job and its pods."""
    job_name = f"repeat-picalc-{run_num}"
    run_oc("delete", "job", job_name, "-n", namespace, "--ignore-not-found=true")


def compute_stats(values: list) -> dict:
    """Compute mean, stddev, CV%, min, max for a list of values."""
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
    return {
        "mean": mean,
        "stddev": stddev,
        "cv_pct": cv_pct,
        "min": min(values),
        "max": max(values),
    }


def fmt_val(key: str, val: float) -> str:
    """Format a metric value for display."""
    if key == "freq_mhz":
        return f"{val:7.0f}"
    if key == "cpu_ratio":
        return f"{val:7.4f}"
    if key in ("cpu_user", "cpu_sys"):
        return f"{val:7.4f}"
    return f"{val:7.1f}"


def print_run_table(all_runs: list):
    """Print the per-run, per-phase table."""
    header = (
        f"{'Run':>3} | {'Phase':<7} | {'RAPL(W)':>7} | {'Active(W)':>9} | {'Idle(W)':>7} "
        f"| {'CPU%':>7} | {'User%':>7} | {'Sys%':>7} | {'Freq(MHz)':>9} | {'Pod(W)':>7}"
    )
    sep = "-" * len(header)
    print(header)
    print(sep)

    for run_data in all_runs:
        run_num = run_data["run"]
        for phase in ("before", "during", "after"):
            snap = run_data[phase]
            row = (
                f"{run_num:>3} | {phase:<7} "
                f"| {fmt_val('rapl_w', snap['rapl_w'])} "
                f"| {fmt_val('active_w', snap['active_w']):>9} "
                f"| {fmt_val('idle_w', snap['idle_w'])} "
                f"| {fmt_val('cpu_ratio', snap['cpu_ratio'])} "
                f"| {fmt_val('cpu_user', snap['cpu_user'])} "
                f"| {fmt_val('cpu_sys', snap['cpu_sys'])} "
                f"| {fmt_val('freq_mhz', snap['freq_mhz']):>9} "
                f"| {fmt_val('pod_w', snap['pod_w'])}"
            )
            print(row)


def print_summary(all_runs: list):
    """Print summary statistics for the during-load phase."""
    print()
    print("=== Summary (during-load phase) ===")
    header = f"{'Metric':<18} | {'Mean':>8} | {'StdDev':>8} | {'CV%':>7} | {'Min':>8} | {'Max':>8}"
    print(header)
    print("-" * len(header))

    for key in METRIC_ORDER:
        values = [r["during"][key] for r in all_runs]
        stats = compute_stats(values)
        label = METRIC_LABELS[key]
        if key == "freq_mhz":
            print(
                f"{label:<18} | {stats['mean']:>8.0f} | {stats['stddev']:>8.0f} "
                f"| {stats['cv_pct']:>6.1f}% | {stats['min']:>8.0f} | {stats['max']:>8.0f}"
            )
        elif key in ("cpu_ratio", "cpu_user", "cpu_sys"):
            print(
                f"{label:<18} | {stats['mean']:>8.4f} | {stats['stddev']:>8.4f} "
                f"| {stats['cv_pct']:>6.1f}% | {stats['min']:>8.4f} | {stats['max']:>8.4f}"
            )
        else:
            print(
                f"{label:<18} | {stats['mean']:>8.2f} | {stats['stddev']:>8.2f} "
                f"| {stats['cv_pct']:>6.1f}% | {stats['min']:>8.2f} | {stats['max']:>8.2f}"
            )


def write_json_output(all_runs: list, args: argparse.Namespace, output_file: str,
                      thanos_url: str, queries: dict, test_start: float,
                      node_cpus: int = 0, rapl_zones: list = None,
                      rapl_zone: str = ""):
    """Write full results to JSON file."""
    iterations_list = [int(x) for x in args.iterations.split(",")]
    output = {
        "config": {
            "iterations": iterations_list,
            "pi_digits": args.pi_digits,
            "stabilize": args.stabilize,
            "cooldown": args.cooldown,
            "namespace": args.namespace,
            "node": args.node,
            "node_cpus": node_cpus,
            "workers": args.workers,
            "rapl_zones": rapl_zones or [],
            "rapl_zone": rapl_zone,
        },
        "thanos_url": thanos_url,
        "queries": queries,
        "test_start": test_start,
        "test_end": time.time(),
        "runs": all_runs,
        "summary": {},
    }
    for key in METRIC_ORDER:
        values = [r["during"][key] for r in all_runs]
        output["summary"][key] = compute_stats(values)

    with open(output_file, "w") as f:
        json.dump(output, f, indent=2)
    print(f"\nResults written to {output_file}")


def main():
    parser = argparse.ArgumentParser(
        description="Workload repeatability test for Kepler power metrics",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Examples:
              # Single worker (~6% on 16-CPU node)
              python3 run.py --iterations 1000,1050,1065 --pi-digits 5000 --stabilize 30

              # 6 workers (~38% on 16-CPU node)
              python3 run.py --iterations 1000,1050,1065 --workers 6 --pi-digits 5000 --node worker-0
        """),
    )
    parser.add_argument(
        "--iterations", required=True,
        help="Comma-separated list of pi-calc loop counts per run (e.g. 1000,1050,1065)"
    )
    parser.add_argument(
        "--pi-digits", type=int, default=10000,
        help="Number of digits of pi to compute per iteration (default: 10000)"
    )
    parser.add_argument(
        "--stabilize", type=int, default=30,
        help="Seconds to wait after pod starts before capturing 'during' snapshot (default: 30)"
    )
    parser.add_argument(
        "--cooldown", type=int, default=30, help="Cooldown between runs in seconds (default: 30)"
    )
    parser.add_argument(
        "--namespace", default="powermon-test", help="Namespace for workload (default: powermon-test)"
    )
    parser.add_argument("--node", default="", help="Pin workload to specific node (optional)")
    parser.add_argument(
        "--workers", type=int, default=1,
        help="Number of parallel pods per run (default: 1). Each pod uses ~1 CPU core."
    )
    parser.add_argument("--output", default="", help="Write JSON results to file (optional)")

    args = parser.parse_args()

    # Parse and validate iterations
    try:
        iterations_list = [int(x.strip()) for x in args.iterations.split(",")]
    except ValueError:
        parser.error("--iterations must be comma-separated integers (e.g. 1000,1050,1065)")
    if not iterations_list:
        parser.error("--iterations must contain at least one value")
    for v in iterations_list:
        if v < 1:
            parser.error(f"iteration count must be >= 1, got {v}")

    num_runs = len(iterations_list)

    # Get node CPU count if node is specified
    node_cpus = 0
    if args.node:
        cpu_str = run_oc(
            "get", "node", args.node,
            "-o", "jsonpath={.status.capacity.cpu}",
        )
        if cpu_str and cpu_str.isdigit():
            node_cpus = int(cpu_str)

    # Discover Thanos and get auth token
    print("Discovering Thanos querier route...")
    thanos_url = get_thanos_url()
    token = get_token()
    print(f"  Thanos URL: {thanos_url}")

    # Verify connectivity with a simple query
    print("Verifying Thanos connectivity...")
    test_val = query_thanos(thanos_url, token, "up")
    if test_val == 0:
        print("  WARNING: test query returned 0 — Thanos may not be reachable", file=sys.stderr)
    else:
        print("  OK")

    # Discover RAPL zones and select primary: package > core
    node_filter = f'node_name="{args.node}"' if args.node else ""
    rapl_zones = discover_rapl_zones(thanos_url, token, node_filter)
    print(f"  RAPL zones available: {', '.join(rapl_zones) if rapl_zones else 'none'}")

    # Select the zone to use for power queries
    zone_names = [z.replace("aggregated-", "") for z in rapl_zones]
    if "package" in zone_names:
        rapl_zone = rapl_zones[zone_names.index("package")]
    elif "core" in zone_names:
        rapl_zone = rapl_zones[zone_names.index("core")]
    else:
        print("  ERROR: No package or core RAPL zone found. Cannot measure CPU power.", file=sys.stderr)
        sys.exit(1)
    print(f"  Using RAPL zone: {rapl_zone}")

    # Build queries filtered to the selected RAPL zone
    queries = build_queries(args.node, rapl_zone)

    # Ensure namespace exists
    ensure_namespace(args.namespace)

    workers = args.workers
    target_pct = f" (~{workers/node_cpus*100:.0f}% CPU)" if node_cpus else ""

    print()
    print("=== Workload Repeatability Test ===")
    print(f"Runs: {num_runs} | Workers: {workers}{target_pct} | Pi digits: {args.pi_digits} | Stabilize: {args.stabilize}s | Cooldown: {args.cooldown}s")
    print(f"Iterations per run: {iterations_list}")
    if args.node:
        print(f"Node: {args.node}" + (f" ({node_cpus} CPUs)" if node_cpus else ""))
    else:
        print("Node: all (use --node to pin to a specific node)")
    print()

    all_runs = []
    test_start = time.time()

    for i, n_iters in enumerate(iterations_list):
        run_num = i + 1
        print(f"--- Run {run_num}/{num_runs} ({n_iters} iterations) ---")

        # Phase 1: Before snapshot
        print("  Capturing 'before' snapshot...")
        before_snap = capture_snapshot(thanos_url, token, queries)

        # Phase 2: Deploy workload
        print(f"  Deploying pi-calc job (repeat-picalc-{run_num}, {workers} workers x {n_iters} iters x {args.pi_digits} digits)...")
        if not deploy_job(run_num, args.namespace, n_iters, args.pi_digits, args.node, workers):
            print("  ERROR: Failed to deploy job, skipping run", file=sys.stderr)
            continue

        # Phase 3: Wait for pods to be running
        print(f"  Waiting for {workers} pod(s) to start...")
        if not wait_for_pod_running(args.namespace, run_num, workers):
            print("  ERROR: Pods did not start, cleaning up and skipping run", file=sys.stderr)
            delete_job(run_num, args.namespace)
            continue

        load_start = time.time()

        # Phase 4: Stabilize wait, but check if job finishes early
        print(f"  Pod running. Waiting {args.stabilize}s for stabilization...")
        stabilize_end = time.time() + args.stabilize
        job_finished_early = False
        while time.time() < stabilize_end:
            if is_job_complete(args.namespace, run_num, workers):
                print("  WARNING: job completed before stabilize period ended", file=sys.stderr)
                job_finished_early = True
                break
            time.sleep(5)

        # Phase 5: During snapshot
        print("  Capturing 'during' snapshot...")
        during_snap = capture_snapshot(thanos_url, token, queries)

        # Phase 6: Wait for job to complete (if it hasn't already)
        if not job_finished_early:
            print("  Waiting for job to complete...")
            wait_for_job_complete(args.namespace, run_num, workers)

        load_end = time.time()

        # Phase 7: Delete job (cleanup)
        print("  Deleting job...")
        delete_job(run_num, args.namespace)

        # Phase 8: Wait for pod power metric to clear, then cooldown
        if run_num < num_runs:
            print("  Waiting for pod power metric to reach zero...")
            pod_query = queries["pod_w"]
            clear_deadline = time.time() + 300  # 5 min max
            while time.time() < clear_deadline:
                pod_w = query_thanos(thanos_url, token, pod_query)
                if pod_w < 1.0:
                    print("  Pod power cleared.")
                    break
                time.sleep(15)
            else:
                print("  WARNING: pod power did not clear within 5 min", file=sys.stderr)
            print(f"  Cooldown: {args.cooldown}s...")
            time.sleep(args.cooldown)

        # Phase 9: After snapshot
        print("  Capturing 'after' snapshot...")
        after_snap = capture_snapshot(thanos_url, token, queries)

        run_data = {
            "run": run_num,
            "iterations": n_iters,
            "load_start": load_start,
            "load_end": load_end,
            "before": before_snap,
            "during": during_snap,
            "after": after_snap,
        }
        all_runs.append(run_data)
        print()

    if not all_runs:
        print("ERROR: No successful runs completed.", file=sys.stderr)
        sys.exit(1)

    # Print results
    print_run_table(all_runs)
    print_summary(all_runs)

    # Optional JSON output
    if args.output:
        write_json_output(all_runs, args, args.output, thanos_url, queries, test_start, node_cpus, rapl_zones, rapl_zone)


if __name__ == "__main__":
    main()
