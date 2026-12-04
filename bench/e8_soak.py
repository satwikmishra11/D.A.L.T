#!/usr/bin/env python3
"""E8: 30-minute soak at 70% of measured ceiling."""

from __future__ import annotations

import json
import os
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
    collect_environment,
    compose_cmd,
    get_results_dir,
    iso_to_epoch,
    merge_histograms,
    run_cmd,
    write_csv,
    write_json,
)
import requests

SOAK_DURATION_S = int(os.environ.get("E8_DURATION_SECONDS", "1800"))  # 30 minutes
WARMUP_S = 10.0


def main() -> None:
    out_dir = get_results_dir()
    e2_path = out_dir / "e2_scaling.json"
    if not e2_path.exists():
        raise RuntimeError(f"Expected E2 results at {e2_path}; run e2_scaling.py first.")
    e2 = json.loads(e2_path.read_text())
    best_row = max(e2["summary"], key=lambda r: r["achieved_rps_median"])
    n_workers = int(best_row["workers"])
    ceiling_rps = float(best_row["achieved_rps_median"])
    soak_rps = int(round(ceiling_rps * 0.70))

    print(f"[E8] Starting {SOAK_DURATION_S}s soak: workers={n_workers}, 70% of {ceiling_rps:.1f} RPS = {soak_rps} RPS")

    requests.post(f"{TARGET_HOST_URL}/_config", json={"fixed_latency_ms": 0.0, "error_rate": 0.0}, timeout=5)
    compose_cmd(["up", "-d", "--scale", f"worker={n_workers}", "--no-recreate", "worker"])
    for k in run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "KEYS", "loadtest:heartbeat:*"], timeout=5).stdout.splitlines():
        if k.strip():
            run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", k.strip()], timeout=5)

    client = DaltClient()
    client.login()
    client.wait_for_idle_workers(n_workers, timeout_s=60)
    env = collect_environment()

    run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "loadtest:tasks", "loadtest:results"], timeout=10)
    requests.post(f"{TARGET_HOST_URL}/_stats", timeout=5)

    scen = client.create_scenario(
        name="E8-30min-Soak",
        target_url=TARGET_INTERNAL_URL,
        duration_seconds=SOAK_DURATION_S,
        num_workers=n_workers,
        load_profile={
            "type": "CONSTANT",
            "initialRps": soak_rps,
            "targetRps": soak_rps,
            "rampUpSeconds": 0,
        },
    )
    sid = scen["id"]

    sampler = DockerStatsSampler(interval_s=10.0)
    sampler.start()

    heap_timeline = []
    stop_mon = threading.Event()
    t_start = time.time()
    exec_id = client.start_scenario(sid)

    def poll_heap():
        while not stop_mon.is_set():
            try:
                r = client.get_actuator_metric("jvm.memory.used")
                # Also filter heap tag cleanly:
                hr = client.session.get("http://localhost:8080/actuator/metrics/jvm.memory.used?tag=area:heap", timeout=5)
                if hr.status_code == 200:
                    val = hr.json()["measurements"][0]["value"] / (1024 * 1024)
                    heap_timeline.append({"elapsed_s": time.time() - t_start, "heap_mib": val})
            except Exception:
                pass
            stop_mon.wait(10.0)

    mon = threading.Thread(target=poll_heap, daemon=True)
    mon.start()

    deadline = t_start + SOAK_DURATION_S + 20.0
    while time.time() < deadline:
        try:
            cur = client.get_scenario(sid)
            if cur.get("status") in ("COMPLETED", "CANCELLED", "FAILED"):
                break
        except Exception:
            pass
        time.sleep(5.0)
    time.sleep(3.0)

    stop_mon.set()
    mon.join(timeout=5)
    docker_summary = sampler.stop()
    raw_docker_samples = list(sampler.samples)

    export_data = client.export_json(sid)
    target_stats = requests.get(f"{TARGET_HOST_URL}/_stats", timeout=5).json()

    metrics = [
        (iso_to_epoch(m["timestamp"]), m)
        for m in (export_data.get("metrics") or [])
        if m.get("timestamp") and m.get("executionId") == exec_id
    ]
    metrics.sort(key=lambda x: x[0])

    # Discard first 10s warm-up, then aggregate into 1-minute buckets over the remaining window.
    t0 = (metrics[0][0] - 1.0) if metrics else t_start
    steady = [(ts, m) for ts, m in metrics if ts > (t0 + WARMUP_S + 0.5)]

    buckets = {}
    for ts, m in steady:
        rel_s = ts - (t0 + WARMUP_S)
        minute_idx = max(0, int((rel_s - 0.001) // 60.0))
        buckets.setdefault(minute_idx, []).append((ts, m))

    minute_rows = []
    for min_idx in sorted(buckets):
        rows = buckets[min_idx]
        reqs = sum(int(m.get("requestCount") or 0) for _, m in rows)
        succ = sum(int(m.get("successCount") or 0) for _, m in rows)
        errs = sum(int(m.get("errorCount") or 0) for _, m in rows)
        b64s = [m.get("histogramB64") for _, m in rows if m.get("histogramB64")]
        lat = merge_histograms(b64s) if b64s else {}
        span_s = max(1.0, (rows[-1][0] - rows[0][0]) + 1.0)
        # Look up docker memory samples in this minute
        min_start_epoch = t0 + WARMUP_S + min_idx * 60.0
        min_end_epoch = min_start_epoch + 60.0
        w_mems = [s["mem_mib"] for s in raw_docker_samples if "worker" in s["name"] and min_start_epoch <= s["t"] < min_end_epoch]
        c_mems = [s["mem_mib"] for s in raw_docker_samples if "controller" in s["name"] and min_start_epoch <= s["t"] < min_end_epoch]
        minute_rows.append({
            "minute": min_idx + 1,
            "requests": reqs,
            "achieved_rps": reqs / min(60.0, span_s),
            "error_rate_pct": (errs / reqs * 100.0) if reqs > 0 else 0.0,
            "p50_ms": lat.get("p50_ms", 0.0),
            "p95_ms": lat.get("p95_ms", 0.0),
            "p99_ms": lat.get("p99_ms", 0.0),
            "p999_ms": lat.get("p999_ms", 0.0),
            "worker_mem_mib_mean": statistics.mean(w_mems) if w_mems else 0.0,
            "controller_mem_mib_mean": statistics.mean(c_mems) if c_mems else 0.0,
        })

    # Overall steady-state merged summary
    all_b64 = [m.get("histogramB64") for _, m in steady if m.get("histogramB64")]
    overall_lat = merge_histograms(all_b64) if all_b64 else {}
    total_steady_reqs = sum(int(m.get("requestCount") or 0) for _, m in steady)
    total_steady_errs = sum(int(m.get("errorCount") or 0) for _, m in steady)
    steady_span = max(1.0, steady[-1][0] - (t0 + WARMUP_S)) if steady else 1.0

    # Memory growth & latency drift (first 5 min vs last 5 min)
    first5 = minute_rows[:5]
    last5 = minute_rows[-5:]
    summary = {
        "workers": n_workers,
        "target_rps": soak_rps,
        "duration_s": SOAK_DURATION_S,
        "steady_achieved_rps": total_steady_reqs / steady_span,
        "steady_error_rate_pct": (total_steady_errs / total_steady_reqs * 100.0) if total_steady_reqs > 0 else 0.0,
        "overall_latency_ms": overall_lat,
        "target_total_requests": target_stats["total_requests"],
        "first5m_p99_median_ms": statistics.median([r["p99_ms"] for r in first5]) if first5 else 0.0,
        "last5m_p99_median_ms": statistics.median([r["p99_ms"] for r in last5]) if last5 else 0.0,
        "first5m_worker_mem_mib": statistics.mean([r["worker_mem_mib_mean"] for r in first5]) if first5 else 0.0,
        "last5m_worker_mem_mib": statistics.mean([r["worker_mem_mib_mean"] for r in last5]) if last5 else 0.0,
        "first5m_controller_mem_mib": statistics.mean([r["controller_mem_mib_mean"] for r in first5]) if first5 else 0.0,
        "last5m_controller_mem_mib": statistics.mean([r["controller_mem_mib_mean"] for r in last5]) if last5 else 0.0,
    }

    compose_cmd(["up", "-d", "--scale", "worker=1", "--no-recreate", "worker"])

    write_json(out_dir / "e8_soak.json", {
        "environment": env,
        "summary": summary,
        "minutes": minute_rows,
        "heap_timeline": heap_timeline,
        "docker_summary": docker_summary,
    })
    write_csv(out_dir / "e8_soak_minutes.csv", minute_rows)
    print(f"[E8] Done: RPS={summary['steady_achieved_rps']:.1f}, p99 first5m={summary['first5m_p99_median_ms']:.2f}ms -> last5m={summary['last5m_p99_median_ms']:.2f}ms")


if __name__ == "__main__":
    main()
