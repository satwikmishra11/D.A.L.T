#!/usr/bin/env python3
"""E7: Failure behavior (worker kill, Redis restart, controller restart)."""

from __future__ import annotations

import json
import sys
import threading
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
    run_cmd,
    write_csv,
    write_json,
)
import requests

DURATION_S = 60
REPEATS = 3
TARGET_RPS = 2000


def test_kill_worker(client: DaltClient) -> list:
    runs = []
    for run_idx in range(1, REPEATS + 1):
        compose_cmd(["up", "-d", "--scale", "worker=2", "--no-recreate", "worker"])
        client.wait_for_idle_workers(2, timeout_s=45)
        run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "loadtest:tasks", "loadtest:results"], timeout=10)
        # Clear stale heartbeat keys so only 2 active workers appear
        hb_keys = run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "KEYS", "loadtest:heartbeat:*"], timeout=5).stdout.splitlines()
        for k in hb_keys:
            if k.strip():
                run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", k.strip()], timeout=5)
        client.wait_for_idle_workers(2, timeout_s=20)
        requests.post(f"{TARGET_HOST_URL}/_stats", timeout=5)

        scen = client.create_scenario(
            name=f"E7-kill-worker-r{run_idx}",
            target_url=TARGET_INTERNAL_URL,
            duration_seconds=DURATION_S,
            num_workers=2,
            load_profile={"type": "CONSTANT", "initialRps": TARGET_RPS, "targetRps": TARGET_RPS, "rampUpSeconds": 0},
        )
        sid = scen["id"]
        exec_id = client.start_scenario(sid)
        t_start = time.time()

        time.sleep(25.0)
        # Pick one worker container name dynamically
        wnames = [w.strip() for w in run_cmd(["docker", "compose", "ps", "--format", "{{.Name}}", "worker"], timeout=5).stdout.splitlines() if w.strip()]
        victim = sorted(wnames)[-1]
        t_kill = time.time()
        run_cmd(["docker", "kill", victim], timeout=10)

        # Observe worker detection via /api/v1/workers/status
        t_detected = None
        deadline = t_start + DURATION_S + 75.0  # up to 60s heartbeat TTL!
        while time.time() < deadline:
            try:
                ws = client.get_workers()
                if len(ws) < 2 and t_detected is None:
                    t_detected = time.time()
                cur = client.get_scenario(sid)
                if cur.get("status") in ("COMPLETED", "CANCELLED") and t_detected is not None:
                    break
                if cur.get("status") in ("COMPLETED", "CANCELLED") and time.time() > t_kill + 65.0:
                    break
            except Exception:
                pass
            time.sleep(1.0)

        exp = client.export_json(sid)
        tstats = requests.get(f"{TARGET_HOST_URL}/_stats", timeout=5).json()
        steady = analyze_steady_state(exp, warmup_s=0.0)
        per_sec = steady["per_second"]
        before_rps = [b["requests"] for b in per_sec if 10 <= b["second"] < 24]
        after_rps = [b["requests"] for b in per_sec if 28 <= b["second"] < 58]

        row = {
            "failure": "kill_worker",
            "run": run_idx,
            "detection_time_s": (t_detected - t_kill) if t_detected else None,
            "target_total_requests": tstats["total_requests"],
            "controller_recorded_requests": steady["raw_total_requests"],
            "lost_samples": max(0, tstats["total_requests"] - steady["raw_total_requests"]),
            "rps_before_kill_median": sorted(before_rps)[len(before_rps) // 2] if before_rps else 0,
            "rps_after_kill_median": sorted(after_rps)[len(after_rps) // 2] if after_rps else 0,
        }
        runs.append(row)
        print(f"[E7a kill_worker] run={run_idx}: detect={row['detection_time_s']}s, lost={row['lost_samples']}, before={row['rps_before_kill_median']} -> after={row['rps_after_kill_median']}")
    return runs


def test_restart_redis(client: DaltClient) -> list:
    compose_cmd(["up", "-d", "--scale", "worker=1", "--no-recreate", "worker"])
    client.wait_for_idle_workers(1, timeout_s=45)
    runs = []
    for run_idx in range(1, REPEATS + 1):
        client.wait_for_idle_workers(1, timeout_s=45)
        run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "loadtest:tasks", "loadtest:results"], timeout=10)
        requests.post(f"{TARGET_HOST_URL}/_stats", timeout=5)

        scen = client.create_scenario(
            name=f"E7-restart-redis-r{run_idx}",
            target_url=TARGET_INTERNAL_URL,
            duration_seconds=DURATION_S,
            num_workers=1,
            load_profile={"type": "CONSTANT", "initialRps": 1000, "targetRps": 1000, "rampUpSeconds": 0},
        )
        sid = scen["id"]
        client.start_scenario(sid)
        t_start = time.time()

        time.sleep(25.0)
        t_restart = time.time()
        run_cmd(["docker", "restart", "loadtest-redis"], timeout=30)

        t_redis_up = None
        while time.time() < t_restart + 30.0:
            p = run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "PING"], timeout=3)
            if p.returncode == 0 and "PONG" in p.stdout:
                t_redis_up = time.time()
                break
            time.sleep(0.2)

        while time.time() < t_start + DURATION_S + 15.0:
            try:
                if client.get_scenario(sid).get("status") in ("COMPLETED", "CANCELLED"):
                    break
            except Exception:
                pass
            time.sleep(2.0)
        time.sleep(3.0)

        exp = client.export_json(sid)
        tstats = requests.get(f"{TARGET_HOST_URL}/_stats", timeout=5).json()
        steady = analyze_steady_state(exp, warmup_s=0.0)
        row = {
            "failure": "restart_redis",
            "run": run_idx,
            "redis_recovery_s": (t_redis_up - t_restart) if t_redis_up else None,
            "target_total_requests": tstats["total_requests"],
            "controller_recorded_requests": steady["raw_total_requests"],
            "lost_samples": max(0, tstats["total_requests"] - steady["raw_total_requests"]),
            "metric_rows_saved": len(exp.get("metrics") or []),
            "scenario_status": (exp.get("scenario") or {}).get("status"),
        }
        runs.append(row)
        print(f"[E7b restart_redis] run={run_idx}: recovery={row['redis_recovery_s']:.2f}s, target={row['target_total_requests']}, recorded={row['controller_recorded_requests']}, lost={row['lost_samples']}")
    return runs


def test_restart_controller(client: DaltClient) -> list:
    compose_cmd(["up", "-d", "--scale", "worker=1", "--no-recreate", "worker"])
    client.wait_for_idle_workers(1, timeout_s=45)
    runs = []
    for run_idx in range(1, REPEATS + 1):
        client.wait_for_idle_workers(1, timeout_s=45)
        run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "loadtest:tasks", "loadtest:results"], timeout=10)
        requests.post(f"{TARGET_HOST_URL}/_stats", timeout=5)

        scen = client.create_scenario(
            name=f"E7-restart-ctrl-r{run_idx}",
            target_url=TARGET_INTERNAL_URL,
            duration_seconds=DURATION_S,
            num_workers=1,
            load_profile={"type": "CONSTANT", "initialRps": 1000, "targetRps": 1000, "rampUpSeconds": 0},
        )
        sid = scen["id"]
        client.start_scenario(sid)
        t_start = time.time()

        time.sleep(25.0)
        t_restart = time.time()
        run_cmd(["docker", "restart", "loadtest-controller"], timeout=45)

        t_ctrl_up = None
        while time.time() < t_restart + 60.0:
            try:
                client.login(retries=1)
                t_ctrl_up = time.time()
                break
            except Exception:
                time.sleep(0.5)

        # Wait past expected 60s test end + 5s drain
        remaining = max(5.0, (t_start + DURATION_S + 6.0) - time.time())
        time.sleep(remaining)

        exp = client.export_json(sid)
        tstats = requests.get(f"{TARGET_HOST_URL}/_stats", timeout=5).json()
        steady = analyze_steady_state(exp, warmup_s=0.0)
        final_status = (exp.get("scenario") or {}).get("status")
        row = {
            "failure": "restart_controller",
            "run": run_idx,
            "controller_recovery_s": (t_ctrl_up - t_restart) if t_ctrl_up else None,
            "target_total_requests": tstats["total_requests"],
            "controller_recorded_requests": steady["raw_total_requests"],
            "lost_samples": max(0, tstats["total_requests"] - steady["raw_total_requests"]),
            "metric_rows_saved": len(exp.get("metrics") or []),
            "scenario_final_status": final_status,
        }
        runs.append(row)
        print(f"[E7c restart_controller] run={run_idx}: recovery={row['controller_recovery_s']:.2f}s, target={row['target_total_requests']}, recorded={row['controller_recorded_requests']}, lost={row['lost_samples']}, status={final_status}")
    return runs


def main() -> None:
    out_dir = get_results_dir()
    requests.post(f"{TARGET_HOST_URL}/_config", json={"fixed_latency_ms": 0.0, "error_rate": 0.0}, timeout=5)
    client = DaltClient()
    client.login()
    env = collect_environment()

    r_kill = test_kill_worker(client)
    r_redis = test_restart_redis(client)
    r_ctrl = test_restart_controller(client)

    compose_cmd(["up", "-d", "--scale", "worker=1", "--no-recreate", "worker"])

    all_runs = r_kill + r_redis + r_ctrl
    write_json(out_dir / "e7_failures.json", {
        "environment": env,
        "kill_worker": r_kill,
        "restart_redis": r_redis,
        "restart_controller": r_ctrl,
    })
    write_csv(out_dir / "e7_failures.csv", all_runs, fieldnames=[
        "failure", "run", "detection_time_s", "redis_recovery_s", "controller_recovery_s",
        "target_total_requests", "controller_recorded_requests", "lost_samples",
        "rps_before_kill_median", "rps_after_kill_median", "metric_rows_saved",
        "scenario_status", "scenario_final_status",
    ])
    print("[E7] Done.")


if __name__ == "__main__":
    main()
