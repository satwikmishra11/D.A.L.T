#!/usr/bin/env python3
"""Shared benchmark harness helpers for D.A.L.T Phase 1 & Phase 2 experiments."""

from __future__ import annotations

import csv
import datetime as dt
import json
import os
import platform
import re
import statistics
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
HDR_MERGE_BIN = ROOT_DIR / "bench" / "tools" / "hdr-merge" / "target" / "release" / "hdr-merge"
API_BASE = os.environ.get("DALT_API_BASE", "http://localhost:8080/api/v1")
ACTUATOR_BASE = os.environ.get("DALT_ACTUATOR_BASE", "http://localhost:8080/actuator")
TARGET_HOST_URL = os.environ.get("DALT_TARGET_HOST_URL", "http://localhost:8090")
TARGET_INTERNAL_URL = os.environ.get("DALT_TARGET_INTERNAL_URL", "http://bench-target:8090/")
MONGO_HOST_PORT = os.environ.get("MONGO_HOST_PORT", "27018")


def get_results_dir() -> Path:
    env_dir = os.environ.get("BENCH_RESULTS_DIR")
    if env_dir:
        p = Path(env_dir)
    else:
        ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        p = ROOT_DIR / "bench" / "results" / ts
    p.mkdir(parents=True, exist_ok=True)
    return p


def run_cmd(cmd: Sequence[str], input_text: Optional[str] = None, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd),
        cwd=str(ROOT_DIR),
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def compose_env() -> Dict[str, str]:
    env = os.environ.copy()
    env.setdefault("MONGO_HOST_PORT", MONGO_HOST_PORT)
    return env


def compose_cmd(args: Sequence[str], timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=str(ROOT_DIR),
        env=compose_env(),
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def iso_to_epoch(ts: str) -> float:
    # Handles ISO-8601 timestamps with up to nanosecond precision and 'Z' suffix.
    ts = ts.strip()
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    m = re.match(r"^(.*\.\d{6})\d+([+-].*)$", ts)
    if m:
        ts = m.group(1) + m.group(2)
    return dt.datetime.fromisoformat(ts).timestamp()


def vm_now_epoch() -> float:
    """Return current UTC epoch from the Docker VM clock to avoid macOS sleep skew."""
    try:
        r = run_cmd(["docker", "exec", "loadtest-controller", "date", "-u", "+%s.%N"], timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return float(r.stdout.strip())
    except Exception:
        pass
    return time.time()


def wait_redis_results_drained(timeout_s: float = 20.0) -> int:
    """Wait until Redis result queue is empty and trailing ResultProcessorService flush settles."""
    deadline = time.time() + timeout_s
    qlen = -1
    while time.time() < deadline:
        try:
            r = run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "LLEN", "loadtest:results"], timeout=5)
            qlen = int(r.stdout.strip() or 0)
            if qlen == 0:
                time.sleep(0.75)
                return 0
        except Exception:
            pass
        time.sleep(0.25)
    return qlen


def collect_environment() -> Dict[str, Any]:
    def out(cmd: Sequence[str]) -> str:
        try:
            r = run_cmd(cmd, timeout=15)
            return r.stdout.strip()
        except Exception as e:
            return f"error: {e}"

    cpu_model = out(["sysctl", "-n", "machdep.cpu.brand_string"]) or platform.processor()
    logical_cores = os.cpu_count()
    ram_bytes_str = out(["sysctl", "-n", "hw.memsize"])
    ram_bytes = int(ram_bytes_str) if ram_bytes_str.isdigit() else None

    docker_info_raw = out([
        "docker", "info", "--format",
        '{"ncpu":{{.NCPU}},"mem_bytes":{{.MemTotal}},"os":"{{.OperatingSystem}}","arch":"{{.Architecture}}","server_version":"{{.ServerVersion}}"}'
    ])
    try:
        docker_info = json.loads(docker_info_raw)
    except Exception:
        docker_info = {"raw": docker_info_raw}

    ps_ids = out(["docker", "compose", "ps", "-q"]).splitlines()
    containers: List[Dict[str, Any]] = []
    if ps_ids:
        fmt = '{"name":"{{.Name}}","image":"{{.Config.Image}}","cpuset":"{{.HostConfig.CpusetCpus}}","nano_cpus":{{.HostConfig.NanoCpus}},"mem_limit_bytes":{{.HostConfig.Memory}}}'
        insp = out(["docker", "inspect", "--format", fmt, *ps_ids])
        for line in insp.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                c = json.loads(line)
                c["name"] = c["name"].lstrip("/")
                containers.append(c)
            except Exception:
                pass

    return {
        "captured_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "os": platform.platform(),
        "kernel": out(["uname", "-a"]),
        "cpu_model": cpu_model,
        "logical_cores": logical_cores,
        "ram_bytes": ram_bytes,
        "ram_gib": round(ram_bytes / (1024 ** 3), 3) if ram_bytes else None,
        "docker_version": out(["docker", "--version"]),
        "docker_compose_version": out(["docker", "compose", "version"]),
        "docker_vm": docker_info,
        "git_commit": out(["git", "rev-parse", "HEAD"]),
        "git_dirty": bool(out(["git", "status", "--porcelain"])),
        "containers": containers,
    }


def merge_histograms(b64_list: Sequence[str]) -> Dict[str, Any]:
    payload = json.dumps([b for b in b64_list if b])
    proc = subprocess.run(
        [str(HDR_MERGE_BIN)],
        input=payload,
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return json.loads(proc.stdout)


def analyze_steady_state(
    export_json: Dict[str, Any],
    warmup_s: float = 10.0,
) -> Dict[str, Any]:
    metrics = export_json.get("metrics") or []
    if not metrics:
        return {
            "total_requests": 0,
            "success_count": 0,
            "error_count": 0,
            "achieved_rps": 0.0,
            "error_rate_pct": 0.0,
            "steady_duration_s": 0.0,
            "latency_ms": {},
            "per_second": [],
            "raw_total_requests": 0,
        }

    # Restrict to the latest executionId when present.
    last_exec_id = (export_json.get("scenario") or {}).get("lastExecutionId")
    if last_exec_id:
        filtered = [m for m in metrics if m.get("executionId") == last_exec_id]
        if filtered:
            metrics = filtered

    parsed = []
    for m in metrics:
        ts_str = m.get("timestamp")
        if not ts_str:
            continue
        parsed.append((iso_to_epoch(ts_str), m))
    parsed.sort(key=lambda x: x[0])

    if not parsed:
        return {
            "total_requests": 0,
            "success_count": 0,
            "error_count": 0,
            "achieved_rps": 0.0,
            "error_rate_pct": 0.0,
            "steady_duration_s": 0.0,
            "latency_ms": {},
            "per_second": [],
            "raw_total_requests": 0,
        }

    raw_total = sum(int(m.get("requestCount") or 0) for _, m in parsed)
    t_first_tick = parsed[0][0]
    t0 = t_first_tick - 1.0
    cutoff = t0 + warmup_s + 0.5  # first tick >= t0 + 11s covers [10s, 11s]

    steady = [(ts, m) for ts, m in parsed if ts > cutoff] if warmup_s > 0 else parsed
    if not steady:
        steady = parsed

    steady_end = max(ts for ts, _ in steady)
    steady_start = t0 + warmup_s if warmup_s > 0 else t0
    steady_duration_s = max(1.0, steady_end - steady_start)

    total_reqs = sum(int(m.get("requestCount") or 0) for _, m in steady)
    success_cnt = sum(int(m.get("successCount") or 0) for _, m in steady)
    error_cnt = sum(int(m.get("errorCount") or 0) for _, m in steady)

    b64s = [m.get("histogramB64") for _, m in steady if m.get("histogramB64")]
    lat_summary = merge_histograms(b64s) if b64s else {}

    per_sec_buckets: Dict[int, Dict[str, Any]] = {}
    for ts, m in parsed:
        sec_idx = max(0, int(round(ts - t0)) - 1)
        b = per_sec_buckets.setdefault(sec_idx, {"second": sec_idx, "requests": 0, "success": 0, "errors": 0})
        b["requests"] += int(m.get("requestCount") or 0)
        b["success"] += int(m.get("successCount") or 0)
        b["errors"] += int(m.get("errorCount") or 0)

    achieved_rps = total_reqs / steady_duration_s if steady_duration_s > 0 else 0.0
    error_rate_pct = (error_cnt / total_reqs * 100.0) if total_reqs > 0 else 0.0

    return {
        "total_requests": total_reqs,
        "success_count": success_cnt,
        "error_count": error_cnt,
        "achieved_rps": achieved_rps,
        "error_rate_pct": error_rate_pct,
        "steady_duration_s": steady_duration_s,
        "latency_ms": lat_summary,
        "per_second": [per_sec_buckets[k] for k in sorted(per_sec_buckets)],
        "raw_total_requests": raw_total,
        "worker_count_reporting": len({m.get("workerId") for _, m in steady if m.get("workerId")}),
        "status_code_distribution": (export_json.get("stats") or {}).get("statusCodeDistribution", {}),
        "error_type_distribution": (export_json.get("stats") or {}).get("errorTypeDistribution", {}),
    }


def parse_mem_mib(mem_str: str) -> float:
    s = mem_str.strip()
    m = re.match(r"^([0-9.]+)\s*([A-Za-z]+)$", s)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("b",):
        return val / (1024 * 1024)
    if unit in ("kb", "kib"):
        return val / 1024.0
    if unit in ("mb", "mib"):
        return val
    if unit in ("gb", "gib"):
        return val * 1024.0
    return val


class DockerStatsSampler:
    """Polls `docker stats --no-stream` at fixed intervals during a run."""

    def __init__(self, container_names: Optional[List[str]] = None, interval_s: float = 2.0):
        self.container_names = container_names
        self.interval_s = interval_s
        self.samples: List[Dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> Dict[str, Any]:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        return self.summarize()

    def _loop(self) -> None:
        while not self._stop.is_set():
            t = time.time()
            names = self.container_names
            if not names:
                p = run_cmd(["docker", "ps", "--filter", "network=dalt_loadtest-network", "--format", "{{.Names}}"], timeout=10)
                names = [line.strip() for line in p.stdout.splitlines() if line.strip()]
            if names:
                cmd = [
                    "docker", "stats", "--no-stream", "--format",
                    "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}",
                    *names,
                ]
                try:
                    r = run_cmd(cmd, timeout=10)
                    for line in r.stdout.splitlines():
                        parts = line.split("\t")
                        if len(parts) < 4:
                            continue
                        name, cpu_s, mem_usage_s, mem_pct_s = parts[0], parts[1], parts[2], parts[3]
                        cpu_pct = float(cpu_s.rstrip("%").strip() or 0.0)
                        used_part = mem_usage_s.split("/")[0].strip()
                        mem_mib = parse_mem_mib(used_part)
                        mem_pct = float(mem_pct_s.rstrip("%").strip() or 0.0)
                        self.samples.append({
                            "t": t,
                            "name": name,
                            "cpu_pct": cpu_pct,
                            "mem_mib": mem_mib,
                            "mem_pct": mem_pct,
                        })
                except Exception:
                    pass
            self._stop.wait(self.interval_s)

    def summarize(self) -> Dict[str, Any]:
        by_name: Dict[str, List[Dict[str, Any]]] = {}
        for s in self.samples:
            by_name.setdefault(s["name"], []).append(s)
        summary: Dict[str, Any] = {}
        for name, rows in sorted(by_name.items()):
            cpus = [r["cpu_pct"] for r in rows]
            mems = [r["mem_mib"] for r in rows]
            summary[name] = {
                "samples": len(rows),
                "cpu_pct_median": statistics.median(cpus),
                "cpu_pct_max": max(cpus),
                "mem_mib_median": statistics.median(mems),
                "mem_mib_max": max(mems),
            }
        return summary


class DaltClient:
    def __init__(self, api_base: str = API_BASE):
        self.api_base = api_base
        self.token: Optional[str] = None
        self.session = requests.Session()

    def login(self, username: str = "demo@loadtest.pro", password: str = "demo123", retries: int = 20) -> str:
        last_err = None
        for _ in range(retries):
            try:
                r = self.session.post(
                    f"{self.api_base}/auth/login",
                    json={"username": username, "password": password},
                    timeout=10,
                )
                if r.status_code == 200:
                    self.token = r.json()["token"]
                    self.session.headers.update({"Authorization": f"Bearer {self.token}"})
                    return self.token
                last_err = f"{r.status_code}: {r.text[:200]}"
            except Exception as e:
                last_err = str(e)
            time.sleep(2)
        raise RuntimeError(f"Failed to login to D.A.L.T controller: {last_err}")

    def get_workers(self) -> List[Dict[str, Any]]:
        r = self.session.get(f"{self.api_base}/workers/status", timeout=10)
        r.raise_for_status()
        return r.json()

    def wait_for_idle_workers(self, expected_count: int, timeout_s: int = 120) -> List[Dict[str, Any]]:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                workers = self.get_workers()
                now_epoch = vm_now_epoch()
                idle = [
                    w for w in workers
                    if w.get("status") == "IDLE"
                    and w.get("lastHeartbeat")
                    and (now_epoch - iso_to_epoch(w["lastHeartbeat"])) < 25.0
                ]
                if len(idle) >= expected_count:
                    return idle
            except Exception:
                pass
            time.sleep(1.5)
        raise TimeoutError(f"Timed out waiting for {expected_count} IDLE workers")

    def create_scenario(
        self,
        name: str,
        target_url: str,
        duration_seconds: int,
        num_workers: int,
        load_profile: Dict[str, Any],
        method: str = "GET",
    ) -> Dict[str, Any]:
        r = self.session.post(
            f"{self.api_base}/scenarios",
            json={
                "name": name,
                "targetUrl": target_url,
                "method": method,
                "durationSeconds": duration_seconds,
                "numWorkers": num_workers,
                "loadProfile": load_profile,
            },
            timeout=15,
        )
        r.raise_for_status()
        return r.json()

    def start_scenario(self, scenario_id: str) -> str:
        r = self.session.post(f"{self.api_base}/scenarios/{scenario_id}/start", timeout=15)
        r.raise_for_status()
        return r.json()["executionId"]

    def get_scenario(self, scenario_id: str) -> Dict[str, Any]:
        r = self.session.get(f"{self.api_base}/scenarios/{scenario_id}", timeout=10)
        r.raise_for_status()
        return r.json()

    def stop_scenario(self, scenario_id: str) -> None:
        r = self.session.post(f"{self.api_base}/scenarios/{scenario_id}/stop", timeout=10)
        r.raise_for_status()

    def export_json(self, scenario_id: str) -> Dict[str, Any]:
        r = self.session.get(f"{self.api_base}/export/{scenario_id}/json", timeout=60)
        r.raise_for_status()
        return r.json()

    def get_system_health(self) -> Dict[str, Any]:
        r = self.session.get(f"{self.api_base}/dashboard/system-health", timeout=10)
        r.raise_for_status()
        return r.json()

    def get_actuator_metric(self, name: str) -> Dict[str, Any]:
        r = self.session.get(f"{ACTUATOR_BASE}/metrics/{name}", timeout=10)
        r.raise_for_status()
        return r.json()

    def run_scenario_and_collect(
        self,
        name: str,
        target_url: str,
        duration_seconds: int,
        num_workers: int,
        load_profile: Dict[str, Any],
        sample_docker: bool = True,
        on_tick: Optional[Callable[[float, str], None]] = None,
        tick_interval_s: float = 2.0,
    ) -> Dict[str, Any]:
        if self.token is None:
            self.login()
        self.wait_for_idle_workers(num_workers)

        # Flush stale Redis queues before starting clean run.
        run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "loadtest:tasks", "loadtest:results"], timeout=10)
        requests.post(f"{TARGET_HOST_URL}/_stats", timeout=5)

        scen = self.create_scenario(name, target_url, duration_seconds, num_workers, load_profile)
        sid = scen["id"]

        sampler = DockerStatsSampler(interval_s=2.0) if sample_docker else None
        if sampler:
            sampler.start()

        t_start = time.time()
        execution_id = self.start_scenario(sid)

        # Wait until controller marks COMPLETED/CANCELLED AND all workers finish draining to IDLE.
        deadline = t_start + duration_seconds + 90.0
        scenario_done = False
        while time.time() < deadline:
            elapsed = time.time() - t_start
            if on_tick:
                try:
                    on_tick(elapsed, sid)
                except Exception:
                    pass
            try:
                if not scenario_done:
                    cur = self.get_scenario(sid)
                    if cur.get("status") in ("COMPLETED", "CANCELLED", "FAILED"):
                        scenario_done = True
                if scenario_done:
                    workers = self.get_workers()
                    now_epoch = vm_now_epoch()
                    idle = [
                        w for w in workers
                        if w.get("status") == "IDLE"
                        and w.get("lastHeartbeat")
                        and (now_epoch - iso_to_epoch(w["lastHeartbeat"])) < 25.0
                    ]
                    if len(idle) >= num_workers:
                        break
            except Exception:
                pass
            time.sleep(tick_interval_s)

        # Wait until ResultProcessorService drains all queued worker metrics into MongoDB.
        wait_redis_results_drained(timeout_s=20.0)

        docker_summary = sampler.stop() if sampler else {}
        export_data = self.export_json(sid)
        target_stats = requests.get(f"{TARGET_HOST_URL}/_stats", timeout=5).json()
        redis_result_depth = int(
            run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "LLEN", "loadtest:results"], timeout=5).stdout.strip() or 0
        )

        return {
            "scenario_id": sid,
            "execution_id": execution_id,
            "export": export_data,
            "target_stats": target_stats,
            "docker_stats": docker_summary,
            "remaining_redis_result_queue": redis_result_depth,
        }


def agg_stat(values: Sequence[float]) -> Dict[str, Any]:
    vals = [float(v) for v in values]
    if not vals:
        return {"median": 0.0, "min": 0.0, "max": 0.0, "runs": []}
    return {
        "median": float(statistics.median(vals)),
        "min": float(min(vals)),
        "max": float(max(vals)),
        "runs": vals,
    }


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def write_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: Optional[List[str]] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("")
        return
    if fieldnames is None:
        fieldnames = list(rows[0].keys())
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
