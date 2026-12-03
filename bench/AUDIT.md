# Phase 0: Measurement & Pipeline Audit

> Audited against commit `9fe91ce` before running any benchmarks.  
> **Scope rule:** Only measurement bugs in the Rust worker pacing/accounting path were fixed in Phase 0; controller measurement bugs and product/wiring bugs are documented separately below so nothing is silently tuned or masked.

---

## 1. How does the worker pace requests: open-loop or closed-loop?

### Original Behavior (Pre-Fix): Closed-Loop / Bounded-Concurrency
In the original `worker/src/engine.rs` (`TaskExecutor::execute`), request pacing was **closed-loop (bounded-concurrency, rate-capped)** rather than open-loop:

- It spawned a fixed pool of `concurrency = min(5000, max(50, task.rps / 10))` Tokio tasks.
- Each task ran a sequential loop:
  1. `active_limiter.until_ready().await` against a `governor::RateLimiter::direct(Quota::per_second(rps))`.
  2. `Self::send_request(&client, &task).await` (blocking the task until the HTTP response or timeout returned).
  3. Acquiring `tokio::sync::Mutex<MetricsCollector>` and recording the sample.
- Because a task could not request its next token from `governor` until `send_request(...).await` completed, maximum throughput was strictly capped by Little's Law at `concurrency / mean_latency_s` (e.g., at 1,000 RPS, `concurrency = 100`, so any target latency above 100 ms throttled the load generator below target RPS).
- There was **no fixed send schedule** and **no intended send timestamps**.
- Furthermore, when `get_target_rps` changed during `RAMP_UP` or `SPIKE` profiles, `updater_handle` (polling every 200 ms) replaced the `Arc<RateLimiter>` inside an `RwLock`, resetting `governor`'s bucket with a full 1-second burst allowance on every step while worker tasks awaiting the previous limiter remained blocked on the old bucket.

### Phase 0 Fix Implemented (Now Open-Loop)
Rewrote `TaskExecutor::execute` in [`worker/src/engine.rs`](../worker/src/engine.rs) to use a **dedicated open-loop schedule generator** with intended-send-time accounting:

1. **Schedule Generator (`pacer_handle`):** Runs on `tokio::task::spawn_blocking` using a continuous `f64` nanosecond cursor (`cursor_ns += 1e9 / target_rps`) to avoid cumulative integer rounding drift and Tokio's 1 ms timer-wheel quantization (`std::thread::sleep` in kernel timer slack instead of 1 ms Tokio ticks). At second-boundary transitions for dynamic profiles (`RAMP_UP`, `SPIKE`, `BURST`), fractional overshoot is carried proportionally into the new rate instead of jumping past the transition.
2. **Independent Dispatch (`in_flight` `JoinSet`):** Each scheduled `intended_at: Instant` is dispatched asynchronously onto Tokio (`in_flight.spawn(...)`) without waiting for previous requests to finish. A high safety cap (`DEFAULT_MAX_INFLIGHT = 50_000`, overridable in tests via `TaskExecutor::with_max_inflight`) prevents unbounded memory growth if a target hangs completely; when saturated, the schedule channel backpressures the pacer while preserving every item's original `intended_at` timestamp.
3. **`CONSTANT` Fallback Fix (`get_target_rps`):** Updated `ProfileType::CONSTANT` in `worker/src/engine.rs` so when `load_profile.target_rps == 0` (e.g., `frontend/src/components/ScenarioForm.jsx` and `scripts/quick-load-test.sh` only populate `initialRps`), it falls back to `load_profile.initial_rps` and then `task.rps` instead of emitting 0 RPS.

---

## 2. How is latency recorded, and is coordinated omission handled?

### Original Behavior (Pre-Fix): `hdrhistogram` Crate Without Coordinated-Omission Correction
- **Data structure:** `worker/src/metrics.rs` (`MetricsCollector`) uses `hdrhistogram::Histogram::<u64>::new_with_bounds(1, 60 * 60 * 1000 * 1000, 3)` (1 µs to 1 hour, 3 significant figures).
- **Coordinated omission was NOT handled:** `worker/src/engine.rs` measured:
  ```rust
  let req_start = Instant::now();
  let response = Self::send_request(&client, &task).await;
  let latency_us = req_start.elapsed().as_micros() as u64;
  ```
  Latency was measured from `req_start` (actual send time after acquiring the rate limiter and waiting for a free worker task), omitting all time requests spent queued or delayed behind closed-loop concurrency limits or scheduler stalls.
- **Additional latency measurement bugs found in the worker:**
  1. **Failed/timeout requests omitted from histogram:** `MetricsCollector::record_error` incremented `error_count` and `status_codes`, but did **not** record `latency_us` into `self.histogram` (`record_success` was only called for HTTP `200..399`). Timeouts and 4xx/5xx latencies were completely hidden from `mean`, `p50`, `p90`, `p95`, `p99`, and `max`.
  2. **Missing `p99.9` and `min`:** `MetricsSnapshot` and `WorkerResult` did not emit `p99.9` (`p999_latency_ms`) or `min_latency_ms`.
  3. **No cross-window / cross-worker mergeable histogram:** Every 1 s, the worker computed summary percentiles and called `histogram.reset()`, making exact multi-worker or steady-state (post-warmup) percentile calculation impossible downstream.
  4. **Zero-microsecond drop risk:** `Histogram::new_with_bounds(1, ...)` rejects `0`; sub-microsecond latencies were silently ignored via `let _ = self.histogram.record(latency_us)`.
  5. **Global async mutex contention:** Every request awaited `tokio::sync::Mutex<MetricsCollector>` on completion.
  6. **Body read omitted:** `TaskExecutor::send_request` returns `res.status().as_u16()` immediately upon reading response headers without draining the response body (`res.bytes().await`), which measures time-to-first-byte/headers rather than full body transfer (and can cause hyper to drop non-empty keep-alive connections; left as-is and noted here as a product behavior).

### Phase 0 Fix Implemented (Worker)
- **Intended-send-time latency:** Each spawned request carries its scheduled `intended_at: Instant` and records `intended_at.elapsed().as_micros() as u64`, capturing both scheduling/backpressure queueing delay (`actual_send - intended_at`) and request service time (`finish - actual_send`).
- **All outcomes recorded:** Both `record_success` and `record_error` in [`worker/src/metrics.rs`](../worker/src/metrics.rs) record `latency_us.clamp(1, 3_600_000_000)` into the `HdrHistogram`.
- **Extended stats & mergeable snapshots:** Added `min_latency_ms`, `p999_latency_ms` (`value_at_percentile(99.9)`), and `histogram_b64` (Base64-encoded `HdrHistogram` `V2DeflateSerializer` payload) to `MetricsSnapshot` and `WorkerResult` ([`worker/src/models.rs`](../worker/src/models.rs)).
- **Lock-free sample collection:** Request tasks send `RequestSample` over an unbounded Tokio `mpsc` channel to a dedicated `metrics_handle` task that owns `MetricsCollector` exclusively.
- **Verification:** Added unit tests in `worker/src/metrics.rs` and `worker/src/engine.rs` verifying open-loop pacing under 400 ms server latency, coordinated-omission delay accumulation under `max_inflight = 1`, error latency inclusion, and `V2Deflate` round-trip deserialization (`cargo test`: 8 passed, 0 failed).

---

## 3. How are results aggregated (`Redis -> Controller -> Mongo -> WebSocket`), and where could samples be dropped or double-counted?

### Pipeline Flow
1. **Worker -> Redis (`loadtest:results`):**
   - `metrics_handle` emits one `WorkerResult` every 1 second (plus a final flush on completion) to `callback` in `worker/src/worker.rs:156-165`, which spawns an asynchronous `tokio::spawn` calling `redis.push_result(&json)` (`RPUSH loadtest:results <json>` in `worker/src/clients/redis.rs:40-48`).
2. **Redis -> Controller (`ResultProcessorService.java:23-54`):**
   - `@Scheduled(fixedRate = 500)` polls `queueService.pollResults(100)` (`RedisQueueService.java:77-91`), executing `redisTemplate.opsForList().leftPop("loadtest:results", 100)`.
   - For each popped `WorkerResult`, it calls:
     - `metricsService.saveWorkerResult(result)` (writes 1 MongoDB `Metric` document per `WorkerResult`).
     - `metricsStreamer.streamResult(result)` (sends raw `WorkerResult` to `/topic/results/{taskId}`).
   - Then calls `metricsService.getRealTimeStats(scenarioId, 10)` and `alertService.checkSla(scenarioId, stats)`.
3. **Controller -> MongoDB (`MetricsAggregationService.java:39-79`, `Metric.java`):**
   - `saveWorkerResult` resolves `scenarioId` from `result.getScenarioId()` or `executionToScenarioCache` (`taskId` prefix before `"-w"` looked up via `scenarioRepository.findByLastExecutionId(execId)`).
   - Saves one `Metric` document into MongoDB collection `metrics`.
4. **MongoDB -> WebSocket (`WebSocketMetricsStreamer.java:36-50`):**
   - `@Scheduled(fixedRate = 1000)` iterates `activeScenarios` and queries `metricsService.getRealTimeStats(scenarioId, 5)` (`MetricRepository.findByScenarioIdAndTimestampBetween(scenarioId, now - 5s, now)`), broadcasting `ScenarioStats` to `/topic/metrics/{scenarioId}`.

### Where Samples Are Dropped
1. **100% Drop Due to JSON Field-Casing Mismatch (Critical Wiring Bug):**
   - Rust `WorkerResult` serializes `snake_case` keys (`task_id`, `worker_id`, `total_requests`, `avg_latency_ms`, `status_codes`, `error_types`), whereas Java `WorkerResult.java` expects `camelCase` (`taskId`, `workerId`, `totalRequests`, `avgLatencyMs`, `statusCodes`, `errorTypes`) with default Jackson mapping.
   - Jackson ignores unknown properties by default, so `taskId` deserializes as `null`, `totalRequests` as `0`, etc. `MetricsAggregationService.saveWorkerResult` logs `"Could not map taskId null to scenarioId"` and **drops every result**.
2. **100% Drop of Worker Tail Window (Pre-Fix Worker Bug — Fixed in Phase 0):**
   - Previously `engine.rs:176` called `reporter_handle.abort()` as soon as request loops ended, discarding up to ~1 second of samples since the last tick. Fixed in Phase 0 by draining `in_flight` and closing `metrics_tx` so `metrics_handle` flushes the final partial window.
3. **Fire-and-Forget Redis Push in `worker/src/worker.rs:156-165`:**
   - `callback` spawns a detached `tokio::spawn` for `RPUSH`; if Redis is temporarily unavailable (e.g., Redis restart in E7) or slow, the error is logged and the 1-second batch is permanently lost (no retry/buffer).
4. **Destructive `LPOP` Before Persistence (`RedisQueueService.java:78-79`):**
   - `ResultProcessorService` pops up to 100 items with `LPOP` (not `LMOVE` or Redis Streams with consumer groups). If the controller crashes or restarts mid-batch (E7) or `metricRepository.save(metric)` throws (caught and logged at `MetricsAggregationService.java:76`), popped samples are permanently lost.
5. **Bounded Drain Rate (`100` items / `500 ms`):**
   - `pollResults(100)` at `fixedRate = 500` caps consumption at 200 `WorkerResult` items/sec; under backlog or high worker count, queue depth grows until drained. Also `leftPop(key, count)` returning `null` throws a `NullPointerException` at `.stream()`, caught at line 51.
6. **Stale `lastExecutionId` Mapping (`MetricsAggregationService.java:27-37`):**
   - If a scenario is re-executed before trailing results from its previous execution are mapped, `scenario.lastExecutionId` has already been overwritten in MongoDB, so `findByLastExecutionId(prevExecId)` returns empty and trailing samples are dropped.
7. **Lossy Collapse Inside `MetricsAggregationService.saveWorkerResult` (`lines 50-75`):**
   - **Percentiles discarded:** `p50`, `p90`, `p95`, `p99`, `p99.9`, `max`, `min` from `WorkerResult` are never persisted to `Metric`.
   - **Mixed status codes & errors collapsed:** Only a single `statusCode` (the arbitrary first iterator element of `statusCodes.keySet()`) and single `errorMessage` (first key of `errorTypes.keySet()`) are saved on `Metric`, attributing all `requestCount` requests in that 1-second batch to one status/error.
   - **Mixed success/failure collapsed:** `Metric.success` uses `result.isSuccess()` (previously hardcoded `true` in Rust; even when accurate as `error == 0`, a batch with 990 successes and 10 failures marks all 1,000 requests as failed or all 1,000 as succeeded).
   - **Sub-ms latency truncated:** `latencyMs((long) result.getAvgLatencyMs())` truncates fractional milliseconds (e.g., `0.85 ms -> 0 ms`).
   - **Unindexed Mongo queries:** `Metric.java` has no `@Indexed` annotations on `scenarioId` or `timestamp`, causing collection scans on `findByScenarioIdAndTimestampBetween`.

### Where Samples Can Be Double-Counted (or Mis-Aggregated)
1. **No `executionId` on `Metric` (`Metric.java:16-30`):**
   - `Metric` only stores `scenarioId`. Re-running an existing scenario causes `getAggregatedStats(scenarioId)` (`findByScenarioId`) and `getRealTimeStats(scenarioId, N)` to **sum all historical executions together**.
2. **Sliding-Window WebSocket Overlaps (`WebSocketMetricsStreamer.java:40`):**
   - Every 1 second, `streamMetrics()` queries a 5-second sliding window (`now - 5s` to `now`) and pushes `ScenarioStats.totalRequests` (the 5-second rolling sum). Consumers summing `totalRequests` across ticks double-count by ~5x.
3. **`getAggregatedStats` OOM Reconstruction (`MetricsAggregationService.java:186-188`):**
   - Loops `0..requestCount` per `Metric` row, inserting boxed `Double` copies of `(long) avgLatencyMs` into a single `ArrayList<Double>` and sorting it. Beyond distorting percentiles (percentiles of truncated per-second means), this allocates `O(totalRequests)` heap objects and will OOM on high-RPS or soak tests (E2, E8).
4. **Real-Time Percentiles Fake-Filled With Mean (`MetricsAggregationService.java:136-140`):**
   - `getRealTimeStats` sets `p50LatencyMs`, `p75LatencyMs`, `p90LatencyMs`, `p95LatencyMs`, and `p99LatencyMs` all equal to `avgLatency`.

---

## 4. How is "achieved RPS" computed, and does it count failed/timeout requests?

### Worker (`worker/src/engine.rs` & `worker/src/metrics.rs`)
- **Pre-fix:** `actual_rps: stats.count as f64` (`engine.rs:80`), where `stats.count = success_count + error_count`.
  - **Counts failed/timeout requests?** **Yes** (any completed HTTP `>= 400` response or client error/timeout increments `error_count`). Requests still in-flight at task end were dropped on abort before reporting.
  - **Accuracy bug:** Assumed every `tokio::time::interval` tick was exactly `1.000 s`; if a tick drifted to 1.2 s and the next caught up in 0.8 s, `actual_rps` misreported by ±20%.
- **Post-fix (Phase 0):** `actual_rps = stats.count as f64 / window_secs` using actual `Instant::now().duration_since(last_report).as_secs_f64()`. Still counts all completed attempts (`success_count + error_count`, including HTTP errors and timeouts), and flushes the final partial window on completion.

### Controller (`controller/src/main/java/com/loadtest/service/MetricsAggregationService.java`)
- Notice `WorkerResult.java` **does not even define an `actualRps` field**; the worker's `actual_rps` is discarded during JSON deserialization.
- **Real-time `currentRps` (`line 141`):** `totalReqs / (double) seconds` over `[now - seconds, now]` (`seconds = 5` for WebSocket, `10` for REST/SLA), where `totalReqs` sums `m.getRequestCount() > 0 ? m.getRequestCount() : 1`.
  - **Counts failed/timeout requests?** **Yes** (`requestCount` comes from `totalRequests`).
  - **Bugs:** Under-reports during the first 1–4 seconds (divides 1 s of data by `5.0`) and decays slowly over 5–10 s after completion; sensitive to worker-vs-controller clock skew and Redis polling jitter.
- **Final `avgRps` (`lines 207-215`):** `totalReqs / Duration.between(first.timestamp, last.timestamp).toSeconds()`.
  - **Counts failed/timeout requests?** **Yes**.
  - **Bugs:**
    1. Truncates duration to integer seconds and excludes the first report window (`[t=0, t=1s]` happened before `first.timestamp`), so a 60 s test has `duration = 59` (or `58`), **inflating `avgRps` by 1.7%–3.4%** (and >10% on 10 s tests).
    2. Across repeated runs of the same `scenarioId`, `last - first` spans days/hours, collapsing `avgRps` near 0.
    3. `ScenarioStats.peakRps` is never computed (always `0.0`).

---

## Separate List: Product & Wiring Bugs Found (Not Fixed in Phase 0)

Per the benchmark rules (*"Fix only measurement bugs; list product bugs separately"*), the following product and wiring bugs were observed by inspecting the codebase and remain untouched pending review:

### Blocking End-to-End Execution / Stack Boot
1. **Controller fails to start (`SimpMessagingTemplate` bean missing):** `WebSocketMetricsStreamer` injects `SimpMessagingTemplate` and `SecurityConfig` permits `/ws/**`, but no `@Configuration @EnableWebSocketMessageBroker` (`WebSocketMessageBrokerConfigurer`) class exists in `controller/src/`.
2. **`docker-compose.yml` environment mismatches across all 3 services:**
   - **Controller:** Uses `SPRING_REDIS_HOST: redis` (ignored by Spring Boot 3.2, which uses `SPRING_DATA_REDIS_HOST`) and leaves `SPRING_PROFILES_ACTIVE` unset so `loadtest.admission.host` stays `localhost` instead of `admission`.
   - **Worker:** Sets `REDIS_URL: redis://redis:6379`, which is ignored by `config::Environment::with_prefix("APP").separator("__")` (expects `APP__REDIS__URL`).
   - **Admission:** Sets `REDIS_HOST`/`REDIS_PORT`, while `admission/config/config.go` panics on `must("REDIS_ADDR")` and defaults `TLS_ENABLED=true` requiring `TLS_SERVER_CERT`, `TLS_SERVER_KEY`, and `TLS_CA_CERT`.
3. **Java <-> Rust JSON schema & enum mismatches:**
   - `WorkerTask` (`WorkerTask.java` -> `worker/src/models.rs`): Java emits `camelCase` (`taskId`, `targetUrl`, `durationSeconds`) without `executionId` or `orgId`; Rust expects `snake_case` (`task_id`, `target_url`, `duration_seconds`) plus required `execution_id` and `org_id`, causing `serde_json` deserialization to fail on every task.
   - `ProfileType` (`ProfileType.java` vs `worker/src/models.rs`): Java/frontend send `"RAMP"`, while Rust expects `"RAMP_UP"`.
   - `WorkerResult` (`worker/src/models.rs` -> `WorkerResult.java`): Rust emits `snake_case`; Java expects `camelCase`.
   - `WorkerHeartbeat` (`worker/src/worker.rs` -> `WorkerHeartbeat.java`): Rust emits `snake_case` (and hardcodes `requests_processed: 0`); Java expects `camelCase`.
4. **Controller <-> Go Admission gRPC auth & payload mismatch:**
   - `AdmissionClient.java` does not attach the `authorization` gRPC metadata token required by `admission/auth/interceptor.go`, so `ValidateExecution` fails with `UNAUTHENTICATED`. It also never sets `orgId` on `ExecutionRequest`, and `LoadTestOrchestrationService` passes `numWorkers` as `users`.

### Functional / Product Bugs
5. **Multi-worker `LoadProfile` multiplication:** `WorkerTask.fromScenario` (`WorkerTask.java:37,54`) divides `task.rps` by `numWorkers`, but passes the un-divided `LoadProfile` (`initialRps`, `targetRps`, `bursts`) to every worker. Rust `get_target_rps` uses `load_profile` directly, causing $N$ workers to generate $N\times$ the intended load whenever `loadProfile` is set.
6. **Admission idempotency key never expires (`admission/grpc/server.go:96,142`, `dedupe/idempotency.go:26`):** `ValidateExecution` checks `req.ScenarioId` as the idempotency key and persists it in Redis with TTL `0` (permanent). After a scenario passes once, all subsequent runs of that `scenarioId` short-circuit at `Seen` and bypass rate limiting, load shedding, and policy rules.
7. **Admission rate limiter is fixed-window, not token-bucket (`admission/ratelimit/limiter.go:11-57`):** Uses `INCR` + `EXPIRE 60`, allowing 2x bursts across minute boundaries rather than token-bucket smoothing.
8. **Admission `max_inflight` tracks RPC concurrency, not active load tests (`admission/shed/backpressure.go`, `grpc/server.go:100-107`):** `Shedder.Enter/Exit` wraps only the synchronous `ValidateExecution` RPC (~sub-ms), not running load-test tasks or worker count, and `Shedder.inflight` is process-local (`store` field unused).
9. **Admission `WaitForRedis` always sleeps 10 s (`admission/lifecycle/readiness.go:10-20`):** Calls `GET "ping"` instead of Redis `PING`; since key `"ping"` doesn't exist, startup always blocks for the 10 s timeout.
10. **Admission `RequireApproval` rule unused (`admission/policy/rules.go:5-12`, `grpc/server.go:48-51`):** `RequireApproval` is defined but never passed to `policy.NewEngine(...)`.
11. **Scenario completion marks status `CANCELLED` (`LoadTestOrchestrationService.java:118`, `SchedulerService.java:37`):** `scheduleStop` calls `stopScenario` when `durationSeconds` elapses, setting `status = CANCELLED` instead of `COMPLETED`.
12. **Outdated helper scripts (`scripts/test-platform.sh`, `scripts/quick-load-test.sh`):** Use `X-User-Id` header instead of JWT Bearer auth and expect different response schemas for `/workers/status` and `/scenarios/{id}/start`.
13. **Auth endpoint blocked by Spring Security (`SecurityConfig.java:36` vs `AuthController.java:13`):** `AuthController` is mapped to `/api/v1/auth`, whereas `SecurityConfig` only permitted `/auth/**` (blocking `/api/v1/auth/login` with 403).
14. **Invalid Base64 JWT secret (`application.yml:79` vs `JwtTokenProvider.java:28`):** `security.jwt.secret` was `loadtest_super_secret_key_2025`, which contains underscores (`_`) and is under 32 bytes; `jjwt 0.11.5` expects a Base64-encoded >=256-bit key, causing `/api/v1/auth/login` to throw `500 Illegal base64 character: '_'`.
15. **Broken Lua syntax in Go admission rate limiter (`admission/ratelimit/limiter.go:23,25`):** Used C-style `// denied` and `// allowed` comments inside the Redis Lua script instead of `--`, causing Redis to fail script compilation (`ERR Error compiling script: unexpected symbol near '/'`) on every `ValidateExecution` call.
16. **Stale entity overwrite on scenario start (`ScenarioController.java:121-122`):** `ScenarioController.start` saved its pre-start `LoadTestScenario` instance over `LoadTestOrchestrationService.startScenario`'s update, wiping `lastExecutionId` and `running=true` in MongoDB so completion/stop lookups failed.

---

## Post-Audit Measurement & Minimal Boot/Wiring Fixes Applied Before Phase 1

Per confirmation after the Phase 0 audit, the following **controller measurement fixes** and **minimal boot/wiring fixes** were applied while keeping non-measurement admission behavior (fixed-window counter, permanent idempotency key, process-local `Shedder`) untouched:

- **Controller measurement aggregation (`MetricsAggregationService.java`, `Metric.java`, `MetricRepository.java`, `WorkerResult.java`, `ScenarioStats.java`, `controller/pom.xml`):**
  - Added `org.hdrhistogram:HdrHistogram:2.2.2` to decode and exact-merge worker `histogramB64` (`V2Deflate`) snapshots in fixed memory, replacing the `O(totalRequests)` `List<Double>` allocation in `getAggregatedStats` and the mean-fallback percentiles in `getRealTimeStats`.
  - Persisted `executionId` (indexed), `successCount`, `errorCount`, `statusCodeCounts`, `errorTypes`, `min/avg/p50/p90/p95/p99/p999/maxLatencyMs`, `actualRps`, and `histogramB64` on `Metric`, scoping queries to `lastExecutionId` so repeated scenario runs do not double-count.
  - Fixed `avgRps` span (`(latest - earliest) + 1.0 s`) and populated `peakRps`.
  - Fixed `SchedulerService.scheduleStop` -> `LoadTestOrchestrationService.completeScenario` so normal completion sets `COMPLETED` (after a 2 s drain) instead of `CANCELLED`, and made `RedisQueueService.pollResults` null-safe.
- **Minimal boot/wiring fixes:**
  - Added `WebSocketConfig.java` (`@EnableWebSocketMessageBroker`, `/ws` SockJS + `/ws-raw`).
  - Added `/api/v1/auth/**` and `/ws-raw/**` to `SecurityConfig.java` `permitAll()`.
  - Updated `AdmissionClient.java` to attach `authorization: Bearer <token>` gRPC metadata and `orgId`.
  - Aligned `WorkerTask`, `WorkerResult`, `WorkerHeartbeat`, `WorkerStatus`, and `ProfileType` JSON casing (`camelCase`, `UPPERCASE` status, `RAMP`/`RAMP_UP` alias) in `worker/src/models.rs`, updated `worker/src/worker.rs` to report `requestsProcessed` in heartbeats, and split `LoadProfile` RPS across workers in `WorkerTask.fromScenario`.
  - Fixed Docker build/startup blockers discovered on boot: removed missing `LogstashEncoder` appender from `controller/src/main/resources/logback-spring.xml`, fixed `AuditLoggingAspect.logAround` returning `void` (`null`) instead of `Object` across every `@Service`/`@Repository`/`@RestController` bean, replaced invalid-Base64 `security.jwt.secret` in `application.yml`, fixed Lua comment syntax (`//` -> `--`) in `admission/ratelimit/limiter.go` (preserving its fixed-window logic), switched `controller/Dockerfile` runtime image to multi-arch `eclipse-temurin:17-jre` (ARM64 support), updated `admission/Dockerfile` builder to `golang:1.22-alpine` (`go.mod` requires 1.22), and removed `Cargo.lock` from `worker/.dockerignore`.

