#!/bin/bash
# SPDX-FileCopyrightText: 2025 The Kepler Authors
# SPDX-License-Identifier: Apache-2.0
#
# Run repeatability tests at various intensity levels and generate a combined report.
#
# Usage:
#   ./run-suite.sh --node <node-name> [--pi-digits 5000] [--stabilize 30]
#
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
NODE=""
PI_DIGITS=10000
STABILIZE=30
COOLDOWN=30
WORKERS=1
OUTPUT_DIR=""

# Test configurations: "label|iterations[|workers]"
# Override with --tests "light|500,500,500|5 heavy|500,500,500|30"
# At 10000 digits: ~3.5s/iter in-cluster. 60 iters ≈ 3.5min/run.
TESTS="pi-10k_x60|60,60,60,60,60 pi-10k_x63|63,63,63,63,63 pi-10k_x66|66,66,66,66,66"

usage() {
    echo "Usage: $0 --node NODE [options]"
    echo ""
    echo "Options:"
    echo "  --node NODE           Target node (required)"
    echo "  --pi-digits N         Pi precision per calculation (default: 10000)"
    echo "  --stabilize SECS      Wait before 'during' snapshot (default: 30)"
    echo "  --cooldown SECS       Cooldown between runs (default: 30)"
    echo "  --workers N           Default parallel pods per run (default: 1)"
    echo "  --tests 'l|i[|w] ..'  Space-separated 'label|iterations[|workers]' entries"
    echo "                        Per-test workers override --workers default"
    echo "  --output-dir DIR      Output directory (default: results-YYYYMMDD-HHMMSS)"
    exit 1
}

while [ $# -gt 0 ]; do
    case "$1" in
        --node)        NODE="$2"; shift 2 ;;
        --pi-digits)   PI_DIGITS="$2"; shift 2 ;;
        --stabilize)   STABILIZE="$2"; shift 2 ;;
        --cooldown)    COOLDOWN="$2"; shift 2 ;;
        --workers)     WORKERS="$2"; shift 2 ;;
        --tests)       TESTS="$2"; shift 2 ;;
        --output-dir)  OUTPUT_DIR="$2"; shift 2 ;;
        -h|--help)     usage ;;
        *)             echo "Unknown option: $1"; usage ;;
    esac
done

if [ -z "$NODE" ]; then
    echo "ERROR: --node is required"
    echo ""
    echo "Available worker nodes:"
    oc get nodes -l node-role.kubernetes.io/worker= \
        -o custom-columns=NAME:.metadata.name,CPU:.status.capacity.cpu --no-headers
    exit 1
fi

if [ -z "$OUTPUT_DIR" ]; then
    OUTPUT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)/results-$(date +%Y%m%d-%H%M%S)"
fi
mkdir -p "$OUTPUT_DIR"

echo "=== Repeatability Test Suite ==="
echo "Node:       $NODE"
echo "Pi digits:  $PI_DIGITS"
echo "Workers:    $WORKERS (default)"
echo "Stabilize:  ${STABILIZE}s"
echo "Cooldown:   ${COOLDOWN}s"
echo "Output:     $OUTPUT_DIR/"
echo ""

# Run each test configuration
TEST_ARGS=""
for ENTRY in $TESTS; do
    # Parse "label|iterations" or "label|iterations|workers"
    LABEL="$(echo "$ENTRY" | cut -d'|' -f1)"
    ITERATIONS="$(echo "$ENTRY" | cut -d'|' -f2)"
    TEST_WORKERS="$(echo "$ENTRY" | cut -d'|' -f3 -s)"
    TEST_WORKERS="${TEST_WORKERS:-$WORKERS}"
    RESULT_FILE="${OUTPUT_DIR}/${LABEL}.json"

    echo "============================================"
    echo "  Running: ${LABEL} (workers: ${TEST_WORKERS}, iterations: ${ITERATIONS})"
    echo "  Output:  ${RESULT_FILE}"
    echo "============================================"
    echo ""

    python3 "${SCRIPT_DIR}/run.py" \
        --iterations "$ITERATIONS" \
        --pi-digits "$PI_DIGITS" \
        --stabilize "$STABILIZE" \
        --cooldown "$COOLDOWN" \
        --workers "$TEST_WORKERS" \
        --node "$NODE" \
        --output "$RESULT_FILE"

    echo ""

    TEST_ARGS="${TEST_ARGS} --test '${LABEL}' '${RESULT_FILE}'"
done

# Generate combined report
REPORT_FILE="${OUTPUT_DIR}/report.html"
echo "============================================"
echo "  Generating combined report"
echo "============================================"
eval python3 "${SCRIPT_DIR}/report.py" -o "$REPORT_FILE" $TEST_ARGS

echo ""
echo "=== Suite Complete ==="
echo "Results: ${OUTPUT_DIR}/"
ls -lh "${OUTPUT_DIR}/"
echo ""
echo "Report:  ${REPORT_FILE}"
