<!-- SPDX-FileCopyrightText: 2025 The Kepler Authors -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Workload Repeatability Test

Runs the same stress-ng workload N times on a bare-metal OCP cluster and
captures Kepler + node-exporter metrics before/during/after each run.
Computes mean, stddev, and CV% to assess measurement repeatability.

## Prerequisites

- Kepler deployed and scraped via User Workload Monitoring (UWM)
- `oc` logged in with cluster-admin
- Bare-metal nodes with RAPL access
- Python 3.9+ with `requests`: `pip install requests`

## Usage

```bash
# Basic run (5 iterations, 60s each, 30s cooldown)
python3 run.py

# Quick test (3 runs, 30s duration)
python3 run.py --runs 3 --duration 30 --cooldown 15

# Pin to a specific node and save JSON output
python3 run.py --runs 5 --node worker-0.example.com --output results.json

# Heavy load test
python3 run.py --cpu-workers 4 --cpu-load 90 --duration 120
```

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `--runs` | 5 | Number of repetitions |
| `--duration` | 60 | Workload duration per run (seconds) |
| `--cooldown` | 30 | Cooldown between runs (seconds) |
| `--cpu-workers` | 2 | stress-ng CPU workers |
| `--cpu-load` | 75 | stress-ng CPU load percent |
| `--namespace` | powermon-test | Namespace for workload |
| `--node` | | Pin workload to specific node |
| `--output` | | Write JSON results to file |

## Metrics Captured

| Metric | Source | Description |
|--------|--------|-------------|
| RAPL Power (W) | Kepler | Total node CPU power |
| Active Power (W) | Kepler | Dynamic/active CPU power |
| Idle Power (W) | Kepler | Baseline idle CPU power |
| CPU Usage Ratio | Kepler | Node CPU utilization ratio |
| CPU User % | node-exporter | User-mode CPU time |
| CPU System % | node-exporter | System-mode CPU time |
| CPU Freq (MHz) | node-exporter | Average CPU scaling frequency |
| Pod Power (W) | Kepler | Power attributed to stress pods |
