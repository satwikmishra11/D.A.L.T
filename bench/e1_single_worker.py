#!/usr/bin/env python3
"""E1: Single-worker ceiling under CONSTANT profile."""

from __future__ import annotations

import json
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

DURATION_S = 60
WARMUP_S = 10.0
REPEATS = 3
STEPS = [1000, 2000, 5000, 10000, 15000, 20000, 30000, 40000, 50000]


def main() -> None:
    out_dir = get_results_dir()

    # Ensure bench-target is at 0ms latency, 0% errors, and worker=1.
    requests.post(f"{TARGET_HOST_URL}/_config", json={"fixed_latency_ms": 0.0, "error_rate": 0.0}, timeout=5)
    compose_cmd(["up", "-d", "--scale", "worker=1", "--no-recreate", "worker"])
    time.sleep(6)

    client = DaltClient()
    client.login()
    client.wait_for_idle_workers(1)
    env = collect_environment()

    all_runs = []
    summary_rows = []
    knee_rps = None
    ceiling_rps = 0.0

    for target_rps in STEPS:
        step_runs = []
        for run_idx in range(1, REPEATS + 1):
            res = client.run_scenario_and_collect(
                name=f"E1-{target_rps}-r{run_idx}",
                target_url=TARGET_INTERNAL_URL,
                duration_seconds=DURATION_S,
                num_workers=1,
                load_profile={
                    "type": "CONSTANT",
                    "initialRps": target_rps,
                    "targetRps": target_rps,
                    "rampUpSeconds": 0,
                },
            )
            steady = analyze_steady_state(res["export"], warmup_s=WARMUP_S)
            lat = steady["latency_ms"]

            worker_stats = next(
                (v for k, v in res["docker_stats"].items() if "worker" in k),
                {},
            )
            row = {
                "target_rps": target_rps,
                "run": run_idx,
                "achieved_rps": steady["achieved_rps"],
                "achieved_pct_of_target": (steady["achieved_rps"] / target_rps * 100.0),
                "total_requests_steady": steady["total_requests"],
                "raw_total_requests": steady["raw_total_requests"],
                "target_total_requests": res["target_stats"]["total_requests"],
                "error_rate_pct": steady["error_rate_pct"],
                "p50_ms": lat.get("p50_ms", 0.0),
                "p95_ms": lat.get("p95_ms", 0.0),
                "p99_ms": lat.get("p99_ms", 0.0),
                "p999_ms": lat.get("p999_ms", 0.0),
                "max_ms": lat.get("max_ms", 0.0),
                "worker_cpu_pct_median": worker_stats.get("cpu_pct_median", 0.0),
                "worker_cpu_pct_max": worker_stats.get("cpu_pct_max", 0.0),
                "worker_mem_mib_max": worker_stats.get("mem_mib_max", 0.0),
                "steady_duration_s": steady["steady_duration_s"],
                "error_type_distribution": steady.get("error_type_distribution", {}),
                "status_code_distribution": steady.get("status_code_distribution", {}),
                "scenario_id": res["scenario_id"],
            }
            step_runs.append(row)
            all_runs.append(row)
            print(
                f"[E1] target={target_rps} run={run_idx}: achieved={row['achieved_rps']:.1f} "
                f"({row['achieved_pct_of_target']:.1f}%), p99={row['p99_ms']:.2f}ms, "
                f"p99.9={row['p999_ms']:.2f}ms, err={row['error_rate_pct']:.3f}%, "
                f"cpu={row['worker_cpu_pct_median']:.1f}%"
            )

        rps_agg = agg_stat([r["achieved_rps"] for r in step_runs])
        p50_agg = agg_stat([r["p50_ms"] for r in step_runs])
        p95_agg = agg_stat([r["p95_ms"] for r in step_runs])
        p99_agg = agg_stat([r["p99_ms"] for r in step_runs])
        p999_agg = agg_stat([r["p999_ms"] for r in step_runs])
        err_agg = agg_stat([r["error_rate_pct"] for r in step_runs])
        cpu_agg = agg_stat([r["worker_cpu_pct_median"] for r in step_runs])
        mem_agg = agg_stat([r["worker_mem_mib_max"] for r in step_runs])

        pct_of_target = rps_agg["median"] / target_rps * 100.0
        ceiling_rps = max(ceiling_rps, rps_agg["median"])

        summary_rows.append({
            "target_rps": target_rps,
            "achieved_rps_median": rps_agg["median"],
            "achieved_rps_min": rps_agg["min"],
            "achieved_rps_max": rps_agg["max"],
            "achieved_pct_of_target": pct_of_target,
            "p50_ms_median": p50_agg["median"],
            "p95_ms_median": p95_agg["median"],
            "p99_ms_median": p99_agg["median"],
            "p99_ms_min": p99_agg["min"],
            "p99_ms_max": p99_agg["max"],
            "p999_ms_median": p999_agg["median"],
            "error_rate_pct_median": err_agg["median"],
            "worker_cpu_pct_median": cpu_agg["median"],
            "worker_mem_mib_max_median": mem_agg["median"],
        })

        if pct_of_target < 95.0:
            knee_rps = target_rps
            print(f"[E1] Knee reached at target={target_rps} (achieved {pct_of_target:.2f}% < 95%). Stopping step-up.")
            break

    # Highest passing step achieving >= 95% of target:
    passing_steps = [r for r in summary_rows if r["achieved_pct_of_target"] >= 95.0]
    sustained_ceiling = passing_steps[-1]["achieved_rps_median"] if passing_steps else summary_rows[0]["achieved_rps_median"]

    write_json(out_dir / "e1_single_worker.json", {
        "environment": env,
        "knee_target_rps": knee_rps,
        "max_achieved_rps_median": ceiling_rps,
        "sustained_ceiling_rps_median": sustained_ceiling,
        "summary": summary_rows,
        "runs": all_runs,
    })
    write_csv(out_dir / "e1_single_worker.csv", summary_rows)
    write_csv(out_dir / "e1_single_worker_runs.csv", all_runs)
    print(f"[E1] Done. Sustained (>=95%) ceiling: {sustained_ceiling:.1f} RPS, Peak achieved median: {ceiling_rps:.1f} RPS")


if __name__ == "__main__":
    main()
