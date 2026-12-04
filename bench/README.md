# D.A.L.T Benchmark Report & Resume Evidence

This document records reproducible, honest benchmark results for **D.A.L.T** (`Spring Boot 3.2 / Java 17` control plane, `Go 1.22` gRPC admission service, `Rust/Tokio` workers, `Redis 7`, `MongoDB 7`), measured in [`bench/results/20261203_185941/`](./results/20261203_185941/) following the Phase 0 measurement audit in [`bench/AUDIT.md`](./AUDIT.md).

> **Scope note:** Phase 0 (Audit + open-loop/CO fixes), Phase 1 (Target Ceiling Baseline), and Phase 2 experiments **E1–E4** completed with 3 repeats x 60s (first 10s warm-up excluded) and saved raw JSON/CSV artifacts. **E5–E8** scripts are implemented in [`bench/`](./) and [`run_all.sh`](./run_all.sh), and were **not executed** yet (stopped after E4); no claims are made for unexecuted suites.

---

## Verified Claims (Google XYZ Format)

Ready-to-defend resume bullets formatted using **Accomplished [X] as measured by [Y], by doing [Z]**, backed strictly by saved script outputs in [`bench/results/20261203_185941/`](./results/20261203_185941/):

1. **High-Throughput Open-Loop Worker Engine (E1):**  
   *Sustained **29,999.7 RPS** per single-vCPU load generator worker with **0.00% errors** and **2.45 ms p99** latency (**0.94 ms p50**, **29.86 ms p99.9**) at **56.3% CPU** and **40.7 MiB RAM**, by replacing closed-loop `governor` task pools with an open-loop `spawn_blocking` nanosecond schedule pacer and lock-free `HdrHistogram` pipeline in Rust/Tokio.*  
   - **Conditions:** `1` worker container (`cpuset 8-11`, `1.0 vCPU`, `512 MiB`), `CONSTANT` profile, 3x60s runs (10–60s steady-state) against an isolated 3-core Go target (`bench-target` ceiling **279,255.8 RPS**); warmed connection ramp stepping 1K→30K (collapsed at `40K`). Source: [`e1_single_worker.csv`](./results/20261203_185941/e1_single_worker.csv).

2. **Near-Linear Horizontal Scaling (E2):**  
   *Scaled aggregate HTTP load generation nearly 4x to **59,789.0 sustained RPS** (**99.65% scaling efficiency**, **0.00% errors**, **3.55 ms p99**, **1.74% median controller CPU**), by partitioning target profiles across 4 pinned Rust worker containers orchestrated via Redis task queues.*  
   - **Conditions:** `1`, `2`, `4` worker containers at `15,000 RPS/worker` (1.0 vCPU & 512 MiB per worker) across 3x60s steady-state runs on a 12-core Apple M4 Pro (7.65 GiB Docker Linux VM). 8 workers peaked briefly at `110,008 req/s` (`s=2`) before CPU oversubscription + cold connection pool churn crashed the Docker VM. Source: [`e2_scaling.csv`](./results/20261203_185941/e2_scaling.csv), [`e2_w8_crash_trace.json`](./results/20261203_185941/e2_w8_crash_trace.json).

3. **Coordinated-Omission-Corrected Telemetry Accuracy (Phase 0 + E3):**  
   *Eliminated coordinated omission and cross-run metric corruption—matching `oha --latency-correction` within **+0.02% RPS**, **+0.05% p50** (`51.17 ms` vs `51.14 ms`), **+1.67% p99** (`53.60 ms` vs `52.72 ms`), and **-0.03% p99.9** (`56.16 ms` vs `56.18 ms`) at **2,000 RPS** over a **50 ms** injected-latency target—by timestamping requests from intended send time, capturing errors in `V2Deflate` `HdrHistogram` snapshots, and losslessly merging histograms across workers in the Spring Boot control plane.*  
   - **Conditions:** 3x60s steady-state (10–60s) comparison on 1 worker vs `oha` against `bench-target` configured with `FIXED_LATENCY_MS=50`. Source: [`e3_accuracy.csv`](./results/20261203_185941/e3_accuracy.csv).

4. **Dynamic Load Profile Pacing Fidelity (E4):**  
   *Engineered sub-0.05% rate-tracking error across dynamic **Ramp-Up** (**0.029% MAPE**), **Spike** (**0.047% MAPE**), and **Burst** (**0.018% MAPE**) traffic profiles over 60-second runs, by replacing coarse 200 ms rate-limiter bucket swaps with continuous `f64`-nanosecond pacer intervals and fractional overshoot carryover across second boundaries.*  
   - **Conditions:** 1 worker, 3x60s per profile (`0–59s` per-second planned vs actual RPS; `83,099–83,100` ramp reqs, `66,000` spike reqs, `53,000` burst reqs). Source: [`e4_profiles.csv`](./results/20261203_185941/e4_profiles.csv).

---

## Claims I Cannot Make

- **"Generates / sustains 100K+ RPS":** **Not supported by data.** On this 12-core / 7.65 GiB Docker VM host, the highest stable 3-run median is **59,789.0 RPS** (4 workers x 15K RPS). An 8-worker run targeting 120K RPS only burst briefly (`110,008 req/s` at `s=2` in [`e2_w8_crash_trace.json`](./results/20261203_185941/e2_w8_crash_trace.json)) before collapsing and crashing the Docker Desktop VM under CPU/memory exhaustion.
- **"30K RPS on cold-start per worker":** **Failed when un-warmed.** While a single warmed worker stepped through 1K→30K held **29,999.7 RPS** in E1, cold-starting directly at `30,000 RPS/worker` in E2 collapsed to median **9,870.4 RPS** (`w=1`) and **1,911.4 RPS** (`w=2`, `75.60%` errors) due to `max_idle_connections = 100` connection-pool thrashing ([`e2_scaling_cold30k.csv`](./results/20261203_185941/e2_scaling_cold30k.csv)).
- **Control-plane WebSocket fanout ceiling (E5), Go Admission throughput/rate-limit accuracy/failover time (E6), Chaos recovery times (E7), and 30-minute soak stability (E8):** **Not yet executed** in this benchmark session; no numbers can be claimed for E5–E8 until their scripts are run and saved in `bench/results/`.
- **Full-response HTTP body throughput / end-to-end TLS payload transfer:** `worker/src/engine.rs` returns on response status headers without draining the HTTP response body (`bench-target` returns HTTP `200 OK` with empty body).

---

## Environment & Test Methodology

Captured automatically in [`e1_single_worker.json`](./results/20261203_185941/e1_single_worker.json), [`e3_accuracy.json`](./results/20261203_185941/e3_accuracy.json), [`e4_profiles.json`](./results/20261203_185941/e4_profiles.json), and [`phase1_baseline.json`](./results/20261203_185941/phase1_baseline.json):

- **Host Machine:** Apple M4 Pro (12 logical ARM64 cores), `24.0 GiB` RAM, macOS `26.3.1` (Darwin kernel `25.3.0`)
- **Container Runtime:** Docker `28.3.2` (`Docker Compose v2.38.2-desktop.1`), Linux VM allocated `12 vCPU` / `7.65 GiB` (`8,217,751,552 bytes`)
- **Git Commits:** `a829a722` (Phase 1) / `a8958c1a` (E1–E3) / `a67983af` (E4 — modified working tree with benchmark harness and Phase 0 audit fixes only)
- **Protocol:** Each configuration runs **3 times** for **60 seconds**; the **first 10 seconds** are discarded as warm-up (`10–60s` steady-state), reporting **median (min–max)**. Worker latencies are merged losslessly from per-second Base64 `HdrHistogram` `V2Deflate` snapshots using [`bench/tools/hdr-merge`](./tools/hdr-merge/).
- **CPU Pinning (`cpuset`) & Resource Limits (`docker-compose.yml`):**

| Service | Container | `cpuset` | CPU Quota | Memory Limit |
|---------|-----------|----------|-----------|--------------|
| Controlled Target (Go `net/http`) | `loadtest-bench-target` | `0-2` | Unlimited (3 pinned cores) | `512 MiB` (Phase 1, E1) / `2048 MiB` (E2–E4) |
| Redis 7 | `loadtest-redis` | `3` | Unlimited (1 pinned core) | `512 MiB` |
| Control Plane (Java 17) | `loadtest-controller` | `4-5` | Unlimited (2 pinned cores) | `1536 MiB` (`-Xmx1024m`) |
| MongoDB 7 | `loadtest-mongodb` | `6` | Unlimited (1 pinned core) | `1024 MiB` |
| Admission Service (Go 1.22) | `loadtest-admission` | `7` | Unlimited (1 pinned core) | `256 MiB` |
| Load Worker(s) (Rust/Tokio) | `dalt-worker-*` | `8-11` (shared pool) | `1.0 vCPU` per worker | `512 MiB` per worker |

---

## Experiment Results

### Phase 1 — Controlled Target Ceiling Baseline

Independent baseline via [`oha` (`--no-tui`)](./tools/oha-runner/) hitting [`bench-target`](./target/) (Go `net/http`, `GOMAXPROCS=3`, `FIXED_LATENCY_MS=0`, `ERROR_RATE=0`), 3x(10s warmup + 50s measured):

| Connections | RPS Median (Min–Max) | Success Rate | p50 (ms) | p95 (ms) | p99 (ms) (Min–Max) | p99.9 (ms) | Target CPU Median |
|------------:|----------------------|-------------:|---------:|---------:|--------------------|-----------:|------------------:|
| `200` | **272,914.0** (271,270.7–273,767.3) | 100.0% | 0.583 | 1.803 | 2.883 (2.878–2.980) | 4.768 | 283.1% |
| `400` | **279,255.8** (277,643.3–281,992.0) | 100.0% | 1.346 | 2.656 | 3.748 (3.725–4.157) | 7.019 | 297.7% |

*Raw data:* [`phase1_baseline.csv`](./results/20261203_185941/phase1_baseline.csv), [`phase1_baseline_runs.csv`](./results/20261203_185941/phase1_baseline_runs.csv), [`phase1_baseline.json`](./results/20261203_185941/phase1_baseline.json).  
*Conclusion:* `bench-target` sustains ~**279K RPS** (>9x single-worker ceiling and >4.6x 4-worker load), guaranteeing the target is not the bottleneck.

---

### E1 — Single-Worker Throughput Ceiling (1 vCPU)

Single Rust worker (`1.0 vCPU`, `512 MiB`), `CONSTANT` profile stepped sequentially, 3x60s runs (10–60s steady-state, CO-corrected):

![E1 Single-Worker Ceiling](./results/20261203_185941/charts/e1_single_worker.png)

| Target RPS | Achieved RPS Median (Min–Max) | % of Target | p50 (ms) | p95 (ms) | p99 (ms) (Min–Max) | p99.9 (ms) | Error % Median (Range) | Worker CPU % Median | Worker Mem Max Median |
|-----------:|-------------------------------|------------:|---------:|---------:|--------------------|-----------:|------------------------|--------------------:|----------------------:|
| `1,000` | 1,000.04 (1,000.00–1,000.04) | 100.00% | 1.280 | 1.932 | 2.361 (1.765–2.771) | 7.847 | 0.00% | 13.41% | 8.32 MiB |
| `2,000` | 1,999.98 (1,999.96–2,000.04) | 100.00% | 0.792 | 1.181 | 1.994 (1.936–2.401) | 5.007 | 0.00% | 18.87% | 9.57 MiB |
| `5,000` | 5,000.12 (5,000.10–5,000.12) | 100.00% | 0.834 | 1.372 | 2.575 (2.489–2.847) | 13.615 | 0.00% | 27.82% | 13.45 MiB |
| `10,000` | 10,000.00 (9,999.80–10,000.02) | 100.00% | 0.837 | 1.458 | 3.013 (2.709–3.047) | 6.719 | 0.00% | 38.41% | 12.63 MiB |
| `15,000` | 14,999.74 (14,999.70–15,000.08) | 100.00% | 0.854 | 1.551 | 3.747 (3.575–4.029) | 13.599 | 0.00% | 43.30% | 24.15 MiB |
| `20,000` | 20,000.08 (19,999.66–20,000.42) | 100.00% | 0.874 | 1.508 | 2.935 (2.931–81.855) | 9.591 | 0.00% | 47.31% | 22.87 MiB |
| `30,000` | **29,999.66** (29,999.46–29,999.88) | **100.00%** | **0.936** | **1.435** | **2.453** (2.249–99.711) | **29.855** | **0.00%** | **56.27%** | **40.67 MiB** |
| `40,000` (Knee) | **4,255.30** (1,332.37–11,848.92) | **10.64%** | 1.227 | 66,093.06 | 72,613.89 (63,668.22–98,041.86) | 74,842.11 | 11.88% (2.33%–77.14%) | 95.65% | **512.00 MiB** |

*Raw data:* [`e1_single_worker.csv`](./results/20261203_185941/e1_single_worker.csv), [`e1_single_worker_runs.csv`](./results/20261203_185941/e1_single_worker_runs.csv), [`e1_single_worker.json`](./results/20261203_185941/e1_single_worker.json).  
*Knee analysis:* One worker meets 100% of target through **30,000 RPS**, then suffers catastrophic collapse at **40,000 RPS**: socket churn above `max_idle_connections = 100` (`Timeout` + `ConnectionError`) backlogs the 50,000-slot open-loop `in_flight` pool, pinning CPU at `95.65%`–`103.09%`, hitting the `512 MiB` memory limit, and inflating CO-corrected `p99` to `72.6 s`.

---

### E2 — Horizontal Scaling (`15,000 RPS / worker` Operating Point)

Scaled worker replicas inside `cpuset 8-11` at `15,000 RPS/worker` (chosen after cold-start `30,000 RPS/worker` collapsed on un-warmed connection pools):

![E2 Horizontal Scaling](./results/20261203_185941/charts/e2_scaling.png)

| Workers | Target Total RPS | Achieved RPS Median (Min–Max) | Scaling Eff. Median | p95 (ms) | p99 (ms) (Min–Max) | p99.9 (ms) (Min–Max) | Error % | Worker CPU Sum % | Target CPU % | Redis CPU % | Ctrl CPU % |
|--------:|-----------------:|-------------------------------|--------------------:|---------:|--------------------|---------------------:|--------:|-----------------:|-------------:|------------:|-----------:|
| `1` | `15,000` | 14,999.70 (14,999.66–14,999.98) | 100.00% | 1.492 | 2.399 (2.323–2.407) | 5.543 (5.239–8.107) | 0.00% | 43.47% | 56.72% | 0.70% | 4.21% |
| `2` | `30,000` | 29,986.29 (29,974.14–29,998.82) | 99.95% | 1.522 | 2.595 (2.405–2.627) | 27.999 (4.859–38.783) | 0.00% | 83.76% | 90.82% | 0.59% | 2.43% |
| `4` | `60,000` | **59,789.02** (59,491.78–59,805.87) | **99.65%** | **1.506** | **3.547** (2.389–4.075) | **50.623** (4.603–96.383) | **0.00%** | **117.64%** | **110.85%** | **0.36%** | **1.74%** |

*Additional E2 findings (recorded verbatim):*
- **Cold-Start `30,000 RPS/worker` Failure ([`e2_scaling_cold30k.csv`](./results/20261203_185941/e2_scaling_cold30k.csv)):** `w=1` (`30K`) dropped to median **9,870.41 RPS** (`1,207.76–9,933.20`, p99 `58,294.27 ms`, err `2.65%`–`58.24%`, mem `512.0 MiB`); `w=2` (`60K`) collapsed to median **1,911.42 RPS** (`1,903.34–2,037.48`, `3.19%` efficiency, p99 `106,692.61 ms`, err `75.60%`, mem `1,023.9 MiB`).
- **8-Worker Saturation & Host VM Crash ([`e2_w8_crash_trace.json`](./results/20261203_185941/e2_w8_crash_trace.json)):** At `w=8` targeting `120,000 RPS` on 4 shared worker cores (`cpuset 8-11`), Redis/Mongo trace captured `86,742` (`s=0`), `108,254` (`s=1`), **110,008** (`s=2`), `99,751` (`s=3`), and `97,005` (`s=4`) req/s (`111,911 RPS` transient peak noted before run loss) before stalling to `<1,600 req/s` by `s=8` and crashing the 7.65 GiB Docker Desktop VM (`16` workers unsupported on this host).
- *Raw data:* [`e2_scaling.csv`](./results/20261203_185941/e2_scaling.csv), [`e2_scaling_runs.csv`](./results/20261203_185941/e2_scaling_runs.csv), [`e2_scaling.json`](./results/20261203_185941/e2_scaling.json).

---

### E3 — Accuracy Cross-Check vs `oha` (`50 ms` Fixed Target Latency @ `2,000 RPS`)

Steady-state (`10–60s` of 60s runs, 3 repeats each) comparing D.A.L.T (1 worker) vs [`oha --latency-correction`](./tools/oha-runner/):

![E3 Accuracy Cross-Check](./results/20261203_185941/charts/e3_accuracy.png)

| Metric | D.A.L.T Median (Min–Max) | `oha` Median (Min–Max) | Deviation (%) |
|--------|--------------------------|------------------------|--------------:|
| **Achieved RPS** | 2,000.00 (1,999.92–2,000.04) | 1,999.62 (1,999.57–1,999.64) | **+0.019%** |
| **p50 (ms)** | 51.167 (51.039–51.167) | 51.139 (51.124–51.163) | **+0.055%** |
| **p90 (ms)** | 52.127 (52.063–52.159) | 52.046 (52.032–52.053) | **+0.155%** |
| **p95 (ms)** | 52.287 (52.223–52.415) | 52.193 (52.163–52.203) | **+0.180%** |
| **p99 (ms)** | 53.599 (53.215–54.047) | 52.717 (52.445–52.753) | **+1.673%** |
| **p99.9 (ms)** | 56.159 (55.263–56.991) | 56.176 (54.388–57.191) | **-0.031%** |
| **Mean (ms)** | 51.295 (51.198–51.319) | 51.119 (51.067–51.141) | **+0.344%** |
| **Error Rate (%)** | 0.00% (0.00–0.00) | 0.00% (0.00–0.00) | **0.000%** |

*Raw data:* [`e3_accuracy.csv`](./results/20261203_185941/e3_accuracy.csv), [`e3_accuracy_runs.csv`](./results/20261203_185941/e3_accuracy_runs.csv), [`e3_accuracy.json`](./results/20261203_185941/e3_accuracy.json).

---

### E4 — Load Profile Fidelity (Ramp-Up, Spike, Burst)

Planned RPS vs achieved per-second RPS across 3x60s runs per profile on 1 worker:

![E4 Load Profile Fidelity](./results/20261203_185941/charts/e4_profiles.png)

| Profile | Parameters | MAPE `0–59s` Median (Min–Max) | MAPE `10–59s` Median (Min–Max) | Total Requests (`0–59s`) Across 3 Runs |
|---------|------------|------------------------------:|-------------------------------:|---------------------------------------:|
| `ramp_up` | `200 → 2,000` over `40s`, hold `20s` | **0.029%** (0.009%–0.031%) | **0.034%** (0.010%–0.038%) | `83,099` / `83,100` / `83,100` |
| `spike` | `200 → 2,000 → 200` over `60s` | **0.047%** (0.034%–0.101%) | **0.039%** (0.033%–0.115%) | `66,000` / `66,000` / `66,000` |
| `burst` | `200` base; `2,000` (`s10–19`), `2,500` (`s35–44`) | **0.018%** (0.006%–0.021%) | **0.022%** (0.007%–0.026%) | `53,000` / `53,000` / `53,000` |

*Raw data:* [`e4_profiles.csv`](./results/20261203_185941/e4_profiles.csv), [`e4_profiles_timeseries.csv`](./results/20261203_185941/e4_profiles_timeseries.csv), [`e4_profiles.json`](./results/20261203_185941/e4_profiles.json).

---

### E5–E8 Status (Implemented, Not Yet Executed)

| Experiment | Script | Status in This Session |
|------------|--------|------------------------|
| **E5 — Control Plane Cost** (`1/10/100` WS fanout, heap/GC, Redis depth, Mongo write rate, WS delay) | [`bench/e5_control_plane.py`](./e5_control_plane.py) | Not executed (cancelled before completion per user request) |
| **E6 — Go Admission Control** (`ghz` gRPC latency, 5-min limiter accuracy, load shedding, 10x leader kill) | [`bench/e6_admission.py`](./e6_admission.py) | Not executed |
| **E7 — Failure Behavior** (worker kill, Redis restart, controller restart mid-test) | [`bench/e7_failures.py`](./e7_failures.py) | Not executed |
| **E8 — 30-Minute Soak** (70% ceiling memory growth, latency drift, errors) | [`bench/e8_soak.py`](./e8_soak.py) | Not executed |

---

## Limitations and Bottlenecks Found

Per the honest reporting rules, **product/tuning bugs were left untouched** (only measurement pipeline fixes and minimal boot/wiring fixes recorded in [`bench/AUDIT.md`](./AUDIT.md) were applied):

1. **Small HTTP Idle Connection Pool (`worker/src/config.rs`):** `http.max_idle_connections` defaults to `100`. Above `15K RPS` cold-start or `40K RPS` warmed, opening/closing excess ephemeral TCP sockets triggers `ConnectionError` / `Timeout` bursts and swells the 50,000-slot `in_flight` Tokio set until hitting the `512 MiB` worker memory limit.
2. **Response Headers-Only Latency (`worker/src/engine.rs`):** `send_request` returns immediately after receiving HTTP headers without reading the response body (`res.bytes().await`), measuring TTFB/header latency rather than full body transfer.
3. **At-Most-Once Worker->Redis->Mongo Delivery (`worker/src/worker.rs`, `RedisQueueService.java`):** Workers push 1-second batches via fire-and-forget `tokio::spawn` `RPUSH`, and the controller pops `100` items every `500 ms` (200 batches/s ceiling) via destructive `LPOP` with no consumer-group ACK/retry; crashes or restarts drop queued windows.
4. **Go Admission Service Product Bugs (documented in [`bench/AUDIT.md`](./AUDIT.md), unbenchmarked in E6):**
   - `ratelimit/limiter.go`: fixed-window `INCR` + `EXPIRE 60` (2x boundary burst), not a token bucket.
   - `dedupe/idempotency.go`: uses `req.ScenarioId` with `TTL = 0` (permanent), so re-running any scenario short-circuits at `Seen` and bypasses rate-limit/policy checks.
   - `shed/backpressure.go`: tracks synchronous gRPC RPC concurrency in process-local memory rather than active load-test tasks across replicas/Redis.
   - `lifecycle/readiness.go`: calls `GET "ping"` instead of Redis `PING`, forcing a 10s wait on every admission startup; `RequireApproval` policy rule is wired out in `grpc/server.go`.
5. **Single-Host Docker Desktop Constraints:** 7.65 GiB Linux VM RAM + 4 pinned worker cores (`cpuset 8-11`) saturated beyond 4 active workers (8 workers caused 2:1 CPU oversubscription and VM crash at 120K target RPS).

---

## Reproducing Everything

```bash
# Requires Docker Desktop (allocated >=8 GiB RAM recommended), Python 3.9+, Rust toolchain, and Go 1.22+
# Note: host port 27017 is overridden via MONGO_HOST_PORT=27018 if another local MongoDB is running
MONGO_HOST_PORT=27018 bash bench/run_all.sh
```

Individual suites can also be run against an existing `BENCH_RESULTS_DIR`:

```bash
export BENCH_RESULTS_DIR="$(pwd)/bench/results/$(date +%Y%m%d_%H%M%S)"
export MONGO_HOST_PORT=27018
python3 bench/phase1_baseline.py
python3 bench/e1_single_worker.py
python3 bench/e2_scaling.py
python3 bench/e3_accuracy.py
python3 bench/e4_profiles.py
python3 bench/generate_charts.py
```
