<!-- SPDX-FileCopyrightText: 2025 The Kepler Authors -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Kepler Repeatability Test Suite

Runs deterministic pi-calculation workloads on bare-metal OpenShift clusters and captures Kepler + node-exporter metrics to assess power measurement repeatability and accuracy.

## Overview

This test suite deploys Kubernetes Jobs that compute pi using the Chudnovsky algorithm (100% CPU-bound, single-threaded). The workload is deterministic and produces consistent CPU utilization, making it ideal for measuring power metric stability.

**Key Features**:

- Deterministic workload (pi-calculation, not stress-ng)
- Multi-worker support for parallel execution
- Automatic RAPL zone discovery
- Time-series charts with run phase annotations
- CV% (Coefficient of Variation) stability metrics
- Power model fitting with regression analysis
- Comparison between Kepler attribution and regression models

## Prerequisites

### Cluster Setup

1. **User Workload Monitoring (UWM)**: Must be enabled

   ```bash
   # Verify Thanos querier route exists
   oc get route thanos-querier -n openshift-monitoring
   ```

2. **RAPL Zones**: Check availability from Kepler pod

   ```bash
   oc exec -n kepler daemonset/kepler -- \
     curl -s localhost:28282/metrics | \
     grep 'kepler_node_cpu_watts{.*path=' | head -5
   ```

   Look for `path="aggregated-package"` or `path="package"` labels.

3. **Kepler Metrics**: Verify metrics are scraped

   ```bash
   TOKEN=$(oc whoami -t)
   THANOS=$(oc get route thanos-querier -n openshift-monitoring -o jsonpath='{.spec.host}')
   
   curl -s -k -H "Authorization: Bearer $TOKEN" \
     "https://$THANOS/api/v1/query?query=kepler_node_cpu_watts" | jq .
   ```

### Python Dependencies

```bash
pip install requests numpy
```

- **requests**: Query Thanos for metrics
- **numpy**: Fit power models (only needed for `model.py`)

## Scripts

### run.py - Main Test Runner

Deploys pi-calculation Jobs and captures metrics before/during/after each run.

**Usage**:

```bash
python3 run.py --iterations ITERS --pi-digits N --node NODE [OPTIONS]
```

**Required Options**:

- `--iterations ITERS`: Comma-separated loop counts (e.g., `60,60,60` for 3 runs)
- `--pi-digits N`: Digits of pi per iteration (default: 10000)

**Optional**:

- `--stabilize SECS`: Wait before 'during' snapshot (default: 30)
- `--cooldown SECS`: Rest between runs (default: 30)
- `--namespace NS`: Kubernetes namespace (default: powermon-test)
- `--node NODE`: Pin workload to specific node
- `--workers N`: Parallel pods per run (default: 1)
- `--output FILE`: Save JSON results

**Examples**:

```bash
# Single worker, 3 runs
python3 run.py --iterations 60,60,60 --pi-digits 5000 --node worker-0

# 5 parallel workers, 5 runs, save to JSON
python3 run.py --iterations 60,60,60,60,60 --workers 5 \
  --pi-digits 10000 --node worker-0 --output results.json

# Quick test (3 runs, lower precision, shorter cooldown)
python3 run.py --iterations 30,30,30 --pi-digits 1000 \
  --stabilize 15 --cooldown 15 --node worker-0
```

**Output**: JSON file with snapshots, summary statistics, and PromQL queries used.

### report.py - HTML Report Generator

Converts JSON results into interactive HTML reports with Chart.js visualizations.

**Usage**:

```bash
python3 report.py INPUT_FILE -o OUTPUT_FILE
python3 report.py --test LABEL FILE [--test LABEL FILE ...] -o OUTPUT_FILE
```

**Options**:

- `INPUT_FILE`: Single JSON file (positional, shorthand)
- `-o, --output FILE`: Output HTML path (default: report.html)
- `--test LABEL FILE`: Named test for multi-tab report (repeatable)

**Examples**:

```bash
# Single test report
python3 report.py results.json -o report.html

# Multi-tab report
python3 report.py -o report.html \
  --test "5w-10%" results/5w-10pct.json \
  --test "15w-31%" results/15w-31pct.json \
  --test "30w-63%" results/30w-63pct.json
```

**Features**:

- Time-series charts with run phase annotations (red boxes)
- CV calculation windows (dashed green lines)
- Gaps at cooldown periods (line breaks, not continuous)
- CV% stability cards (color-coded: green <5%, orange 5-10%, red >10%)
- Per-run bar chart comparison
- Known artifacts documentation

### model.py - Power Model Fitting

Fits power models using RAPL hardware power and node-exporter CPU metrics (does NOT use Kepler-derived metrics).

**Usage**:

```bash
python3 model.py INPUT_DIR -o OUTPUT_FILE
```

**Options**:

- `INPUT_DIR`: Directory with `*w.json` files (e.g., `1w.json`, `2w.json`)
- `-o, --output FILE`: Output HTML (default: model-report.html)
- `--no-html`: Skip HTML, print summary only

**Examples**:

```bash
# Fit models from scaling test results
python3 model.py results-scaling-20260318-191946/ -o model.html

# Multi-config (auto-discovers subdirectories)
python3 model.py results-scaling-multi/ -o model.html
```

**Candidate Models**:

1. **Linear**: P = a + b·U
2. **Quadratic**: P = a + b·U + c·U²
3. **User + System**: P = a + b·U_user + c·U_sys
4. **CPU + Freq**: P = a + b·U + c·f
5. **Full Multivariate**: P = a + b·U_user + c·U_sys + d·f

**Primary Output**: Decomposed model (idle baseline + active power through origin)

**Features**:

- Power decomposition (idle + active)
- Kepler attribution vs regression comparison
- Model selection via AICc (Akaike Information Criterion)
- Residual analysis
- Frequency vs utilization scatter
- Power scaling bars (watts per worker)

### run-suite.sh - Multi-Config Test Orchestrator

Runs multiple test configurations and generates a combined HTML report.

**Usage**:

```bash
./run-suite.sh --node NODE [OPTIONS]
```

**Options**:

- `--node NODE`: Target worker node (REQUIRED)
- `--pi-digits N`: Pi precision (default: 10000)
- `--stabilize SECS`: Stabilize delay (default: 30)
- `--cooldown SECS`: Cooldown duration (default: 30)
- `--workers N`: Default parallel pods (default: 1)
- `--tests 'label|iters[|workers] ...'`: Space-separated configs
- `--output-dir DIR`: Results directory (default: results-YYYYMMDD-HHMMSS)

**Default Tests**:

```
pi-10k_x60|60,60,60,60,60
pi-10k_x63|63,63,63,63,63
pi-10k_x66|66,66,66,66,66
```

**Examples**:

```bash
# Default: 3 tests with slightly different iteration counts
./run-suite.sh --node worker-0

# Custom configs with different worker counts
./run-suite.sh --node worker-0 \
  --tests "1w|60,60,60|1 5w|60,60,60|5 10w|60,60,60|10"

# Quick test suite
./run-suite.sh --node worker-0 --pi-digits 5000 \
  --tests "run1|30,30,30 run2|35,35,35"
```

**Output**:

```
results-YYYYMMDD-HHMMSS/
├── pi-10k_x60.json
├── pi-10k_x63.json
├── pi-10k_x66.json
└── report.html  (multi-tab combined report)
```

### run-scaling.sh - Scaling Test Orchestrator

Runs tests at different worker counts for power model fitting.

**Usage**:

```bash
./run-scaling.sh --node NODE [OPTIONS]
```

**Options**:

- `--node NODE`: Target worker node (REQUIRED)
- `--workers LIST`: Comma-separated worker counts (default: 1,2,3,4,5)
- `--iterations N`: Iterations per level (default: 60)
- `--pi-digits LIST`: Comma-separated precision values (default: 10000)
- `--stabilize SECS`: Stabilize delay (default: 30)
- `--cooldown SECS`: Cooldown duration (default: 30)
- `--output-dir DIR`: Results directory (default: results-scaling-YYYYMMDD-HHMMSS)

**Examples**:

```bash
# Single config: 1-5 workers
./run-scaling.sh --node worker-0 --workers "1,2,3,4,5"

# Multi-config: 3 pi-digit values × 3 worker levels
./run-scaling.sh --node worker-0 --workers "1,3,5" \
  --pi-digits "5000,10000,20000"

# Full scaling test (1-48 workers on 48-CPU node)
./run-scaling.sh --node worker-0 \
  --workers "1,2,3,4,5,6,8,10,12,15,18,24,30,36,42,48"
```

**Output** (single config):

```
results-scaling-YYYYMMDD-HHMMSS/
├── 1w.json
├── 2w.json
├── 3w.json
├── 4w.json
├── 5w.json
├── report.html          (scaling charts)
└── model-report.html    (power models)
```

**Output** (multi-config):

```
results-scaling-YYYYMMDD-HHMMSS/
├── pi-5k/
│   ├── 1w.json
│   ├── 3w.json
│   ├── 5w.json
│   └── report.html
├── pi-10k/
│   ├── 1w.json
│   ├── 3w.json
│   ├── 5w.json
│   └── report.html
└── model-report.html    (comparison across configs)
```

## Workflow: How Scripts Work Together

### Single Repeatability Test

```
┌─────────────┐
│ run.py      │  Deploy 5 pi-calc jobs
│             │  Capture before/during/after snapshots
│             │  → results.json
└──────┬──────┘
       │
┌──────▼──────────┐
│ report.py       │  results.json → report.html
│                 │  (time-series, CV%, stability)
└─────────────────┘
```

### Multi-Config Test Suite

```
┌─────────────────┐
│ run-suite.sh    │
│                 │  Runs 3 × run.py
│                 │  Creates results-YYYYMMDD-HHMMSS/
│                 │  ├── config1.json
│                 │  ├── config2.json
│                 │  ├── config3.json
│                 │  └─ report.html (multi-tab)
└─────────────────┘
```

### Scaling Test with Power Models

```
┌──────────────────┐
│ run-scaling.sh   │
│                  │  Runs 5 × run.py (1w, 2w, 3w, 4w, 5w)
│                  │  Creates results-scaling-YYYYMMDD-HHMMSS/
│                  │  ├── 1w.json
│                  │  ├── 2w.json
│                  │  ├── 3w.json
│                  │  ├── 4w.json
│                  │  ├── 5w.json
│                  │  ├── report.html (scaling charts)
│                  │  └── model-report.html (power models)
└──────────────────┘
```

## Metrics Captured

All metrics are captured in three phases per run: **before**, **during**, **after**.

| Metric | Source | Description |
|--------|--------|-------------|
| `rapl_w` | Kepler | RAPL hardware power (Watts) |
| `active_w` | Kepler | Attributed/active power (Watts) |
| `idle_w` | Kepler | Unattributed/idle power (Watts) |
| `cpu_ratio` | Kepler | CPU usage ratio (0-1) |
| `cpu_user` | node-exporter | User-mode CPU time (0-1) |
| `cpu_sys` | node-exporter | System-mode CPU time (0-1) |
| `freq_mhz` | node-exporter | Average CPU frequency (MHz) |
| `pod_w` | Kepler | Power attributed to test pods (Watts) |

**Note**: `active_w + idle_w = rapl_w` (decomposed power)

## Output Structure

### JSON Format (from run.py)

```json
{
  "config": {
    "iterations": [60, 60, 60],
    "pi_digits": 10000,
    "stabilize": 30,
    "cooldown": 30,
    "namespace": "powermon-test",
    "node": "worker-0",
    "node_cpus": 48,
    "workers": 1,
    "rapl_zones": ["aggregated-package", "aggregated-dram"],
    "rapl_zone": "aggregated-package"
  },
  "thanos_url": "https://...",
  "queries": {
    "rapl_w": "kepler_node_cpu_watts{node_name=\"worker-0\",path=\"aggregated-package\"}",
    ...
  },
  "test_start": 1773841796.59,
  "test_end": 1773842337.62,
  "runs": [
    {
      "run": 1,
      "iterations": 60,
      "load_start": 1773841808.70,
      "load_end": 1773842329.01,
      "before": {
        "timestamp": 1773841796.59,
        "rapl_w": 89.55,
        "active_w": 0.64,
        "idle_w": 88.91,
        "cpu_ratio": 0.0071,
        "cpu_user": 0.0051,
        "cpu_sys": 0.0013,
        "freq_mhz": 1751.42,
        "pod_w": 0.0
      },
      "during": { ... },
      "after": { ... }
    },
    ...
  ],
  "summary": {
    "rapl_w": {
      "mean": 125.64,
      "stddev": 0.32,
      "cv_pct": 0.25,
      "min": 125.10,
      "max": 126.20
    },
    ...
  },
  "timeseries": {
    "rapl_w": [
      [1773841736.59, 88.63],
      [1773841751.59, 90.00],
      ...
    ],
    ...
  }
}
```

### HTML Report Sections (from report.py)

1. **Header**: Test metadata, generated timestamp
2. **Tab Navigation**: One tab per test (if multiple)
3. **Test Background**: Objectives, methodology
4. **Time-Series Charts** (5 groups):
   - Node Power (RAPL + idle decomposition)
   - Workload Power (attributed + pod)
   - CPU Usage Ratio
   - CPU Utilization (user + system)
   - CPU Frequency
5. **CV% Stability Cards**: Color-coded performance indicators
6. **Per-Run Bar Chart**: Direct comparison
7. **Summary Statistics Table**: All metrics with CV%
8. **Detailed Results Table**: All 9 phases (3 runs × 3 phases)
9. **Known Artifacts**: Explains edge cases
10. **Data Sources**: PromQL queries used

### HTML Model Report (from model.py)

1. **Header**: Node info, RAPL zone, data points
2. **Decomposed Model Box**: P_idle and P_active equations
3. **Profile Cards**: Idle power, active power, R², ranges
4. **Power Decomposition Charts**: Total and active power curves
5. **Kepler vs Regression Comparison**: Attribution differences
6. **Alternative Models Grid**: 5 candidate models with plots
7. **Residual Chart**: Fit quality
8. **Frequency vs Utilization**: Scaling behavior
9. **Power Scaling Bars**: Watts per worker
10. **Model Comparison Table**: R², adj.R², RMSE, AICc
11. **Methodology**: Explains decomposition and selection

## Interpreting Results

### CV% (Coefficient of Variation)

Measures relative variability:

- **< 5%**: Excellent repeatability (green)
- **5-10%**: Acceptable repeatability (orange)
- **> 10%**: Poor repeatability, investigate (red)

Formula: `CV% = (stddev / mean) × 100`

**Example**: If mean RAPL power is 125W with stddev 0.32W:
- CV% = (0.32 / 125) × 100 = 0.26%
- This is excellent repeatability

### Time-Series Charts

- **Red boxes**: Load windows (when workload is running)
- **Dashed green lines**: CV calculation window (trims edge effects)
- **Line breaks**: Cooldown gaps (data deliberately not continuous)
- **Points visible**: No smoothing, shows actual data

**Edge effects**: First/last few points may spike due to metric scrape timing. CV% window trims these automatically.

### Power Attribution Comparison

**Kepler Attribution**: Uses proportional CPU time to attribute power to pods/containers.

**Regression Models**: Fit power as a function of CPU utilization, frequency, etc.

**Known behavior**: At low utilization, Kepler tends to under-attribute power compared to regression models because idle power is not proportionally distributed.

**Example**: At 10% CPU usage:
- RAPL: 95W total
- Kepler active_w: 5W (attributed)
- Regression P_active: 8W (fitted)
- Difference: Kepler attributes less power than regression predicts

This is expected and documented. Regression models fit total power, while Kepler only attributes the active portion.

## Known Issues

### 1. Stale Pod Power (Prometheus 5-Minute Staleness)

**Symptom**: Charts show pod power remaining non-zero between runs even though pods have terminated.

**Cause**: Prometheus marks time-series as stale after 5 minutes without new samples. The last non-zero value persists until staleness kicks in.

**Mitigation**:

- **Kepler-side**: Kepler emits `0W` with `state=running` for disappeared pods
- **Test-side**: `run.py` polls for `pod_w < 1W` before cooldown

**Verify fix**: Check if you see zero-power metrics:

```bash
oc exec -n kepler daemonset/kepler -- \
  curl -s localhost:28282/metrics | \
  grep 'kepler_pod_cpu_watts.*state="running".*} 0$'
```

### 2. Chart Edge Spikes

**Symptom**: First and last few data points on charts show spikes or dips.

**Cause**: Metric scrapes may occur during ramp-up/ramp-down or between query window and actual load window.

**Mitigation**: CV% calculation automatically trims 5 samples from each end (controlled by `CV_END_TRIM` in `report.py`).

### 3. Energy Threshold for Terminated Pods

**Symptom**: Terminated pods may not appear in metrics with `state=terminated` if energy consumption is too low.

**Cause**: Kepler only tracks terminated pods that have accumulated sufficient energy (threshold check).

**Workaround**: Use longer-running workloads or higher worker counts to ensure terminated pods cross the energy threshold.

## Troubleshooting

### "No RAPL zones found"

**Check**:

1. Verify hardware supports RAPL (Intel/AMD server CPUs)
2. Check Kepler pod can access RAPL:

   ```bash
   oc exec -n kepler daemonset/kepler -- \
     ls -l /host/sys/class/powercap/intel-rapl/
   ```

3. Verify Kepler is scraping RAPL metrics:

   ```bash
   oc exec -n kepler daemonset/kepler -- \
     curl -s localhost:28282/metrics | grep kepler_node_cpu_watts
   ```

**Fix**: Ensure Kepler DaemonSet has `hostPath` mount for `/sys`.

### "Thanos querier not found"

**Check**:

```bash
oc get route thanos-querier -n openshift-monitoring
```

**Fix**: Enable User Workload Monitoring in your cluster.

### "Pod power not dropping to zero"

**Check**: Verify Kepler has the zero-power fix:

```bash
oc exec -n kepler daemonset/kepler -- \
  curl -s localhost:28282/metrics | \
  grep 'kepler_pod_cpu_watts.*state="running".*} 0$'
```

**Fix**: Upgrade to a Kepler version with the disappeared-pod zero-power emission feature.

### "Charts show only dots, no lines"

**Symptom**: Time-series charts render as scattered dots instead of connected lines.

**Cause**: Auto-detected time step is too large (data is too sparse).

**Check**: Look at JSON `timeseries` arrays to verify points are ~5-15 seconds apart.

**Fix**: Use `--stabilize` and `--cooldown` values that provide sufficient data density, or reduce the query step in `report.py` (line 750).

### "Job fails to start"

**Check**:

1. Namespace exists: `oc get ns powermon-test`
2. Image pull succeeds: `oc get events -n powermon-test`
3. Node is schedulable: `oc get nodes`

**Fix**: Check Job logs:

```bash
oc logs -n powermon-test job/repeat-picalc-1
```

## Advanced Usage

### Custom RAPL Zone Selection

By default, `run.py` auto-selects `aggregated-package` or `package`. To override:

1. List available zones:

   ```bash
   oc exec -n kepler daemonset/kepler -- \
     curl -s localhost:28282/metrics | \
     grep 'kepler_node_cpu_watts{' | cut -d'{' -f2 | cut -d'}' -f1 | sort -u
   ```

2. Modify PromQL queries in `run.py` (search for `rapl_zone` variable)

### Regenerating Reports from Existing JSON

Reports can be regenerated without re-running tests:

```bash
# Single report
python3 report.py old-results.json -o new-report.html

# Multi-tab report
python3 report.py -o combined.html \
  --test "Test A" results-a.json \
  --test "Test B" results-b.json

# Power models
python3 model.py results-scaling-dir/ -o new-model.html
```

**Note**: Time-series data is cached in JSON after first fetch.

### Using Different pi-Digits for Intensity Control

Higher `--pi-digits` increases computation time per iteration:

- `--pi-digits 1000`: ~0.5s per iteration (light load)
- `--pi-digits 5000`: ~2s per iteration (medium load)
- `--pi-digits 10000`: ~4s per iteration (heavy load)
- `--pi-digits 20000`: ~8s per iteration (very heavy load)

Combine with `--workers` to control total CPU utilization.

## References

- [Kepler GitHub](https://github.com/sustainable-computing-io/kepler)
- [Chudnovsky Algorithm](https://en.wikipedia.org/wiki/Chudnovsky_algorithm)
- [RAPL Power Capping](https://www.kernel.org/doc/html/latest/power/powercap/powercap.html)
- [Prometheus Staleness](https://prometheus.io/docs/prometheus/latest/querying/basics/#staleness)
