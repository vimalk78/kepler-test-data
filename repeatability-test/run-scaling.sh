#!/bin/bash
# SPDX-FileCopyrightText: 2025 The Kepler Authors
# SPDX-License-Identifier: Apache-2.0
#
# Run a scaling test: one run per worker level, then generate a scaling report.
# Supports multiple pi-digits values for cross-workload comparison.
#
# Usage:
#   ./run-scaling.sh --node <node-name> --workers "1,2,3,4,5"
#   ./run-scaling.sh --node <node-name> --workers "1,2,3" --pi-digits "5000,10000,20000"
#
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
NODE=""
WORKERS="1,2,3,4,5"
ITERATIONS=60
PI_DIGITS=10000
STABILIZE=30
COOLDOWN=30
OUTPUT_DIR=""

# Format pi-digits into a short directory name (e.g., 10000 -> pi-10k)
format_pi_dir() {
    local d=$1
    if [ $((d % 1000)) -eq 0 ]; then
        echo "pi-$((d / 1000))k"
    else
        echo "pi-${d}"
    fi
}

usage() {
    echo "Usage: $0 --node NODE [options]"
    echo ""
    echo "Options:"
    echo "  --node NODE           Target node (required)"
    echo "  --workers LIST        Comma-separated worker counts (default: 1,2,3,4,5)"
    echo "  --iterations N        Iterations per level (default: 60)"
    echo "  --pi-digits LIST      Pi precision, comma-separated for multi-config (default: 10000)"
    echo "  --stabilize SECS      Wait before 'during' snapshot (default: 30)"
    echo "  --cooldown SECS       Cooldown between runs (default: 30)"
    echo "  --output-dir DIR      Output directory (default: results-scaling-YYYYMMDD-HHMMSS)"
    exit 1
}

while [ $# -gt 0 ]; do
    case "$1" in
        --node)        NODE="$2"; shift 2 ;;
        --workers)     WORKERS="$2"; shift 2 ;;
        --iterations)  ITERATIONS="$2"; shift 2 ;;
        --pi-digits)   PI_DIGITS="$2"; shift 2 ;;
        --stabilize)   STABILIZE="$2"; shift 2 ;;
        --cooldown)    COOLDOWN="$2"; shift 2 ;;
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
    OUTPUT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)/results-scaling-$(date +%Y%m%d-%H%M%S)"
fi
mkdir -p "$OUTPUT_DIR"

# Split lists into arrays
IFS=',' read -ra WORKER_LIST <<< "$WORKERS"
IFS=',' read -ra PI_DIGITS_LIST <<< "$PI_DIGITS"

echo "=== Scaling Test ==="
echo "Node:       $NODE"
echo "Workers:    ${WORKERS}"
echo "Iterations: $ITERATIONS per level"
echo "Pi digits:  $PI_DIGITS"
echo "Stabilize:  ${STABILIZE}s"
echo "Cooldown:   ${COOLDOWN}s"
echo "Output:     $OUTPUT_DIR/"
echo ""

for DIGITS in "${PI_DIGITS_LIST[@]}"; do
    # Multi-config: create subdirectory per pi-digits value
    if [ ${#PI_DIGITS_LIST[@]} -gt 1 ]; then
        SUBDIR=$(format_pi_dir "$DIGITS")
        RUN_DIR="${OUTPUT_DIR}/${SUBDIR}"
        mkdir -p "$RUN_DIR"
        echo "============================================"
        echo "  Config: ${DIGITS} digits (${SUBDIR})"
        echo "============================================"
        echo ""
    else
        RUN_DIR="$OUTPUT_DIR"
    fi

    for N in "${WORKER_LIST[@]}"; do
        RESULT_FILE="${RUN_DIR}/${N}w.json"

        echo "--------------------------------------------"
        echo "  Level: ${N} worker(s), pi-digits=${DIGITS}"
        echo "  Output: ${RESULT_FILE}"
        echo "--------------------------------------------"
        echo ""

        python3 "${SCRIPT_DIR}/run.py" \
            --iterations "$ITERATIONS" \
            --pi-digits "$DIGITS" \
            --stabilize "$STABILIZE" \
            --cooldown "$COOLDOWN" \
            --workers "$N" \
            --node "$NODE" \
            --output "$RESULT_FILE"

        echo ""
    done
done

# Generate scaling report
REPORT_FILE="${OUTPUT_DIR}/report.html"
echo "============================================"
echo "  Generating scaling report"
echo "============================================"
python3 "${SCRIPT_DIR}/report-scaling.py" "$OUTPUT_DIR" -o "$REPORT_FILE"

echo ""
echo "=== Scaling Test Complete ==="
echo "Results: ${OUTPUT_DIR}/"
ls -lh "${OUTPUT_DIR}/"
echo ""
echo "Report:  ${REPORT_FILE}"
