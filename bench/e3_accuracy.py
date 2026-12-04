#!/usr/bin/env python3
"""E3: Accuracy cross-check with 50 ms injected target latency vs oha."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (
    DaltClient,
    TARGET_HOST_URL,
    TARGET_INTERNAL_URL,
    agg_stat,
    analyze_steady_state,
    collect_environment,
    compose_cmd,
    get_results_dir,
    write_csv,
    write_json,
)
import requests

TARGET_RPS = 2000
INJECTED_LATENCY_MS = 50.0
DURATION_S = 60
WARMUP_S = 10.0
REPEATS = 3


def run_oha_rate(target_rps: int, connections: int, duration_s: int) -> dict:
    cmd = [
        "docker", "run", "--rm",
        "--network", "dalt_loadtest-network",
        "--cpuset-cpus", "8-11",
        "dalt-oha-runner",
        "-z", f"{duration_s}s",
        "-c", str(connections),
        "-q", str(target_rps),
        "--latency-correction",
        "--no-tui",
        "--output-format", "json",
        "http://bench-target:8090/",
    ]
    proc = subprocess.run(cmd, text=True, capture_output=True, check=True, timeout=duration_s + 60)
    return json.loads(proc.stdout)


def main() -> None:
    out_dir = get_results_dir()

    # Configure target via TARGET_LATENCY_MS env var recreate on bench-target.
    import os, subprocess as _sp
    compose_cmd(["up", "-d", "--scale", "worker=1", "--no-recreate", "worker"])
    _env50 = os.environ.copy() | {"TARGET_LATENCY_MS": str(int(INJECTED_LATENCY_MS)), "TARGET_ERROR_RATE": "0", "MONGO_HOST_PORT": os.environ.get("MONGO_HOST_PORT", "27018")}
    _sp.run(["docker", "compose", "up", "-d", "--force-recreate", "--no-deps", "bench-target"], cwd=str(Path(__file__).resolve().parent.parent), env=_env50, check=True)
    time.sleep(3)
    tstats = requests.get(f"{TARGET_HOST_URL}/_stats", timeout=5).json()
    print(f"[E3] bench-target stats/config: {tstats}")

    client = DaltClient()
    client.login()
    client.wait_for_idle_workers(1)
    env = collect_environment()

    dalt_runs = []
    oha_runs = []

    for run_idx in range(1, REPEATS + 1):
        res = client.run_scenario_and_collect(
            name=f"E3-dalt-50ms-r{run_idx}",
            target_url=TARGET_INTERNAL_URL,
            duration_seconds=DURATION_S,
            num_workers=1,
            load_profile={
                "type": "CONSTANT",
                "initialRps": TARGET_RPS,
                "targetRps": TARGET_RPS,
                "rampUpSeconds": 0,
            },
        )
        steady = analyze_steady_state(res["export"], warmup_s=WARMUP_S)
        lat = steady["latency_ms"]
        row = {
            "tool": "dalt",
            "run": run_idx,
            "target_rps": TARGET_RPS,
            "achieved_rps": steady["achieved_rps"],
            "error_rate_pct": steady["error_rate_pct"],
            "p50_ms": lat.get("p50_ms", 0.0),
            "p90_ms": lat.get("p90_ms", 0.0),
            "p95_ms": lat.get("p95_ms", 0.0),
            "p99_ms": lat.get("p99_ms", 0.0),
            "p999_ms": lat.get("p999_ms", 0.0),
            "mean_ms": lat.get("mean_ms", 0.0),
            "max_ms": lat.get("max_ms", 0.0),
        }
        dalt_runs.append(row)
        print(f"[E3] D.A.L.T run={run_idx}: rps={row['achieved_rps']:.1f}, p50={row['p50_ms']:.2f}ms, p95={row['p95_ms']:.2f}ms, p99={row['p99_ms']:.2f}ms, p99.9={row['p999_ms']:.2f}ms")

    # Run oha baseline on the same 50ms target (10s warm-up + 50s measured per run).
    oha_conns = 250
    for run_idx in range(1, REPEATS + 1):
        _warm = run_oha_rate(TARGET_RPS, oha_conns, 10)
        measured = run_oha_rate(TARGET_RPS, oha_conns, 50)
        s = measured["summary"]
        lp = measured["latencyPercentiles"]
        row = {
            "tool": "oha",
            "run": run_idx,
            "target_rps": TARGET_RPS,
            "achieved_rps": s["requestsPerSec"],
            "error_rate_pct": (1.0 - s["successRate"]) * 100.0,
            "p50_ms": lp["p50"] * 1000.0,
            "p90_ms": lp["p90"] * 1000.0,
            "p95_ms": lp["p95"] * 1000.0,
            "p99_ms": lp["p99"] * 1000.0,
            "p999_ms": lp.get("p99.9", lp["p99"]) * 1000.0,
            "mean_ms": s["average"] * 1000.0,
            "max_ms": s["slowest"] * 1000.0,
        }
        oha_runs.append(row)
        print(f"[E3] oha    run={run_idx}: rps={row['achieved_rps']:.1f}, p50={row['p50_ms']:.2f}ms, p95={row['p95_ms']:.2f}ms, p99={row['p99_ms']:.2f}ms, p99.9={row['p999_ms']:.2f}ms")
        time.sleep(2)

    # Restore target latency to 0ms via env var recreate.
    _env0 = os.environ.copy() | {"TARGET_LATENCY_MS": "0", "TARGET_ERROR_RATE": "0", "MONGO_HOST_PORT": os.environ.get("MONGO_HOST_PORT", "27018")}
    _sp.run(["docker", "compose", "up", "-d", "--force-recreate", "--no-deps", "bench-target"], cwd=str(Path(__file__).resolve().parent.parent), env=_env0, check=True)
    time.sleep(2)

    metrics_keys = ["achieved_rps", "p50_ms", "p90_ms", "p95_ms", "p99_ms", "p999_ms", "mean_ms", "error_rate_pct"]
    comparison = []
    for k in metrics_keys:
        d_agg = agg_stat([r[k] for r in dalt_runs])
        o_agg = agg_stat([r[k] for r in oha_runs])
        dev_pct = ((d_agg["median"] - o_agg["median"]) / o_agg["median"] * 100.0) if o_agg["median"] != 0 else 0.0
        comparison.append({
            "metric": k,
            "dalt_median": d_agg["median"],
            "dalt_min": d_agg["min"],
            "dalt_max": d_agg["max"],
            "oha_median": o_agg["median"],
            "oha_min": o_agg["min"],
            "oha_max": o_agg["max"],
            "deviation_pct": dev_pct,
        })

    write_json(out_dir / "e3_accuracy.json", {
        "environment": env,
        "injected_latency_ms": INJECTED_LATENCY_MS,
        "target_rps": TARGET_RPS,
        "comparison": comparison,
        "dalt_runs": dalt_runs,
        "oha_runs": oha_runs,
    })
    write_csv(out_dir / "e3_accuracy.csv", comparison)
    write_csv(out_dir / "e3_accuracy_runs.csv", dalt_runs + oha_runs)
    print("[E3] Done.")


if __name__ == "__main__":
    main()
