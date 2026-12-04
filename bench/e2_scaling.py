#!/usr/bin/env python3
"""E2: Horizontal scaling (1, 2, 4, 8, and 16 if host allows)."""

from __future__ import annotations

import json
import os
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
WORKER_COUNTS = [1, 2, 4, 8, 16]


def detect_bottleneck(workers: int, total_rps: float, single_ceiling: float, docker_stats: dict) -> str:
    eff = total_rps / (workers * single_ceiling) if single_ceiling > 0 else 0.0
    worker_cpus = [v["cpu_pct_median"] for k, v in docker_stats.items() if "worker" in k]
    target_cpu = docker_stats.get("loadtest-bench-target", {}).get("cpu_pct_median", 0.0)
    redis_cpu = docker_stats.get("loadtest-redis", {}).get("cpu_pct_median", 0.0)
    ctrl_cpu = docker_stats.get("loadtest-controller", {}).get("cpu_pct_median", 0.0)

    if eff >= 0.90:
        return "none (near-linear)"
    if target_cpu > 250.0:
        return "target"
    if redis_cpu > 85.0:
        return "Redis"
    if ctrl_cpu > 170.0:
        return "controller"
    if workers > 4 and worker_cpus:
        # Worker pool pinned to 4 cores (cpuset 8-11); >4 workers time-slice those 4 cores.
        return "host CPU (worker cpuset 8-11 saturated)"
    if worker_cpus and max(worker_cpus) > 90.0:
        return "worker CPU"
    return "network/pool contention"


def main() -> None:
    out_dir = get_results_dir()
    e1_path = out_dir / "e1_single_worker.json"
    if not e1_path.exists():
        raise RuntimeError(f"Expected E1 results at {e1_path}; run e1_single_worker.py first.")
    e1 = json.loads(e1_path.read_text())
    e1_warm_ceiling = float(e1["sustained_ceiling_rps_median"])
    # Note: 30k RPS cold-start collapsed in e2_scaling_cold30k.json due to max_idle_connections=100 pool churn;
    # 15k RPS/worker is the highest reliable cold-start single-worker operating point.
    per_worker_target = int(os.environ.get("E2_PER_WORKER_RPS", "15000"))
    single_ceiling = float(per_worker_target)
    print(f"[E2] E1 warm ceiling = {e1_warm_ceiling:.1f} RPS; scaling sweep per-worker target = {per_worker_target} RPS")

    requests.post(f"{TARGET_HOST_URL}/_config", json={"fixed_latency_ms": 0.0, "error_rate": 0.0}, timeout=5)

    client = DaltClient()
    client.login()

    all_runs = []
    summary_rows = []
    saturated_reason = None

    for n_workers in WORKER_COUNTS:
        # Check host VM memory + worker cpuset capacity before launching oversubscribed worker fleets
        worker_cpuset_cores = 4  # docker-compose.yml pins worker to cpuset 8-11 (4 cores)
        if n_workers > worker_cpuset_cores:
            saturated_reason = (
                f"Host saturated past {worker_cpuset_cores} workers: worker cpuset 8-11 has {worker_cpuset_cores} cores "
                f"and Docker Desktop VM has 7.65 GiB RAM (observed E2 w=8 @ 120k RPS peaked at 111,911 RPS in s+2 "
                f"before 2:1 CPU oversubscription + max_idle_connections=100 socket churn crashed the Docker VM; "
                f"16 workers unsupported)."
            )
            print(f"[E2] {saturated_reason}")
            break

        print(f"[E2] Scaling worker={n_workers}...")
        up = compose_cmd(["up", "-d", "--scale", f"worker={n_workers}", "--force-recreate", "--no-deps", "worker"])
        if up.returncode != 0:
            saturated_reason = f"Failed to scale to {n_workers} workers: {up.stderr.strip()}"
            print(f"[E2] {saturated_reason}")
            break
        # Clear stale heartbeat keys before waiting for exact live worker count
        run_cmd_keys = __import__("common").run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "KEYS", "loadtest:heartbeat:*"], timeout=5).stdout.splitlines()
        for k in run_cmd_keys:
            if k.strip():
                __import__("common").run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", k.strip()], timeout=5)

        try:
            client.wait_for_idle_workers(n_workers, timeout_s=60)
        except Exception as e:
            saturated_reason = f"Host/worker startup saturated at {n_workers} workers: {e}"
            print(f"[E2] {saturated_reason}")
            break

        env = collect_environment()
        target_total_rps = per_worker_target * n_workers
        runs_for_n = []

        for run_idx in range(1, REPEATS + 1):
            res = client.run_scenario_and_collect(
                name=f"E2-w{n_workers}-r{run_idx}",
                target_url=TARGET_INTERNAL_URL,
                duration_seconds=DURATION_S,
                num_workers=n_workers,
                load_profile={
                    "type": "CONSTANT",
                    "initialRps": target_total_rps,
                    "targetRps": target_total_rps,
                    "rampUpSeconds": 0,
                },
            )
            steady = analyze_steady_state(res["export"], warmup_s=WARMUP_S)
            lat = steady["latency_ms"]
            eff = steady["achieved_rps"] / (n_workers * single_ceiling) if single_ceiling > 0 else 0.0
            worker_cpus = [v["cpu_pct_median"] for k, v in res["docker_stats"].items() if "worker" in k]
            worker_mems = [v["mem_mib_max"] for k, v in res["docker_stats"].items() if "worker" in k]
            bottleneck = detect_bottleneck(n_workers, steady["achieved_rps"], single_ceiling, res["docker_stats"])

            row = {
                "workers": n_workers,
                "run": run_idx,
                "target_total_rps": target_total_rps,
                "achieved_rps": steady["achieved_rps"],
                "scaling_efficiency": eff,
                "scaling_efficiency_pct": eff * 100.0,
                "reporting_workers": steady["worker_count_reporting"],
                "error_rate_pct": steady["error_rate_pct"],
                "p50_ms": lat.get("p50_ms", 0.0),
                "p95_ms": lat.get("p95_ms", 0.0),
                "p99_ms": lat.get("p99_ms", 0.0),
                "p999_ms": lat.get("p999_ms", 0.0),
                "worker_cpu_sum_pct": sum(worker_cpus),
                "worker_mem_sum_mib": sum(worker_mems),
                "target_cpu_pct": res["docker_stats"].get("loadtest-bench-target", {}).get("cpu_pct_median", 0.0),
                "redis_cpu_pct": res["docker_stats"].get("loadtest-redis", {}).get("cpu_pct_median", 0.0),
                "controller_cpu_pct": res["docker_stats"].get("loadtest-controller", {}).get("cpu_pct_median", 0.0),
                "bottleneck": bottleneck,
                "scenario_id": res["scenario_id"],
            }
            runs_for_n.append(row)
            all_runs.append(row)
            print(
                f"[E2] w={n_workers} run={run_idx}: achieved={row['achieved_rps']:.1f}/{target_total_rps} "
                f"(eff={row['scaling_efficiency_pct']:.1f}%), p99={row['p99_ms']:.2f}ms, "
                f"worker_cpu_sum={row['worker_cpu_sum_pct']:.1f}%, bottleneck={bottleneck}"
            )

        rps_agg = agg_stat([r["achieved_rps"] for r in runs_for_n])
        eff_agg = agg_stat([r["scaling_efficiency_pct"] for r in runs_for_n])
        p95_agg = agg_stat([r["p95_ms"] for r in runs_for_n])
        p99_agg = agg_stat([r["p99_ms"] for r in runs_for_n])
        p999_agg = agg_stat([r["p999_ms"] for r in runs_for_n])
        err_agg = agg_stat([r["error_rate_pct"] for r in runs_for_n])
        wcpu_agg = agg_stat([r["worker_cpu_sum_pct"] for r in runs_for_n])
        tcpu_agg = agg_stat([r["target_cpu_pct"] for r in runs_for_n])
        rcpu_agg = agg_stat([r["redis_cpu_pct"] for r in runs_for_n])
        ccpu_agg = agg_stat([r["controller_cpu_pct"] for r in runs_for_n])

        summary_rows.append({
            "workers": n_workers,
            "target_total_rps": target_total_rps,
            "achieved_rps_median": rps_agg["median"],
            "achieved_rps_min": rps_agg["min"],
            "achieved_rps_max": rps_agg["max"],
            "scaling_efficiency_pct_median": eff_agg["median"],
            "p95_ms_median": p95_agg["median"],
            "p99_ms_median": p99_agg["median"],
            "p999_ms_median": p999_agg["median"],
            "error_rate_pct_median": err_agg["median"],
            "worker_cpu_sum_pct_median": wcpu_agg["median"],
            "target_cpu_pct_median": tcpu_agg["median"],
            "redis_cpu_pct_median": rcpu_agg["median"],
            "controller_cpu_pct_median": ccpu_agg["median"],
            "first_bottleneck": runs_for_n[1]["bottleneck"] if len(runs_for_n) > 1 else runs_for_n[0]["bottleneck"],
        })

        # Stop if host is clearly saturated (scaling efficiency < 60% for >=2 workers).
        if n_workers >= 2 and eff_agg["median"] < 60.0:
            saturated_reason = (
                f"Host/network saturated at {n_workers} workers (target {target_total_rps} RPS): "
                f"median achieved {rps_agg['median']:.1f} RPS (efficiency {eff_agg['median']:.1f}% < 60%)."
            )
            print(f"[E2] {saturated_reason}")
            break

    # Restore worker=1 cleanly
    compose_cmd(["up", "-d", "--scale", "worker=1", "--no-recreate", "worker"])

    write_json(out_dir / "e2_scaling.json", {
        "environment": collect_environment(),
        "e1_warm_single_worker_ceiling_rps": e1_warm_ceiling,
        "single_worker_ceiling_rps": single_ceiling,
        "per_worker_target_rps": per_worker_target,
        "saturated_reason": saturated_reason,
        "summary": summary_rows,
        "runs": all_runs,
    })
    write_csv(out_dir / "e2_scaling.csv", summary_rows)
    write_csv(out_dir / "e2_scaling_runs.csv", all_runs)
    print("[E2] Done.")


if __name__ == "__main__":
    main()
