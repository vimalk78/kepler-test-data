# Kepler Repeatability Test Data

Tooling and results for measuring the repeatability of Kepler power metrics
on bare-metal OpenShift clusters with RAPL.

## Commands

```bash
# Run a single test (pi-calc workload, 5 runs)
python3 repeatability-test/run.py \
  --iterations 60,60,60,60,60 --pi-digits 10000 \
  --stabilize 30 --cooldown 30 --node <worker-node> \
  --output results.json

# Run a full suite (multiple intensity levels + combined report)
./repeatability-test/run-suite.sh --node <worker-node>

# Generate/regenerate HTML report from existing JSON results
python3 repeatability-test/report.py results.json -o report.html

# Multi-test tabbed report
python3 repeatability-test/report.py -o report.html \
  --test "5w-10%" results/5w-10pct.json \
  --test "15w-31%" results/15w-31pct.json
```

## Project Structure

```text
kepler-test-data/
├── repeatability-test/        # Test scripts
│   ├── run.py                 # Main test runner (deploys pi-calc Jobs, captures metrics)
│   ├── report.py              # HTML report generator (Chart.js, tabbed, CV% cards)
│   ├── run-suite.sh           # Bash wrapper to run multiple test configs + combined report
│   └── README.md              # Documentation
├── results-20260309-211809/   # Single-worker results (pi-10k x60/x63/x66)
├── results-20260310-202239/   # Multi-worker results (5w/15w/30w at 10k digits)
│   ├── 5w-10pct.json
│   ├── 15w-31pct.json
│   ├── 30w-63pct.json
│   └── report.html            # Combined HTML report
└── results-*.json             # Older standalone results (stress-ng era)
```

## Prerequisites

- Kepler deployed and scraped via User Workload Monitoring (UWM)
- `oc` logged in with cluster-admin (Thanos querier must be accessible)
- Bare-metal nodes with RAPL access
- Python 3.9+ with `requests`: `pip install requests`

## Current State (as of 2026-03-10)

### Completed

- Pi-calc deterministic workload (replaced stress-ng for better repeatability)
- Multi-worker support (`--workers N` for parallel pods)
- Time-series charts with run phase annotations (Chart.js + annotation plugin)
- Chart splitting: node power vs workload power, CPU ratio vs CPU utilization
- Data source labels in charts ([Kepler] vs [node-exporter])
- RAPL zone discovery and selection (package > core)
- Per-run bar chart comparison
- Known artifacts documentation (stale pod power, chart edge spikes)
- Cached time-series in JSON (report.py fetches once, then reuses)

### Test Results Available

- **results-20260309-211809/**: Single worker, 5 runs each at 60/63/66 iterations
- **results-20260310-202239/**: 5/15/30 workers (~10%/31%/63% CPU on 48-CPU node)

## Permissions

### Allowed (no approval needed)

- Read any project files
- Run test scripts (run.py, report.py, run-suite.sh)
- Create/modify test scripts and report templates
- Query cluster metrics (PromQL via Thanos)

### Requires approval

- Committing changes (NEVER commit unless explicitly asked)
- Any git push, rebase, or reset operation
- Deploying workloads to the cluster (run.py creates Jobs)

### Never allowed

- Post comments to PRs or issues directly
- Any write operations to upstream GitHub (read-only only)

## Conventions

All Python/shell files must have SPDX headers:

```python
# SPDX-FileCopyrightText: 2025 The Kepler Authors
# SPDX-License-Identifier: Apache-2.0
```

When generating markdown: always add blank lines around lists, fenced code blocks, and headings.
