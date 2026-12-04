#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

export MONGO_HOST_PORT="${MONGO_HOST_PORT:-27018}"
TS="$(date +%Y%m%d_%H%M%S)"
export BENCH_RESULTS_DIR="${BENCH_RESULTS_DIR:-$ROOT_DIR/bench/results/$TS}"
mkdir -p "$BENCH_RESULTS_DIR"

echo "=== D.A.L.T Reproducible Benchmark Suite ==="
echo "Results dir: $BENCH_RESULTS_DIR"

echo "[0/4] Building helper tools..."
(cd bench/tools/hdr-merge && cargo build --release)
(cd bench/tools/adm-probe && go build -o adm_probe .)
docker build -t dalt-oha-runner bench/tools/oha-runner

echo "[1/4] Building & starting D.A.L.T stack..."
docker compose up -d --build --scale worker=1 mongodb redis admission controller worker bench-target
sleep 15

echo "[2/4] Phase 1: Controlled target ceiling baseline..."
python3 bench/phase1_baseline.py

echo "[3/4] Phase 2: Running E1..E8..."
python3 bench/e1_single_worker.py
python3 bench/e2_scaling.py
python3 bench/e3_accuracy.py
python3 bench/e4_profiles.py
python3 bench/e5_control_plane.py
python3 bench/e6_admission.py
python3 bench/e7_failures.py
python3 bench/e8_soak.py

echo "[4/4] Generating charts..."
python3 bench/generate_charts.py

echo "=== Suite complete! Results in $BENCH_RESULTS_DIR ==="
