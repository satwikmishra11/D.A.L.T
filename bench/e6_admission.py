#!/usr/bin/env python3
"""E6: Go Admission Control benchmarks (ghz throughput/latency, rate limiter, load shedding, leader election)."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (
    DaltClient,
    ROOT_DIR,
    agg_stat,
    collect_environment,
    compose_cmd,
    get_results_dir,
    run_cmd,
    write_csv,
    write_json,
)

GHZ_BIN = os.environ.get("GHZ_BIN", "/Users/satwik/go/bin/ghz")
PROTO_PATH = ROOT_DIR / "admission" / "proto" / "admission.proto"
AUTH_META = json.dumps({"authorization": "Bearer default-dev-secret-change-me"})


def run_ghz(concurrency: int, duration_s: int, rate: int = 0) -> dict:
    cmd = [
        GHZ_BIN,
        "--insecure",
        "--proto", str(PROTO_PATH),
        "--call", "admission.AdmissionService.ValidateExecution",
        "-m", AUTH_META,
        "-d", '{"orgId":"e6-org-{{.WorkerID}}","scenarioId":"e6-s-{{.RequestNumber}}","users":10,"duration":60,"approvalStatus":"APPROVED"}',
        "-c", str(concurrency),
        "-z", f"{duration_s}s",
        "--format", "json",
    ]
    if rate > 0:
        cmd.extend(["--rps", str(rate)])
    cmd.append("localhost:9090")
    proc = subprocess.run(cmd, text=True, capture_output=True, check=True, timeout=duration_s + 60)
    return json.loads(proc.stdout)


def bench_grpc_throughput() -> dict:
    # Step concurrency to find max gRPC throughput (3 x 60s with 10s warmup + 50s measured).
    concurrencies = [50, 100, 200]
    runs = []
    summary = []

    for c in concurrencies:
        c_runs = []
        for r_idx in range(1, 4):
            run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "FLUSHDB"], timeout=10)
            _warm = run_ghz(c, 10)
            res = run_ghz(c, 50)
            lat_dist = {item["percentage"]: item["latency"] / 1e6 for item in res.get("latencyDistribution", [])}
            row = {
                "concurrency": c,
                "run": r_idx,
                "rps": res["rps"],
                "count": res["count"],
                "p50_ms": lat_dist.get(50, 0.0),
                "p90_ms": lat_dist.get(90, 0.0),
                "p95_ms": lat_dist.get(95, 0.0),
                "p99_ms": lat_dist.get(99, 0.0),
                "avg_ms": res["average"] / 1e6,
                "status_dist": res.get("statusCodeDistribution", {}),
            }
            c_runs.append(row)
            runs.append(row)
            print(f"[E6.1 ghz] c={c} run={r_idx}: rps={row['rps']:.1f}, p50={row['p50_ms']:.3f}ms, p99={row['p99_ms']:.3f}ms")

        summary.append({
            "concurrency": c,
            "rps_median": agg_stat([r["rps"] for r in c_runs])["median"],
            "rps_min": agg_stat([r["rps"] for r in c_runs])["min"],
            "rps_max": agg_stat([r["rps"] for r in c_runs])["max"],
            "p50_ms_median": agg_stat([r["p50_ms"] for r in c_runs])["median"],
            "p99_ms_median": agg_stat([r["p99_ms"] for r in c_runs])["median"],
        })
    return {"summary": summary, "runs": runs}


def bench_rate_limit_accuracy(go_client_dir: Path) -> dict:
    """Tests configured requests-per-minute (RATE_LIMIT=60) over 5 minutes (3 runs)."""
    compose_cmd(["up", "-d", "--force-recreate", "--no-deps", "admission"], timeout=60)
    # Wait for admission's 10s WaitForRedis + gRPC startup
    env = os.environ.copy()
    env["ADMISSION_RATE_LIMIT"] = "60"
    env["MONGO_HOST_PORT"] = os.environ.get("MONGO_HOST_PORT", "27018")
    subprocess.run(
        ["docker", "compose", "up", "-d", "--force-recreate", "--no-deps", "admission"],
        cwd=str(ROOT_DIR), env=env, check=True, capture_output=True, text=True, timeout=60,
    )
    time.sleep(13)

    # Use a tiny Go gRPC caller binary to hit localhost:9090 cleanly at 2 req/s (120 req/min > 60 RPM limit) for 5 min.
    caller_bin = go_client_dir / "adm_probe"
    runs = []
    for run_idx in range(1, 4):
        run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "ratelimit:e6-rl-org"], timeout=10)
        proc = subprocess.run(
            [str(caller_bin), "-mode=ratelimit", "-addr=localhost:9090", "-org=e6-rl-org", "-duration=300", "-interval_ms=500"],
            text=True, capture_output=True, check=True, timeout=340,
        )
        res = json.loads(proc.stdout)
        res["run"] = run_idx
        res["configured_rpm"] = 60
        res["expected_5min_admitted"] = 300
        runs.append(res)
        print(f"[E6.2 rate-limit] run={run_idx}: total={res['total']}, allowed={res['allowed']}, denied={res['denied']}, per_min={res['per_minute_allowed']}")

    # Boundary-burst check: 60 requests before window boundary + 60 right after.
    run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "ratelimit:e6-burst-org"], timeout=10)
    burst_proc = subprocess.run(
        [str(caller_bin), "-mode=burstprobe", "-addr=localhost:9090", "-org=e6-burst-org"],
        text=True, capture_output=True, check=True, timeout=120,
    )
    burst_probe = json.loads(burst_proc.stdout)
    print(f"[E6.2 boundary-burst] {burst_probe}")

    # Restore default RATE_LIMIT=100
    subprocess.run(
        ["docker", "compose", "up", "-d", "--force-recreate", "--no-deps", "admission"],
        cwd=str(ROOT_DIR), env=os.environ.copy() | {"MONGO_HOST_PORT": os.environ.get("MONGO_HOST_PORT", "27018")},
        check=True, capture_output=True, text=True, timeout=60,
    )
    time.sleep(13)
    return {
        "implementation_note": "admission/ratelimit/limiter.go is a fixed-window counter (INCR + EXPIRE 60), not a token bucket.",
        "configured_rpm": 60,
        "duration_minutes": 5,
        "runs": runs,
        "allowed_median": agg_stat([r["allowed"] for r in runs])["median"],
        "allowed_min": agg_stat([r["allowed"] for r in runs])["min"],
        "allowed_max": agg_stat([r["allowed"] for r in runs])["max"],
        "boundary_burst_probe": burst_probe,
    }


def bench_load_shedding(go_client_dir: Path) -> dict:
    """Tests active tasks vs max_inflight AND gRPC concurrency past max_inflight."""
    client = DaltClient()
    client.login()

    # Part A: Show what happens when creating/starting active tasks through controller (max_inflight=5).
    env = os.environ.copy()
    env["ADMISSION_MAX_INFLIGHT"] = "5"
    env["ADMISSION_RATE_LIMIT"] = "10000"
    env["MONGO_HOST_PORT"] = os.environ.get("MONGO_HOST_PORT", "27018")
    subprocess.run(
        ["docker", "compose", "up", "-d", "--force-recreate", "--no-deps", "admission"],
        cwd=str(ROOT_DIR), env=env, check=True, capture_output=True, text=True, timeout=60,
    )
    time.sleep(13)

    # Launch 8 concurrent scenarios (> MAX_INFLIGHT=5) via controller sequentially/concurrently.
    active_task_outcomes = []
    def start_one(i: int):
        try:
            s = client.create_scenario(
                name=f"E6-shed-scen-{i}",
                target_url="http://bench-target:8090/",
                duration_seconds=15,
                num_workers=1,
                load_profile={"type": "CONSTANT", "initialRps": 10, "targetRps": 10, "rampUpSeconds": 0},
            )
            client.start_scenario(s["id"])
            return {"idx": i, "allowed": True}
        except Exception as e:
            return {"idx": i, "allowed": False, "error": str(e)}

    with ThreadPoolExecutor(max_workers=8) as pool:
        active_task_outcomes = list(pool.map(start_one, range(8)))

    time.sleep(17)
    run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "loadtest:tasks", "loadtest:results"], timeout=10)

    # Part B: Push concurrent gRPC ValidateExecution RPCs past MAX_INFLIGHT=5 using adm_probe.
    caller_bin = go_client_dir / "adm_probe"
    shed_runs = []
    for run_idx in range(1, 4):
        proc = subprocess.run(
            [str(caller_bin), "-mode=shed", "-addr=localhost:9090", "-concurrency=100", "-duration=60"],
            text=True, capture_output=True, check=True, timeout=90,
        )
        res = json.loads(proc.stdout)
        res["run"] = run_idx
        res["max_inflight"] = 5
        health = client.session.get("http://localhost:8080/actuator/health", timeout=5)
        res["controller_health_status"] = health.status_code
        res["controller_health_body"] = health.json() if health.status_code == 200 else health.text
        shed_runs.append(res)
        print(f"[E6.3 shed] run={run_idx}: total={res['total']}, overload_rejected={res['overload_rejected']} ({res['overload_reject_rate_pct']:.2f}%), controller={res['controller_health_body']}")

    # Restore defaults
    subprocess.run(
        ["docker", "compose", "up", "-d", "--force-recreate", "--no-deps", "admission"],
        cwd=str(ROOT_DIR), env=os.environ.copy() | {"MONGO_HOST_PORT": os.environ.get("MONGO_HOST_PORT", "27018")},
        check=True, capture_output=True, text=True, timeout=60,
    )
    time.sleep(13)
    return {
        "max_inflight_configured": 5,
        "active_tasks_via_controller_8_concurrent": active_task_outcomes,
        "grpc_overload_runs": shed_runs,
        "overload_reject_rate_pct_median": agg_stat([r["overload_reject_rate_pct"] for r in shed_runs])["median"],
    }


def bench_leader_election() -> dict:
    """Runs 2 admission replicas (node A & B) sharing Redis lease key and kills the active leader 10 times."""
    # Pause the compose admission container temporarily so only our 2 tracked leader-election replicas contend.
    compose_cmd(["stop", "admission"])
    run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "DEL", "admission:leader:lease"], timeout=10)

    def start_adm(name: str):
        run_cmd(["docker", "rm", "-f", name], timeout=10)
        subprocess.run([
            "docker", "run", "-d", "--name", name,
            "--network", "dalt_loadtest-network",
            "--cpuset-cpus", "7",
            "-e", "REDIS_ADDR=redis:6379",
            "-e", "TLS_ENABLED=false",
            "-e", "AUTH_TOKEN_SECRET=default-dev-secret-change-me",
            "dalt-admission",
        ], check=True, capture_output=True, text=True, timeout=30)

    def redis_get_lease():
        r = run_cmd(["docker", "exec", "loadtest-redis", "redis-cli", "GET", "admission:leader:lease"], timeout=5)
        val = r.stdout.strip()
        return None if val in ("", "(nil)") else val

    # Start A first so A acquires lease; then start B as standby.
    start_adm("e6-adm-a")
    deadline = time.time() + 25
    uuid_a = None
    while time.time() < deadline:
        uuid_a = redis_get_lease()
        if uuid_a:
            break
        time.sleep(0.1)
    if not uuid_a:
        raise RuntimeError("node A failed to acquire initial leader lease")

    start_adm("e6-adm-b")
    time.sleep(12)  # wait for B's 10s WaitForRedis + standby loop

    current_leader_name = "e6-adm-a"
    current_leader_uuid = uuid_a
    standby_name = "e6-adm-b"
    trials = []

    try:
        for k in range(1, 11):
            t_kill = time.time()
            run_cmd(["docker", "kill", current_leader_name], timeout=10)

            # Poll Redis every 25ms until lease key changes to a new UUID!
            seen_uuids = set()
            new_uuid = None
            t_new = None
            overlap_detected = False

            poll_deadline = time.time() + 20.0
            while time.time() < poll_deadline:
                val = redis_get_lease()
                if val and val != current_leader_uuid:
                    seen_uuids.add(val)
                    if new_uuid is None:
                        new_uuid = val
                        t_new = time.time()
                        break
                time.sleep(0.025)

            failover_s = (t_new - t_kill) if t_new else None
            # Verify stability for 2.5s (no dual-leader flip-flop)
            stable_vals = set()
            for _ in range(25):
                v = redis_get_lease()
                if v:
                    stable_vals.add(v)
                time.sleep(0.1)
            if len(stable_vals) > 1:
                overlap_detected = True

            trials.append({
                "kill_index": k,
                "killed_container": current_leader_name,
                "old_uuid": current_leader_uuid,
                "new_leader_container": standby_name,
                "new_uuid": new_uuid,
                "failover_seconds": failover_s,
                "multiple_uuids_observed": overlap_detected,
            })
            print(f"[E6.4 leader] kill #{k} ({current_leader_name}): failover={failover_s:.3f}s, new_uuid={new_uuid}, overlap={overlap_detected}")

            # Restart killed node and wait >12s (10s WaitForRedis + ticker) before next kill.
            killed = current_leader_name
            current_leader_name = standby_name
            current_leader_uuid = new_uuid
            standby_name = killed
            start_adm(standby_name)
            time.sleep(13.0)
    finally:
        run_cmd(["docker", "rm", "-f", "e6-adm-a", "e6-adm-b"], timeout=15)
        compose_cmd(["start", "admission"])
        time.sleep(12.0)

    failovers = [t["failover_seconds"] for t in trials if t["failover_seconds"] is not None]
    f_agg = agg_stat(failovers)
    return {
        "kills": len(trials),
        "failover_seconds_median": f_agg["median"],
        "failover_seconds_min": f_agg["min"],
        "failover_seconds_max": f_agg["max"],
        "any_dual_leader_observed": any(t["multiple_uuids_observed"] for t in trials),
        "trials": trials,
    }


def build_go_probe(probe_dir: Path) -> None:
    probe_dir.mkdir(parents=True, exist_ok=True)
    go_code = '''package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"sync"
	"sync/atomic"
	"time"

	pb "admission/proto"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
)

func main() {
	mode := flag.String("mode", "ratelimit", "ratelimit or shed")
	addr := flag.String("addr", "localhost:9090", "grpc addr")
	org := flag.String("org", "e6-rl-org", "org id")
	durSec := flag.Int("duration", 60, "duration seconds")
	intervalMs := flag.Int("interval_ms", 500, "request interval ms for ratelimit")
	conc := flag.Int("concurrency", 100, "goroutines for shed")
	flag.Parse()

	conn, err := grpc.Dial(*addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		panic(err)
	}
	defer conn.Close()
	client := pb.NewAdmissionServiceClient(conn)

	if *mode == "burstprobe" {
		// Send 60 requests immediately (opens 60s fixed window), wait for Redis TTL expiry (~61s), then send 60 more.
		callOne := func(idx int) bool {
			ctx := metadata.AppendToOutgoingContext(context.Background(), "authorization", "Bearer default-dev-secret-change-me")
			resp, err := client.ValidateExecution(ctx, &pb.ExecutionRequest{
				OrgId:          *org,
				ScenarioId:     fmt.Sprintf("e6-bp-%d-%d", time.Now().UnixNano(), idx),
				Users:          10,
				Duration:       60,
				ApprovalStatus: "APPROVED",
			})
			return err == nil && resp.Allowed
		}
		w1Allowed := 0
		for i := 0; i < 65; i++ {
			if callOne(i) {
				w1Allowed++
			}
		}
		time.Sleep(61 * time.Second)
		w2Allowed := 0
		for i := 65; i < 130; i++ {
			if callOne(i) {
				w2Allowed++
			}
		}
		out, _ := json.Marshal(map[string]any{
			"window1_sent":    65,
			"window1_allowed": w1Allowed,
			"window2_sent":    65,
			"window2_allowed": w2Allowed,
		})
		fmt.Println(string(out))
		return
	}

	if *mode == "ratelimit" {
		total := 0
		allowed := 0
		denied := 0
		perMin := make([]int, (*durSec+59)/60)
		start := time.Now()
		deadline := start.Add(time.Duration(*durSec) * time.Second)
		ticker := time.NewTicker(time.Duration(*intervalMs) * time.Millisecond)
		defer ticker.Stop()

		i := 0
		for time.Now().Before(deadline) {
			<-ticker.C
			if time.Now().After(deadline) {
				break
			}
			i++
			minIdx := int(time.Since(start).Minutes())
			if minIdx >= len(perMin) {
				minIdx = len(perMin) - 1
			}
			ctx := metadata.AppendToOutgoingContext(context.Background(), "authorization", "Bearer default-dev-secret-change-me")
			resp, err := client.ValidateExecution(ctx, &pb.ExecutionRequest{
				OrgId:          *org,
				ScenarioId:     fmt.Sprintf("e6-rl-%d-%d", time.Now().UnixNano(), i),
				Users:          10,
				Duration:       60,
				ApprovalStatus: "APPROVED",
			})
			total++
			if err == nil && resp.Allowed {
				allowed++
				perMin[minIdx]++
			} else {
				denied++
			}
		}
		out, _ := json.Marshal(map[string]any{
			"total":              total,
			"allowed":            allowed,
			"denied":             denied,
			"per_minute_allowed": perMin,
		})
		fmt.Println(string(out))
		return
	}

	var total, allowed, overloadRejected, otherDenied, rpcErr atomic.Int64
	var seq atomic.Int64
	stopAt := time.Now().Add(time.Duration(*durSec) * time.Second)
	var wg sync.WaitGroup
	for g := 0; g < *conc; g++ {
		wg.Add(1)
		go func(gid int) {
			defer wg.Done()
			for time.Now().Before(stopAt) {
				id := seq.Add(1)
				ctx := metadata.AppendToOutgoingContext(context.Background(), "authorization", "Bearer default-dev-secret-change-me")
				resp, err := client.ValidateExecution(ctx, &pb.ExecutionRequest{
					OrgId:          fmt.Sprintf("e6-shed-org-%d", id),
					ScenarioId:     fmt.Sprintf("e6-shed-scen-%d-%d", time.Now().UnixNano(), id),
					Users:          10,
					Duration:       60,
					ApprovalStatus: "APPROVED",
				})
				total.Add(1)
				if err != nil {
					rpcErr.Add(1)
				} else if resp.Allowed {
					allowed.Add(1)
				} else if resp.Reason == "system overloaded" {
					overloadRejected.Add(1)
				} else {
					otherDenied.Add(1)
				}
			}
		}(g)
	}
	wg.Wait()
	tot := total.Load()
	rej := overloadRejected.Load()
	rejPct := 0.0
	if tot > 0 {
		rejPct = float64(rej) / float64(tot) * 100.0
	}
	out, _ := json.Marshal(map[string]any{
		"total":                    tot,
		"allowed":                  allowed.Load(),
		"overload_rejected":        rej,
		"other_denied":             otherDenied.Load(),
		"rpc_errors":               rpcErr.Load(),
		"overload_reject_rate_pct": rejPct,
	})
	fmt.Println(string(out))
}
'''
    (probe_dir / "go.mod").write_text(
        "module admprobe\n\ngo 1.22\n\nrequire (\n\tadmission v0.0.0\n\tgoogle.golang.org/grpc v1.62.0\n)\n\nreplace admission => ../../../admission\n"
    )
    (probe_dir / "main.go").write_text(go_code)
    subprocess.run(["go", "mod", "tidy"], cwd=str(probe_dir), check=True)
    subprocess.run(["go", "build", "-o", str(probe_dir / "adm_probe"), "."],
                   cwd=str(probe_dir), check=True)


def main() -> None:
    out_dir = get_results_dir()
    env = collect_environment()

    probe_dir = ROOT_DIR / "bench" / "tools" / "adm-probe"
    build_go_probe(probe_dir)

    print("[E6] Part 1: gRPC latency and max throughput (ghz)...")
    grpc_res = bench_grpc_throughput()

    print("[E6] Part 2: Rate-limit accuracy (5 min x 3 runs)...")
    rl_res = bench_rate_limit_accuracy(probe_dir)

    print("[E6] Part 3: Load shedding (max_inflight)...")
    shed_res = bench_load_shedding(probe_dir)

    print("[E6] Part 4: Leader election (10 leader kills)...")
    leader_res = bench_leader_election()

    write_json(out_dir / "e6_admission.json", {
        "environment": env,
        "grpc": grpc_res,
        "rate_limit": rl_res,
        "load_shedding": shed_res,
        "leader_election": leader_res,
    })
    write_csv(out_dir / "e6_grpc.csv", grpc_res["summary"])
    write_csv(out_dir / "e6_leader_election.csv", leader_res["trials"])
    print("[E6] Done.")


if __name__ == "__main__":
    main()
