<!-- SPDX-FileCopyrightText: 2025 The Kepler Authors -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Kepler Repeatability Test Data

Tooling and results for measuring the repeatability of Kepler power metrics on bare-metal OpenShift clusters with RAPL hardware support.

This repository contains test scripts that deploy deterministic workloads, capture power metrics from Kepler and node-exporter, and generate interactive HTML reports showing measurement stability, power attribution accuracy, and power model fitting.

## Quick Start

```bash
# Install dependencies
pip install requests numpy

# Log in to your OpenShift cluster
oc login <cluster-url>

# Run a simple 3-iteration repeatability test
python3 repeatability-test/run.py \
  --iterations 60,60,60 --pi-digits 5000 \
  --node <worker-node-name> --output results.json

# Generate HTML report
python3 repeatability-test/report.py results.json -o report.html

# View in browser
open report.html  # macOS
xdg-open report.html  # Linux
```

## Test Types

### Repeatability Tests

Run the same workload multiple times to measure metric stability. Reports include:

- Time-series charts with run phase annotations
- CV% (Coefficient of Variation) cards for key metrics
- Per-run comparison bar charts
- Known artifacts documentation

**Example**: Run 5 identical pi-calculation jobs and measure power variance

```bash
python3 repeatability-test/run.py \
  --iterations 60,60,60,60,60 --workers 5 \
  --node worker-0 --output results.json
```

### Scaling Tests

Run workloads at different intensities (1-N workers) to fit power models. Reports include:

- Power decomposition (idle + active)
- Regression model fitting (5 candidate models)
- Kepler attribution vs regression comparison
- R², RMSE, and AICc model selection

**Example**: Run tests at 1, 2, 3, 4, 5 worker levels and fit power models

```bash
./repeatability-test/run-scaling.sh \
  --node worker-0 --workers "1,2,3,4,5"
```

## Prerequisites

### Cluster Requirements

- **OpenShift**: Bare-metal cluster (RAPL requires physical hardware)
- **RAPL Hardware**: Intel or AMD server CPUs with power capping support
- **User Workload Monitoring (UWM)**: Must be enabled to expose metrics to Thanos
- **Kepler**: Deployed and scraping metrics (see requirements below)
- **oc CLI**: Logged in with cluster-admin access

### Python Dependencies

```bash
pip install requests numpy
```

- **requests**: Query Thanos for metrics
- **numpy**: Fit power models (only needed for `model.py`)
- Python 3.9 or later

### Kepler Requirements

This test suite requires Kepler with the **zero-power fix for disappeared pods**.

**Why**: When test pods terminate, Prometheus staleness keeps the last non-zero power value for 5 minutes, making it appear pods are still consuming power. Kepler must emit `0W` with `state=running` for disappeared pods to work around this.

**Verify your Kepler has this fix**:

```bash
# Check if Kepler emits zero-power metrics for disappeared pods
oc exec -n kepler daemonset/kepler -- curl -s localhost:28282/metrics | \
  grep 'kepler_pod_cpu_watts.*state="running".*} 0$'
```

If you see metrics with value `0`, your Kepler has the fix. If not, upgrade to a version with this feature.

**Related Kepler changes**:

- `internal/exporter/prometheus/collector/power_collector.go` - emits 0W for disappeared pods
- `internal/monitor/pod.go` - zeros power on terminated pods
- `test/e2e-k8s/terminated_test.go` - e2e tests for this behavior

## Repository Structure

```
kepler-test-data/
├── README.md                    # This file
├── CLAUDE.md                    # Project instructions (AI assistant context)
├── .gitlab-ci.yml               # GitLab Pages deployment
├── repeatability-test/          # Test scripts and documentation
│   ├── README.md                # Detailed usage guide
│   ├── run.py                   # Main test runner (deploys pi-calc jobs)
│   ├── report.py                # HTML report generator (Chart.js, tabbed)
│   ├── model.py                 # Power model fitting (regression analysis)
│   ├── run-suite.sh             # Multi-config test orchestrator
│   └── run-scaling.sh           # Scaling test orchestrator
├── results-20260310-202239/     # Example: Multi-worker repeatability (5w/15w/30w)
├── results-20260324-repeatability/  # Example: Single-worker repeatability (5w)
└── results-scaling-20260318-191946/ # Example: Scaling test (1w-48w) + models
```

## Sample Reports

Live reports are available on GitLab Pages:

- [Repeatability Test (2026-03-24) — 5w](https://openshift-power-monitoring.pages.gitlab.cee.redhat.com/kepler-test-data/repeatability-20260324/)
- [Repeatability Test (2026-03-10) — 5w/15w/30w](https://openshift-power-monitoring.pages.gitlab.cee.redhat.com/kepler-test-data/repeatability-20260310/)
- [Scaling Test (2026-03-18) — 1w to 48w](https://openshift-power-monitoring.pages.gitlab.cee.redhat.com/kepler-test-data/scaling-20260318/)
- [Power Model Report (2026-03-18)](https://openshift-power-monitoring.pages.gitlab.cee.redhat.com/kepler-test-data/scaling-20260318/model-report.html)

## Documentation

See [repeatability-test/README.md](repeatability-test/README.md) for:

- Detailed script documentation (all command-line options)
- Workflow diagrams (how scripts work together)
- Output structure (JSON format, HTML sections)
- Setup prerequisites (UWM, RAPL verification)
- Known issues and troubleshooting
- Interpreting results (CV%, charts, power models)

## Verifying Your Setup

### 1. Check User Workload Monitoring

```bash
# Verify Thanos querier route exists
oc get route thanos-querier -n openshift-monitoring

# Should show a route like: thanos-querier-openshift-monitoring.apps.<cluster-domain>
```

If the route doesn't exist, enable UWM in your cluster.

### 2. Check RAPL Zones

```bash
# Exec into Kepler pod to check available RAPL zones
oc exec -n kepler daemonset/kepler -- \
  curl -s localhost:28282/metrics | grep 'kepler_node_cpu_watts' | head -10
```

You should see metrics with `path="aggregated-package"` or `path="package"` labels.

### 3. Check Kepler Metrics

```bash
# Query Thanos for Kepler node power metrics
TOKEN=$(oc whoami -t)
THANOS=$(oc get route thanos-querier -n openshift-monitoring -o jsonpath='{.spec.host}')

curl -s -k -H "Authorization: Bearer $TOKEN" \
  "https://$THANOS/api/v1/query?query=kepler_node_cpu_watts" | jq .
```

You should see power readings for your nodes.

## Contributing

Contributions are welcome! Please ensure:

- All Python/shell files have SPDX headers
- Code follows existing patterns (argparse for CLI, PromQL for queries)
- HTML reports remain self-contained (no external dependencies except Chart.js CDN)
- Markdown has blank lines around lists, code blocks, and headings

## License

Apache License 2.0 - See individual file headers for copyright details.

## Project Status

Active development. This tooling is used to validate Kepler power attribution accuracy and measurement stability on bare-metal OpenShift clusters.
