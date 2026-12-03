#!/usr/bin/env python3
"""Phase 1: Measure controlled target (bench-target) ceiling using oha inside loadtest-network."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (
    DockerStatsSampler,
    TARGET_HOST_URL,
    agg_stat,
    collect_environment,
    get_results_dir,
    write_csv,
    write_json,
)
import requests


def run_oha(connections: int, duration_s: int) -> dict:
    cmd = [
        "docker", "run", "--rm",
        "--network", "dalt_loadtest-network",
        "--cpuset-cpus", "8-11",
        "dalt-oha-runner",
        "-z", f"{duration_s}s",
        "-c", str(connections),
        "--no-tui",
        "--output-format", "json",
        "http://bench-target:8090/",
    ]
    proc = subprocess.run(cmd, text=True, capture_output=True, check=True, timeout=duration_s + 60)
    return json.loads(proc.stdout)


def main() -> None:
    out_dir = get_results_dir()
    env = collect_environment()

    # Ensure target is configured with 0ms latency and 0 error rate.
    requests.post(f"{TARGET_HOST_URL}/_config", json={"fixed_latency_ms": 0.0, "error_rate": 0.0}, timeout=5)

    configs = [200, 400]
    all_runs = []
    summary_rows = []

    for conns in configs:
        runs_for_c = []
        for run_idx in range(1, 4):
            # 10s warm-up (discarded) followed immediately by 50s measured window (total 60s per run).
            _warmup = run_oha(conns, 10)
            requests.post(f"{TARGET_HOST_URL}/_stats", timeout=5)
            sampler = DockerStatsSampler(["loadtest-bench-target"], interval_s=2.0)
            sampler.start()
            measured = run_oha(conns, 50)
            docker_stats = sampler.stop()
            tstats = requests.get(f"{TARGET_HOST_URL}/_stats", timeout=5).json()

            s = measured["summary"]
            lp = measured["latencyPercentiles"]
            row = {
                "connections": conns,
                "run": run_idx,
                "warmup_s": 10,
                "measured_s": 50,
                "achieved_rps": s["requestsPerSec"],
                "success_rate": s["successRate"],
                "total_requests": tstats["total_requests"],
                "p50_ms": lp["p50"] * 1000.0,
                "p90_ms": lp["p90"] * 1000.0,
                "p95_ms": lp["p95"] * 1000.0,
                "p99_ms": lp["p99"] * 1000.0,
                "p999_ms": lp.get("p99.9", lp["p99"]) * 1000.0,
                "target_cpu_pct_median": docker_stats.get("loadtest-bench-target", {}).get("cpu_pct_median", 0.0),
                "target_mem_mib_max": docker_stats.get("loadtest-bench-target", {}).get("mem_mib_max", 0.0),
                "raw_oha": measured,
            }
            runs_for_c.append(row)
            all_runs.append({k: v for k, v in row.items() if k != "raw_oha"})
            print(f"[Phase1] c={conns} run={run_idx}: rps={row['achieved_rps']:.1f}, p99={row['p99_ms']:.3f}ms, err={(1-row['success_rate'])*100:.3f}%")
            time.sleep(2)

        rps_agg = agg_stat([r["achieved_rps"] for r in runs_for_c])
        p50_agg = agg_stat([r["p50_ms"] for r in runs_for_c])
        p95_agg = agg_stat([r["p95_ms"] for r in runs_for_c])
        p99_agg = agg_stat([r["p99_ms"] for r in runs_for_c])
        p999_agg = agg_stat([r["p999_ms"] for r in runs_for_c])
        cpu_agg = agg_stat([r["target_cpu_pct_median"] for r in runs_for_c])

        summary_rows.append({
            "connections": conns,
            "rps_median": rps_agg["median"],
            "rps_min": rps_agg["min"],
            "rps_max": rps_agg["max"],
            "p50_ms_median": p50_agg["median"],
            "p95_ms_median": p95_agg["median"],
            "p99_ms_median": p99_agg["median"],
            "p99_ms_min": p99_agg["min"],
            "p99_ms_max": p99_agg["max"],
            "p999_ms_median": p999_agg["median"],
            "target_cpu_pct_median": cpu_agg["median"],
        })

    write_json(out_dir / "phase1_baseline.json", {
        "environment": env,
        "summary": summary_rows,
        "runs": all_runs,
    })
    write_csv(out_dir / "phase1_baseline.csv", summary_rows)
    write_csv(out_dir / "phase1_baseline_runs.csv", all_runs)
    print(f"[Phase1] Saved results to {out_dir}")


if __name__ == "__main__":
    main()
