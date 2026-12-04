# D.A.L.T: Distributed API Load Testing & Observability Platform

A distributed HTTP load testing and real-time observability platform built with Spring Boot 3.2, Go gRPC admission control, Rust/Tokio open-loop workers, Redis 7, and MongoDB 7.

> **Benchmark highlights (verified in [`bench/results/20261203_185941/`](./bench/results/20261203_185941/)):** **29,999.7 RPS** per single-vCPU Rust worker (`2.45 ms` p99, `0.00%` errors), **59,789.0 sustained RPS** across 4 workers (**99.65%** scaling efficiency), **<0.05% MAPE** on dynamic profiles, and **±1.67% p99** latency parity against `oha --latency-correction`. Full evidence, methodology, charts, and known bottlenecks live in [`bench/README.md`](./bench/README.md).

![Build Status](https://img.shields.io/badge/build-passing-brightgreen)
![License](https://img.shields.io/badge/license-MIT-blue)
![Java](https://img.shields.io/badge/Java-17-orange)
![Rust](https://img.shields.io/badge/Rust-1.80%2B-red)
![Go](https://img.shields.io/badge/Go-1.22-blue)
![React](https://img.shields.io/badge/React-18-blue)

## Table of Contents
- [Features](#features)
- [Architecture](#architecture)
- [Benchmarks & Resume Highlights (Google XYZ Formula)](#benchmarks--resume-highlights-google-xyz-formula)
- [Tech Stack](#tech-stack)
- [Quick Start](#quick-start)
- [Load Profiles](#load-profiles)
- [Admission Control (Go)](#admission-control-go)
- [Security Configurations](#security-configurations)
- [Development](#development)
- [Deployment](#deployment)

## Features

### Core Capabilities
- **Distributed Load Generation**: Horizontally scalable Rust workers generating high-throughput HTTP requests.
- **Dynamic Load Profiles**: Support for Constant, Ramp-up, Burst, and Spike traffic pattern simulations.
- **Real-Time Observability**: Live latency distribution, throughput, error-tracking, and system health stats.
- **Go Admission Control Service**: Features payload validation, token-bucket rate limiting, active request shedding, idempotency checks, and Redis distributed lease-lock leader election.
- **Security & Access Control**: Secure BCrypt-based authentication, restricted Actuator metrics exposure, and dynamic TLS verification bypass (`ignoreTlsErrors`).
- **Real-Time WebSocket Streaming**: Instantaneous metric updates on the React-based DevOps dashboard.

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                        React Dashboard                       │
│          (Real-time Charts • Scenario Management)            │
└────────────────┬────────────────────────────────────────────┘
                 │ HTTP/WebSocket
                 ▼
┌─────────────────────────────────────────────────────────────┐
│              Spring Boot Control Plane (8080)                │
│  • Scenario Orchestration    • Metrics Aggregation          │
│  • Worker Coordination       • Security (BCrypt)            │
│  • SLA Monitoring           • WebSocket Streaming           │
└───────┬──────────────────────┬──────────────────────┬───────┘
        │                      │                      │
        │ Redis Pub/Sub        │ MongoDB              │ gRPC
        │                      │                      │
        ▼                      ▼                      ▼
┌──────────────────┐  ┌────────────────────┐  ┌────────────────────┐
│  Redis (6379)    │  │  MongoDB (27017)   │  │ Go Admission (9090)│
│  • Task Queue    │  │  • Scenarios       │  │ • Rate Limiting    │
│  • Result Queue  │  │  • Metrics         │  │ • Request Shedding │
│  • Heartbeats    │  │  • Analytics       │  │ • Leader Lease     │
└────────┬─────────┘  └────────────────────┘  └────────────────────┘
         │
         │ Task Distribution
         │
    ┌────┴────┬────────┬────────┬────────┐
    ▼         ▼        ▼        ▼        ▼
┌────────┐ ┌────────┐ ┌────────┐ ... [N Workers]
│Worker 1│ │Worker 2│ │Worker N│
│(Rust)  │ │(Rust)  │ │(Rust)  │
│30K RPS*│ │30K RPS*│ │30K RPS*│
└────────┘ └────────┘ └────────┘
```
<sub>*Verified single-vCPU ceiling: `29,999.7 RPS` (warmed, 0% err) / `15,000 RPS/worker` cold-start safe band across 4 workers (`59,789.0 RPS`, 99.65% efficiency); see [`bench/README.md`](./bench/README.md).</sub>

## Benchmarks & Resume Highlights (Google XYZ Formula)

All figures below come directly from saved 3x60s runs (first 10s warm-up excluded, CO-corrected `HdrHistogram`) on an Apple M4 Pro (12 cores, 7.65 GiB Docker Linux VM, disjoint `cpuset` pinning) against an isolated 3-core Go `net/http` target peaking at **279,255.8 RPS**. See [`bench/README.md`](./bench/README.md) and [`bench/AUDIT.md`](./bench/AUDIT.md) for raw CSV/JSON outputs, methodology, unexecuted tests (`E5–E8`), and product limitations.

### Resume Bullets (Google XYZ: Accomplished [X] as measured by [Y], by doing [Z])

- **Distributed Worker Throughput:** Sustained **59,789.0 RPS** across **4** single-vCPU Rust workers at **99.65% linear scaling efficiency** (**0.00% errors**, **3.55 ms p99**, **1.74% controller CPU**) and **29,999.7 RPS** per worker (**2.45 ms p99**, **56.3% CPU**, **40.7 MiB RAM**), by replacing closed-loop `governor` task pools with a `spawn_blocking` `f64`-nanosecond open-loop pacer and Redis work distribution. *(E1 & E2)*
- **Coordinated-Omission Measurement Accuracy:** Matched `oha --latency-correction` within **+0.02% throughput** (`2,000.00` vs `1,999.62 RPS`), **+0.05% p50** (`51.17` vs `51.14 ms`), **+1.67% p99** (`53.60` vs `52.72 ms`), and **-0.03% p99.9** (`56.16` vs `56.18 ms`) against a **50 ms** fixed-delay target, by measuring from intended send time, encoding error/timeout samples, and merging Base64 `HdrHistogram` `V2Deflate` snapshots losslessly in the Java control plane. *(Phase 0 & E3)*
- **Dynamic Traffic Profile Precision:** Delivered **0.029% MAPE** on `Ramp-Up`, **0.047% MAPE** on `Spike`, and **0.018% MAPE** on `Burst` 60-second profiles (`0–59s` per-second tracking across 3 runs each), by eliminating 200 ms rate-limiter bucket resets in favor of continuous rate recalculation with fractional overshoot carryover. *(E4)*

### Verified Results Summary

| Experiment | Scope & Setup | Verified Result (Median, Min–Max across 3x60s Runs) | Data |
|------------|---------------|-----------------------------------------------------|------|
| **Phase 1 — Target Ceiling** | Go `bench-target` (`3` cores), `oha` (`c=400`, 50s steady) | **279,255.8 RPS** (`277,643.3–281,992.0`), p99 **3.75 ms**, **0.00%** err | [`phase1_baseline.csv`](./bench/results/20261203_185941/phase1_baseline.csv) |
| **E1 — Single-Worker Ceiling** | `1` Rust worker (`1 vCPU`, `512 MiB`), `1K→40K` | Ceiling **29,999.7 RPS** (`0.00%` err, p99 **2.45 ms**, `40.7 MiB`); collapses at `40K` (`4,255.3 RPS`, `11.88%` err) | [`e1_single_worker.csv`](./bench/results/20261203_185941/e1_single_worker.csv) |
| **E2 — Horizontal Scaling** | `1 / 2 / 4` workers @ `15K RPS/worker` (`cpuset 8-11`) | `w=4`: **59,789.0 RPS** (`99.65%` eff., p99 **3.55 ms**, `0.00%` err); `w=8` crashed Docker VM after `110,008 req/s` burst | [`e2_scaling.csv`](./bench/results/20261203_185941/e2_scaling.csv) |
| **E3 — Accuracy vs `oha`** | `2,000 RPS`, `50 ms` injected target delay | **+0.02%** RPS, **+0.05%** p50, **+0.18%** p95, **+1.67%** p99, **-0.03%** p99.9 vs `oha` | [`e3_accuracy.csv`](./bench/results/20261203_185941/e3_accuracy.csv) |
| **E4 — Profile Fidelity** | `ramp_up`, `spike`, `burst` (`60s`, per-second) | MAPE **0.029%** (`ramp_up`), **0.047%** (`spike`), **0.018%** (`burst`) | [`e4_profiles.csv`](./bench/results/20261203_185941/e4_profiles.csv) |
| **E5–E8 — Extended Suite** | WS fanout cost, Go admission (`ghz`/failover), chaos, 30m soak | Scripts ready in [`bench/`](./bench/); **not yet executed** in this benchmark run | [`bench/README.md`](./bench/README.md#e5e8-status-implemented-not-yet-executed) |

> **Honest Caveats:** Sustained `100K+ RPS` was **not** achieved on this host (`59,789.0 RPS` is the verified sustained maximum; cold-starting directly at `30K RPS/worker` collapses due to `max_idle_connections=100` pool churn). Full limitations and untouched product bugs (including Go fixed-window rate limiting and worker HTTP response body handling) are documented in [`bench/README.md`](./bench/README.md#limitations-and-bottlenecks-found).

## Tech Stack

| Component | Technology | Purpose |
|-----------|-----------|---------|
| **Control Plane** | Spring Boot 3.2 (Java 17) | Orchestration & API gateway |
| **Admission Service** | Go 1.22 (gRPC) | Pre-execution safety gate & rate limiter |
| **Workers** | Rust (Tokio) | High-performance concurrent load generation |
| **Message Broker** | Redis 7 | Task distribution, cancellation, and lease locking |
| **Metrics Store** | MongoDB 7 | Scenario, version, and time-series metrics storage |
| **Frontend** | React 18 + Recharts | Consolidated admin control panel |

## Quick Start

### Prerequisites
```bash
docker --version  # >= 20.10
docker-compose --version  # >= 2.0
```

### 1. Start Platform
```bash
# Start all services with 5 workers
docker-compose up -d --scale worker=5

# Verify services
docker-compose ps
```

### 2. Access Dashboard
Open your browser to `http://localhost:3000`
- **Default Credentials**: `demo@loadtest.pro` / `demo123` (automatically seeded on controller startup).

---

## Load Profiles

D.A.L.T supports 4 distinct load profiles that are dynamically calculated and recalculated by Rust workers every second of execution:

1. **Constant**: Steady rate of traffic throughout the test.
2. **Ramp-Up**: Linear ramp-up from `initialRps` to `targetRps` over `rampUpSeconds`, staying at `targetRps` for the remaining duration.
3. **Spike**: Symmetric traffic spike ramping up linearly to `targetRps` at the midpoint, then ramping down to `initialRps`.
4. **Burst**: Alternating traffic bursts where RPS increases to `burst.rps` during specified time windows, returning to `initialRps` baseline otherwise.

---

## Admission Control (Go)

Before any scenario runs, the controller checks with the Go Admission Service over gRPC:
- **Distributed Leader Election**: Admission instances acquire a distributed lease lock in Redis (`admission:leader:lease` with 5s TTL and 2s renew intervals).
- **Payload Validation**: Validates org IDs, users, and duration constraints.
- **Request Shedding**: Prevents controller overloading by rejecting executions when active tasks exceed `max_inflight`.
- **Token Bucket Rate Limiting**: Enforces requests-per-minute limits per organization.

---

## Security Configurations

- **Password Hashing**: User passwords are encrypted using BCrypt in the database.
- **Actuator Hardening**: Actuator endpoints are restricted in `application-prod.yml` to expose only `/health` and `/info` in production. Direct actuator access `/actuator/**` is blocked for unauthenticated users in `SecurityConfig.java`.
- **TLS validation bypass**: Scenarios can bypass TLS errors dynamically (`ignoreTlsErrors`) to support internal testing environments.

---

## Development

### Running Local Builds

**Go Admission Service:**
```bash
cd admission
go build -v
```

**Controller:**
```bash
cd controller
export JAVA_HOME=/path/to/openjdk17
mvn clean compile
```

**Worker:**
```bash
cd worker
cargo build --release
```

**Frontend:**
```bash
cd frontend
npm install
npm run build
```

## License
MIT
