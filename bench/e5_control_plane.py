#!/usr/bin/env python3
"""E5: Control plane cost with 1, 10, and 100 WebSocket clients at E2 max rate."""

from __future__ import annotations

import json
import statistics
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (
    DaltClient,
    DockerStatsSampler,
    TARGET_HOST_URL,
    TARGET_INTERNAL_URL,
    agg_stat,
    collect_environment,
    compose_cmd,
    get_results_dir,
    iso_to_epoch,
    run_cmd,
    wait_redis_results_drained,
    write_csv,
    write_json,
)
from stomp_ws import StompClientPool
import requests

DURATION_S = 60
WARMUP_S = 10.0
REPEATS = 3
WS_CLIENT_COUNTS = [1, 10, 100]


def measure_container_clock_offset() -> float:
    """Returns (host_epoch - container_epoch) in seconds to cancel VM clock skew."""
    t1 = time.time()
    r = run_cmd(["docker", "exec", "loadtest-controller", "date", "-u", "+%s.%N"], timeout=5)
    t2 = time.time()
    c_epoch = float(r.stdout.strip())
    return ((t1 + t2) / 2.0) - c_epoch


def actuator_snapshot(client: DaltClient) -> dict:
    def metric_vals(name: str, tags: str = "") -> dict:
        try:
            url = f"http://localhost:8080/actuator/metrics/{name}"
            if tags:
                url += f"?tag={tags}"
            r = client.session.get(url, timeout=5)
            if r.status_code != 200:
                return {}
            data = r.json()
            return {m["statistic"]: m["value"] for m in data.get("measurements", [])}
        except Exception:
            return {}

    return {
        "heap_used_bytes": metric_vals("jvm.memory.used", "area:heap").get("VALUE", 0.0),
        "heap_max_bytes": metric_vals("jvm.memory.max", "area:heap").get("VALUE", 0.0),
        "process_cpu": metric_vals("process.cpu.usage").get("VALUE", 0.0),
        "gc_pause": metric_vals("jvm.gc.pause"),
    }


def mongo_insert_count() -> int:
    cmd = [
        "docker", "exec", "loadtest-mongodb", "mongosh", "--quiet",
        "-u", "admin", "-p", "password", "--authenticationDatabase", "admin",
        "--eval", "JSON.stringify(db.serverStatus().opcounters.insert)",
    ]
    r = run_cmd(cmd, timeout=10)
    try:
        return int(r.stdout.strip().splitlines()[-1])
    except Exception:
        return 0


def main() -> None:
    out_dir = get_results_dir()
    e2_path = out_dir / "e2_scaling.json"
    if not e2_path.exists():
        raise RuntimeError(f"Expected E2 results at {e2_path}; run e2_scaling.py first.")
    e2 = json.loads(e2_path.read_text())
    best_row = max(e2["summary"], key=lambda r: r["achieved_rps_median"])
    n_workers = int(best_row["workers"])
    target_rps = int(best_row["target_total_rps"])
    print(f"[E5] Running at E2 max config: workers={n_workers}, target_total_rps={target_rps}")

    requests.post(f"{TARGET_HOST_URL}/_config", json={"fixed_latency_ms": 0.0, "error_rate": 0.0}, timeout=5)
    compose_cmd(["up", "-d", "--scale", f"worker={n_workers}", "--no-recreate", "worker"])
    for k in run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "KEYS", "loadtest:heartbeat:*"], timeout=5).stdout.splitlines():
        if k.strip():
            run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", k.strip()], timeout=5)

    client = DaltClient()
    client.login()
    client.wait_for_idle_workers(n_workers, timeout_s=60)
    env = collect_environment()

    summary_rows = []
    all_runs = []

    for ws_count in WS_CLIENT_COUNTS:
        runs_for_ws = []
        for run_idx in range(1, REPEATS + 1):
            client.wait_for_idle_workers(n_workers, timeout_s=60)
            clock_offset = measure_container_clock_offset()
            run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "loadtest:tasks", "loadtest:results"], timeout=10)
            requests.post(f"{TARGET_HOST_URL}/_stats", timeout=5)

            scen = client.create_scenario(
                name=f"E5-ws{ws_count}-r{run_idx}",
                target_url=TARGET_INTERNAL_URL,
                duration_seconds=DURATION_S,
                num_workers=n_workers,
                load_profile={
                    "type": "CONSTANT",
                    "initialRps": target_rps,
                    "targetRps": target_rps,
                    "rampUpSeconds": 0,
                },
            )
            sid = scen["id"]

            # Connect N STOMP clients before start; subscribe to scenario metrics + worker-0 raw results on client 0.
            exec_holder = {"exec_id": None}

            def topics_for_client(idx: int):
                topics = [f"/topic/metrics/{sid}"]
                if idx == 0 and exec_holder["exec_id"]:
                    topics.append(f"/topic/results/{exec_holder['exec_id']}-w0")
                return topics

            # Start scenario right after creating pool, or subscribe to /topic/metrics/{sid} pre-start + /topic/results/*
            # Note: executionId is returned by start_scenario, so subscribe client 0 to /topic/metrics/{sid}
            # AND a dedicated 1-client observer right after start for /topic/results/{exec_id}-w0!
            pool = StompClientPool(
                num_clients=ws_count,
                topics_fn=lambda idx: [f"/topic/metrics/{sid}"],
            )
            connected_ws = pool.start()

            sampler = DockerStatsSampler(["loadtest-controller", "loadtest-redis", "loadtest-mongodb"], interval_s=2.0)
            sampler.start()

            queue_depths = []
            heap_samples_mib = []
            stop_mon = threading.Event()

            exec_id = client.start_scenario(sid)
            exec_holder["exec_id"] = exec_id

            raw_result_obs = StompClientPool(
                num_clients=1,
                topics_fn=lambda idx: [f"/topic/results/{exec_id}-w0"],
            )
            raw_result_obs.start()

            t_start = time.time()
            snap_warmup = None
            mongo_warmup = None

            def monitor_loop():
                nonlocal snap_warmup, mongo_warmup
                while not stop_mon.is_set():
                    elapsed = time.time() - t_start
                    if elapsed >= WARMUP_S and snap_warmup is None:
                        snap_warmup = actuator_snapshot(client)
                        mongo_warmup = mongo_insert_count()
                    if elapsed >= WARMUP_S:
                        try:
                            qlen = int(run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "LLEN", "loadtest:results"], timeout=5).stdout.strip() or 0)
                            queue_depths.append(qlen)
                        except Exception:
                            pass
                        try:
                            act = actuator_snapshot(client)
                            if act["heap_used_bytes"] > 0:
                                heap_samples_mib.append(act["heap_used_bytes"] / (1024 * 1024))
                        except Exception:
                            pass
                    stop_mon.wait(1.0)

            mon_thread = threading.Thread(target=monitor_loop, daemon=True)
            mon_thread.start()

            # Wait until scenario completes and result queue drains
            deadline = t_start + DURATION_S + 30.0
            while time.time() < deadline:
                try:
                    cur = client.get_scenario(sid)
                    if cur.get("status") in ("COMPLETED", "CANCELLED", "FAILED"):
                        break
                except Exception:
                    pass
                time.sleep(1.5)
            wait_redis_results_drained(timeout_s=15.0)

            stop_mon.set()
            mon_thread.join(timeout=5)
            snap_end = actuator_snapshot(client)
            mongo_end = mongo_insert_count()
            docker_stats = sampler.stop()
            ws_res = pool.stop()
            raw_ws_res = raw_result_obs.stop()

            # Compute steady-state delays [t_start + 10s .. end]
            steady_cutoff = t_start + WARMUP_S
            stats_delays_ms = []
            for m in ws_res["messages"]:
                if m["received_epoch"] < steady_cutoff:
                    continue
                lwt = m["payload"].get("lastWorkerTimestamp")
                if lwt:
                    emit_host_epoch = iso_to_epoch(lwt) + clock_offset
                    delay_ms = (m["received_epoch"] - emit_host_epoch) * 1000.0
                    stats_delays_ms.append(delay_ms)

            raw_delays_ms = []
            for m in raw_ws_res["messages"]:
                if m["received_epoch"] < steady_cutoff:
                    continue
                ts = m["payload"].get("timestamp")
                if ts:
                    emit_host_epoch = iso_to_epoch(ts) + clock_offset
                    delay_ms = (m["received_epoch"] - emit_host_epoch) * 1000.0
                    raw_delays_ms.append(delay_ms)

            gc_start = (snap_warmup or {}).get("gc_pause", {})
            gc_end = snap_end.get("gc_pause", {})
            gc_count_delta = max(0.0, gc_end.get("COUNT", 0.0) - gc_start.get("COUNT", 0.0))
            gc_total_ms_delta = max(0.0, (gc_end.get("TOTAL_TIME", 0.0) - gc_start.get("TOTAL_TIME", 0.0)) * 1000.0)
            gc_max_ms = gc_end.get("MAX", 0.0) * 1000.0

            steady_elapsed = max(1.0, time.time() - (t_start + WARMUP_S))
            mongo_inserts_delta = max(0, mongo_end - (mongo_warmup or mongo_end))
            mongo_write_rate = mongo_inserts_delta / steady_elapsed

            ctrl_stats = docker_stats.get("loadtest-controller", {})
            sorted_raw = sorted(raw_delays_ms)
            sorted_stats = sorted(stats_delays_ms)

            def pct(arr, p):
                if not arr:
                    return 0.0
                idx = min(len(arr) - 1, max(0, int(round((p / 100.0) * (len(arr) - 1)))))
                return arr[idx]

            row = {
                "ws_clients_target": ws_count,
                "ws_clients_connected": connected_ws,
                "run": run_idx,
                "workers": n_workers,
                "target_rps": target_rps,
                "controller_cpu_pct_median": ctrl_stats.get("cpu_pct_median", 0.0),
                "controller_cpu_pct_max": ctrl_stats.get("cpu_pct_max", 0.0),
                "controller_mem_mib_max": ctrl_stats.get("mem_mib_max", 0.0),
                "controller_heap_mib_median": statistics.median(heap_samples_mib) if heap_samples_mib else 0.0,
                "controller_heap_mib_max": max(heap_samples_mib) if heap_samples_mib else 0.0,
                "gc_pause_count": gc_count_delta,
                "gc_pause_total_ms": gc_total_ms_delta,
                "gc_pause_max_ms": gc_max_ms,
                "redis_queue_depth_median": statistics.median(queue_depths) if queue_depths else 0.0,
                "redis_queue_depth_max": max(queue_depths) if queue_depths else 0,
                "mongo_write_rate_docs_per_s": mongo_write_rate,
                "e2e_raw_result_delay_p50_ms": pct(sorted_raw, 50),
                "e2e_raw_result_delay_p95_ms": pct(sorted_raw, 95),
                "e2e_raw_result_delay_p99_ms": pct(sorted_raw, 99),
                "e2e_stats_stream_delay_p50_ms": pct(sorted_stats, 50),
                "e2e_stats_stream_delay_p99_ms": pct(sorted_stats, 99),
                "clock_offset_ms": clock_offset * 1000.0,
            }
            runs_for_ws.append(row)
            all_runs.append(row)
            print(
                f"[E5] ws={ws_count} ({connected_ws} conn) run={run_idx}: "
                f"ctrl_cpu={row['controller_cpu_pct_median']:.1f}%, heap={row['controller_heap_mib_median']:.1f}MiB, "
                f"gc_ms={row['gc_pause_total_ms']:.1f}, redis_q_max={row['redis_queue_depth_max']}, "
                f"mongo_wps={row['mongo_write_rate_docs_per_s']:.1f}, "
                f"e2e_raw_p50={row['e2e_raw_result_delay_p50_ms']:.1f}ms p99={row['e2e_raw_result_delay_p99_ms']:.1f}ms"
            )

        summary_rows.append({
            "ws_clients": ws_count,
            "connected_median": agg_stat([r["ws_clients_connected"] for r in runs_for_ws])["median"],
            "ctrl_cpu_pct_median": agg_stat([r["controller_cpu_pct_median"] for r in runs_for_ws])["median"],
            "ctrl_cpu_pct_max": agg_stat([r["controller_cpu_pct_max"] for r in runs_for_ws])["max"],
            "heap_mib_median": agg_stat([r["controller_heap_mib_median"] for r in runs_for_ws])["median"],
            "gc_pause_total_ms_median": agg_stat([r["gc_pause_total_ms"] for r in runs_for_ws])["median"],
            "gc_pause_max_ms_max": agg_stat([r["gc_pause_max_ms"] for r in runs_for_ws])["max"],
            "redis_q_max": agg_stat([r["redis_queue_depth_max"] for r in runs_for_ws])["max"],
            "mongo_write_rate_median": agg_stat([r["mongo_write_rate_docs_per_s"] for r in runs_for_ws])["median"],
            "e2e_raw_delay_p50_ms_median": agg_stat([r["e2e_raw_result_delay_p50_ms"] for r in runs_for_ws])["median"],
            "e2e_raw_delay_p99_ms_median": agg_stat([r["e2e_raw_result_delay_p99_ms"] for r in runs_for_ws])["median"],
            "e2e_stats_delay_p50_ms_median": agg_stat([r["e2e_stats_stream_delay_p50_ms"] for r in runs_for_ws])["median"],
            "e2e_stats_delay_p99_ms_median": agg_stat([r["e2e_stats_stream_delay_p99_ms"] for r in runs_for_ws])["median"],
        })

    compose_cmd(["up", "-d", "--scale", "worker=1", "--no-recreate", "worker"])

    write_json(out_dir / "e5_control_plane.json", {
        "environment": env,
        "workers": n_workers,
        "target_rps": target_rps,
        "summary": summary_rows,
        "runs": all_runs,
    })
    write_csv(out_dir / "e5_control_plane.csv", summary_rows)
    write_csv(out_dir / "e5_control_plane_runs.csv", all_runs)
    print("[E5] Done.")


if __name__ == "__main__":
    main()
