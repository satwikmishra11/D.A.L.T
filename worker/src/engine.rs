use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use anyhow::Result;
use tokio::sync::{mpsc, Semaphore};
use tracing::info;

use crate::models::{WorkerTask, WorkerResult, HttpMethod, ProfileType};
use crate::clients::http::HttpClient;
use crate::metrics::MetricsCollector;

const DEFAULT_MAX_INFLIGHT: usize = 50_000;
const SCHEDULE_CHANNEL_CAPACITY: usize = 1024;

struct RequestSample {
    latency_us: u64,
    status_code: Option<u16>,
    error_type: Option<String>,
    success: bool,
}

pub struct TaskExecutor {
    http_client: HttpClient,
    worker_id: String,
    max_inflight: usize,
}

impl TaskExecutor {
    pub fn new(http_client: HttpClient, worker_id: String) -> Self {
        Self {
            http_client,
            worker_id,
            max_inflight: DEFAULT_MAX_INFLIGHT,
        }
    }

    pub fn with_max_inflight(mut self, max_inflight: usize) -> Self {
        self.max_inflight = max_inflight.max(1);
        self
    }

    pub async fn execute(
        &self,
        task: WorkerTask,
        progress_callback: impl Fn(WorkerResult) + Send + Sync + 'static,
        is_cancelled: Arc<AtomicBool>,
    ) -> Result<()> {
        if task.duration_seconds == 0 {
            return Ok(());
        }

        let initial_target_rps = get_target_rps(&task, 0);
        info!(
            "Starting open-loop execution for task {} with initial target RPS: {} (max_inflight={})",
            task.task_id,
            initial_target_rps,
            self.max_inflight
        );

        let start_time = Instant::now();
        let duration = Duration::from_secs(task.duration_seconds as u64);
        let end_time = start_time + duration;
        let duration_ns = duration.as_nanos() as f64;

        let client = self.http_client.clone();
        let task = Arc::new(task);

        let (metrics_tx, mut metrics_rx) = mpsc::unbounded_channel::<RequestSample>();
        let task_id_clone = task.task_id.clone();
        let scenario_id_clone = if task.scenario_id.is_empty() {
            None
        } else {
            Some(task.scenario_id.clone())
        };
        let execution_id_clone = if task.execution_id.is_empty() {
            None
        } else {
            Some(task.execution_id.clone())
        };
        let worker_id_clone = self.worker_id.clone();
        let callback_clone = Arc::new(progress_callback);

        // Dedicated metrics task: owns MetricsCollector with zero mutex contention on request paths,
        // reports once per second using actual window duration, and flushes the final partial window.
        let metrics_handle = tokio::spawn(async move {
            let mut collector = MetricsCollector::new();
            let mut interval = tokio::time::interval(Duration::from_secs(1));
            interval.tick().await; // skip immediate t=0 tick
            let mut last_report = Instant::now();

            loop {
                tokio::select! {
                    biased;
                    _ = interval.tick() => {
                        while let Ok(sample) = metrics_rx.try_recv() {
                            record_sample(&mut collector, sample);
                        }
                        let now = Instant::now();
                        let window_secs = now.duration_since(last_report).as_secs_f64();
                        last_report = now;
                        emit_snapshot(
                            &mut collector,
                            window_secs,
                            scenario_id_clone.as_deref(),
                            execution_id_clone.as_deref(),
                            &task_id_clone,
                            &worker_id_clone,
                            &*callback_clone,
                        );
                    }
                    maybe_sample = metrics_rx.recv() => {
                        match maybe_sample {
                            Some(sample) => record_sample(&mut collector, sample),
                            None => {
                                let now = Instant::now();
                                let window_secs = now.duration_since(last_report).as_secs_f64().max(1e-6);
                                emit_snapshot(
                                    &mut collector,
                                    window_secs,
                                    scenario_id_clone.as_deref(),
                                    execution_id_clone.as_deref(),
                                    &task_id_clone,
                                    &worker_id_clone,
                                    &*callback_clone,
                                );
                                break;
                            }
                        }
                    }
                }
            }
        });

        // Open-loop schedule generator: runs on a blocking thread so std::thread::sleep avoids
        // Tokio's 1ms timer-wheel quantization while emitting exact intended send times.
        let (sched_tx, mut sched_rx) = mpsc::channel::<Instant>(SCHEDULE_CHANNEL_CAPACITY);
        let pacer_task = task.clone();
        let pacer_cancelled = is_cancelled.clone();

        let pacer_handle = tokio::task::spawn_blocking(move || {
            let mut cursor_ns: f64 = 0.0;
            while !pacer_cancelled.load(Ordering::Relaxed) && cursor_ns < duration_ns {
                let elapsed_secs = (cursor_ns / 1_000_000_000.0) as u32;
                let target_rps = get_target_rps(&pacer_task, elapsed_secs);

                if target_rps == 0 {
                    cursor_ns = ((elapsed_secs as u64 + 1) * 1_000_000_000) as f64;
                    continue;
                }

                let intended_at = start_time + Duration::from_nanos(cursor_ns as u64);
                if intended_at >= end_time {
                    break;
                }

                let now = Instant::now();
                if now >= end_time {
                    break;
                }

                if intended_at > now {
                    let wait_dur = intended_at
                        .duration_since(now)
                        .min(Duration::from_millis(200));
                    std::thread::sleep(wait_dur);
                    continue;
                }

                loop {
                    if pacer_cancelled.load(Ordering::Relaxed) || Instant::now() >= end_time {
                        return;
                    }
                    match sched_tx.try_send(intended_at) {
                        Ok(()) => break,
                        Err(mpsc::error::TrySendError::Full(_)) => {
                            std::thread::sleep(Duration::from_millis(1));
                        }
                        Err(mpsc::error::TrySendError::Closed(_)) => return,
                    }
                }

                let step_ns = 1_000_000_000.0 / (target_rps as f64);
                let next_sec_ns = ((elapsed_secs as u64 + 1) * 1_000_000_000) as f64;
                let candidate = cursor_ns + step_ns;
                if candidate >= next_sec_ns {
                    let next_rps = get_target_rps(&pacer_task, elapsed_secs + 1);
                    if next_rps != target_rps && next_rps > 0 {
                        let overshoot_frac = (candidate - next_sec_ns) / step_ns;
                        cursor_ns =
                            next_sec_ns + overshoot_frac * (1_000_000_000.0 / (next_rps as f64));
                    } else {
                        cursor_ns = candidate;
                    }
                } else {
                    cursor_ns = candidate;
                }
            }
        });

        let semaphore = Arc::new(Semaphore::new(self.max_inflight));
        let mut in_flight = tokio::task::JoinSet::new();
        let mut batch = Vec::with_capacity(256);

        'dispatch: loop {
            while in_flight.try_join_next().is_some() {}

            if is_cancelled.load(Ordering::Relaxed) || Instant::now() >= end_time {
                break;
            }

            let count = tokio::select! {
                n = sched_rx.recv_many(&mut batch, 256) => n,
                _ = tokio::time::sleep_until(tokio::time::Instant::from_std(end_time)) => break,
                _ = wait_for_cancel(is_cancelled.clone()) => break,
            };

            if count == 0 {
                break;
            }

            for intended_at in batch.drain(..) {
                if is_cancelled.load(Ordering::Relaxed) || Instant::now() >= end_time {
                    break 'dispatch;
                }

                let permit = match semaphore.clone().try_acquire_owned() {
                    Ok(p) => p,
                    Err(_) => {
                        tokio::select! {
                            res = semaphore.clone().acquire_owned() => match res {
                                Ok(p) => p,
                                Err(_) => break 'dispatch,
                            },
                            _ = tokio::time::sleep_until(tokio::time::Instant::from_std(end_time)) => {
                                break 'dispatch;
                            }
                            _ = wait_for_cancel(is_cancelled.clone()) => {
                                break 'dispatch;
                            }
                        }
                    }
                };

                let client = client.clone();
                let task = task.clone();
                let metrics_tx = metrics_tx.clone();

                in_flight.spawn(async move {
                    let _permit = permit;
                    let response = Self::send_request(&client, &task).await;
                    // Coordinated-omission corrected latency: elapsed from intended send time.
                    let latency_us = intended_at.elapsed().as_micros() as u64;

                    let sample = match response {
                        Ok(status) => {
                            if (200..400).contains(&status) {
                                RequestSample {
                                    latency_us,
                                    status_code: Some(status),
                                    error_type: None,
                                    success: true,
                                }
                            } else {
                                RequestSample {
                                    latency_us,
                                    status_code: Some(status),
                                    error_type: None,
                                    success: false,
                                }
                            }
                        }
                        Err(e) => {
                            let err_type = if e.is_timeout() {
                                "Timeout"
                            } else if e.is_connect() {
                                "ConnectionError"
                            } else if e.is_body() || e.is_decode() {
                                "BodyError"
                            } else {
                                "UnknownError"
                            };
                            RequestSample {
                                latency_us,
                                status_code: None,
                                error_type: Some(err_type.to_string()),
                                success: false,
                            }
                        }
                    };

                    let _ = metrics_tx.send(sample);
                });
            }
        }

        drop(sched_rx);
        let _ = pacer_handle.await;

        if is_cancelled.load(Ordering::Relaxed) {
            in_flight.abort_all();
        }
        while in_flight.join_next().await.is_some() {}

        drop(metrics_tx);
        let _ = metrics_handle.await;

        info!("Execution finished for task {}", task.task_id);

        Ok(())
    }

    async fn send_request(client: &HttpClient, task: &WorkerTask) -> Result<u16, reqwest::Error> {
        let mut req_builder = match task.method {
            HttpMethod::GET => client.client().get(&task.target_url),
            HttpMethod::POST => client.client().post(&task.target_url),
            HttpMethod::PUT => client.client().put(&task.target_url),
            HttpMethod::DELETE => client.client().delete(&task.target_url),
            HttpMethod::PATCH => client.client().patch(&task.target_url),
            HttpMethod::HEAD => client.client().head(&task.target_url),
            HttpMethod::OPTIONS => client.client().request(reqwest::Method::OPTIONS, &task.target_url),
        };

        if let Some(headers) = &task.headers {
            for (k, v) in headers {
                req_builder = req_builder.header(k, v);
            }
        }

        let req_builder = if let Some(body) = &task.body {
            req_builder.body(body.clone())
        } else {
            req_builder
        };

        let req = if let Some(t) = task.timeout_seconds {
            req_builder.timeout(Duration::from_secs(t as u64))
        } else {
            req_builder
        };

        match req.send().await {
            Ok(res) => Ok(res.status().as_u16()),
            Err(e) => Err(e),
        }
    }
}

async fn wait_for_cancel(is_cancelled: Arc<AtomicBool>) {
    while !is_cancelled.load(Ordering::Relaxed) {
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

fn record_sample(collector: &mut MetricsCollector, sample: RequestSample) {
    if sample.success {
        collector.record_success(sample.latency_us, sample.status_code.unwrap_or(200));
    } else {
        collector.record_error(sample.latency_us, sample.status_code, sample.error_type);
    }
}

fn emit_snapshot(
    collector: &mut MetricsCollector,
    window_secs: f64,
    scenario_id: Option<&str>,
    execution_id: Option<&str>,
    task_id: &str,
    worker_id: &str,
    callback: &(impl Fn(WorkerResult) + Send + Sync),
) {
    let stats = collector.get_stats();
    if stats.count > 0 {
        let actual_rps = if window_secs > 0.0 {
            stats.count as f64 / window_secs
        } else {
            stats.count as f64
        };
        let result = WorkerResult {
            scenario_id: scenario_id.map(str::to_string),
            execution_id: execution_id.map(str::to_string),
            task_id: task_id.to_string(),
            worker_id: worker_id.to_string(),
            timestamp: chrono::Utc::now(),
            success: stats.error == 0,
            total_requests: stats.count,
            success_count: stats.success,
            error_count: stats.error,
            min_latency_ms: stats.min as f64 / 1000.0,
            avg_latency_ms: stats.mean / 1000.0,
            p50_latency_ms: stats.p50 as f64 / 1000.0,
            p90_latency_ms: stats.p90 as f64 / 1000.0,
            p95_latency_ms: stats.p95 as f64 / 1000.0,
            p99_latency_ms: stats.p99 as f64 / 1000.0,
            p999_latency_ms: stats.p999 as f64 / 1000.0,
            max_latency_ms: stats.max as f64 / 1000.0,
            histogram_b64: stats.histogram_b64,
            actual_rps,
            status_codes: stats.status_codes,
            error_types: stats.error_types,
            error_msg: None,
        };

        callback(result);
        collector.reset();
    }
}

/// Computes the target RPS at a given second of execution based on the task's load profile.
pub fn get_target_rps(task: &WorkerTask, elapsed_seconds: u32) -> u32 {
    let load_profile = match &task.load_profile {
        Some(lp) => lp,
        None => return task.rps,
    };

    match load_profile.profile_type {
        ProfileType::CONSTANT => {
            if load_profile.target_rps > 0 {
                load_profile.target_rps
            } else if load_profile.initial_rps > 0 {
                load_profile.initial_rps
            } else {
                task.rps
            }
        }
        ProfileType::RampUp => {
            if load_profile.ramp_up_seconds == 0 {
                return load_profile.target_rps;
            }
            if elapsed_seconds >= load_profile.ramp_up_seconds {
                load_profile.target_rps
            } else {
                let diff = load_profile.target_rps as i32 - load_profile.initial_rps as i32;
                let progress = elapsed_seconds as f64 / load_profile.ramp_up_seconds as f64;
                (load_profile.initial_rps as f64 + diff as f64 * progress) as u32
            }
        }
        ProfileType::SPIKE => {
            let duration = task.duration_seconds;
            if duration == 0 {
                return load_profile.initial_rps;
            }
            let midpoint = duration / 2;
            if midpoint == 0 {
                return load_profile.target_rps;
            }
            if elapsed_seconds <= midpoint {
                let diff = load_profile.target_rps as i32 - load_profile.initial_rps as i32;
                let progress = elapsed_seconds as f64 / midpoint as f64;
                (load_profile.initial_rps as f64 + diff as f64 * progress) as u32
            } else if elapsed_seconds >= duration {
                load_profile.initial_rps
            } else {
                let diff = load_profile.target_rps as i32 - load_profile.initial_rps as i32;
                let progress = (elapsed_seconds - midpoint) as f64 / (duration - midpoint) as f64;
                (load_profile.target_rps as f64 - diff as f64 * progress) as u32
            }
        }
        ProfileType::BURST => {
            if let Some(bursts) = &load_profile.bursts {
                for burst in bursts {
                    let end_second = burst.start_second + burst.duration_seconds;
                    if elapsed_seconds >= burst.start_second && elapsed_seconds < end_second {
                        return burst.rps;
                    }
                }
            }
            load_profile.initial_rps
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::HttpConfig;
    use crate::models::{HttpMethod, LoadProfile, BurstConfig};
    use std::sync::Mutex as StdMutex;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    fn create_test_task(load_profile: Option<LoadProfile>) -> WorkerTask {
        WorkerTask {
            task_id: "test-task".to_string(),
            execution_id: "test-exec".to_string(),
            scenario_id: "test-scenario".to_string(),
            target_url: "http://example.com".to_string(),
            method: HttpMethod::GET,
            headers: None,
            body: None,
            rps: 100,
            duration_seconds: 60,
            org_id: "test-org".to_string(),
            timeout_seconds: None,
            ignore_tls_errors: None,
            load_profile,
        }
    }

    async fn spawn_delayed_http_server(delay: Duration) -> (String, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let handle = tokio::spawn(async move {
            loop {
                let Ok((mut socket, _)) = listener.accept().await else {
                    break;
                };
                tokio::spawn(async move {
                    let mut buf = [0u8; 1024];
                    while let Ok(n) = socket.read(&mut buf).await {
                        if n == 0 {
                            break;
                        }
                        if !delay.is_zero() {
                            tokio::time::sleep(delay).await;
                        }
                        let resp = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\nok";
                        if socket.write_all(resp).await.is_err() {
                            break;
                        }
                    }
                });
            }
        });
        (format!("http://{}", addr), handle)
    }

    #[test]
    fn test_get_target_rps_constant() {
        let profile = LoadProfile {
            profile_type: ProfileType::CONSTANT,
            initial_rps: 10,
            target_rps: 50,
            ramp_up_seconds: 10,
            bursts: None,
        };
        let task = create_test_task(Some(profile));
        
        assert_eq!(get_target_rps(&task, 0), 50);
        assert_eq!(get_target_rps(&task, 30), 50);
        assert_eq!(get_target_rps(&task, 60), 50);

        let fallback_profile = LoadProfile {
            profile_type: ProfileType::CONSTANT,
            initial_rps: 75,
            target_rps: 0,
            ramp_up_seconds: 0,
            bursts: None,
        };
        let fallback_task = create_test_task(Some(fallback_profile));
        assert_eq!(get_target_rps(&fallback_task, 0), 75);
    }

    #[test]
    fn test_get_target_rps_ramp_up() {
        let profile = LoadProfile {
            profile_type: ProfileType::RampUp,
            initial_rps: 10,
            target_rps: 50,
            ramp_up_seconds: 20,
            bursts: None,
        };
        let task = create_test_task(Some(profile));
        
        assert_eq!(get_target_rps(&task, 0), 10);
        assert_eq!(get_target_rps(&task, 10), 30);
        assert_eq!(get_target_rps(&task, 20), 50);
        assert_eq!(get_target_rps(&task, 30), 50);
    }

    #[test]
    fn test_get_target_rps_spike() {
        let profile = LoadProfile {
            profile_type: ProfileType::SPIKE,
            initial_rps: 10,
            target_rps: 50,
            ramp_up_seconds: 0,
            bursts: None,
        };
        let task = create_test_task(Some(profile));
        
        assert_eq!(get_target_rps(&task, 0), 10);
        assert_eq!(get_target_rps(&task, 15), 30);
        assert_eq!(get_target_rps(&task, 30), 50);
        assert_eq!(get_target_rps(&task, 45), 30);
        assert_eq!(get_target_rps(&task, 60), 10);
    }

    #[test]
    fn test_get_target_rps_burst() {
        let bursts = vec![
            BurstConfig {
                start_second: 10,
                duration_seconds: 5,
                rps: 200,
            },
            BurstConfig {
                start_second: 40,
                duration_seconds: 10,
                rps: 300,
            },
        ];
        let profile = LoadProfile {
            profile_type: ProfileType::BURST,
            initial_rps: 20,
            target_rps: 0,
            ramp_up_seconds: 0,
            bursts: Some(bursts),
        };
        let task = create_test_task(Some(profile));
        
        assert_eq!(get_target_rps(&task, 0), 20);
        assert_eq!(get_target_rps(&task, 9), 20);
        assert_eq!(get_target_rps(&task, 10), 200);
        assert_eq!(get_target_rps(&task, 14), 200);
        assert_eq!(get_target_rps(&task, 15), 20);
        assert_eq!(get_target_rps(&task, 39), 20);
        assert_eq!(get_target_rps(&task, 40), 300);
        assert_eq!(get_target_rps(&task, 49), 300);
        assert_eq!(get_target_rps(&task, 50), 20);
    }

    #[tokio::test]
    async fn test_open_loop_maintains_rate_despite_200ms_server_latency() {
        // Under the old closed-loop code, rps=100 gave concurrency=50 -> fine at 200ms (max 250),
        // so test with rps=200 and 200ms delay (old concurrency=50 was capped at 50/0.2 = 250;
        // at 300ms delay concurrency=50 caps at 166 RPS < 200). With 400ms delay, closed-loop
        // concurrency=50 caps at 125 RPS, whereas open-loop must issue ~200 RPS over 2s (~400 reqs).
        let (url, server_handle) = spawn_delayed_http_server(Duration::from_millis(400)).await;
        let http_cfg = HttpConfig {
            timeout_seconds: 5,
            max_idle_connections: 256,
            connect_timeout_seconds: 2,
        };
        let client = HttpClient::new(&http_cfg).unwrap();
        let executor = TaskExecutor::new(client, "test-worker".to_string());

        let mut task = create_test_task(Some(LoadProfile {
            profile_type: ProfileType::CONSTANT,
            initial_rps: 200,
            target_rps: 200,
            ramp_up_seconds: 0,
            bursts: None,
        }));
        task.target_url = url;
        task.rps = 200;
        task.duration_seconds = 2;

        let results = Arc::new(StdMutex::new(Vec::<WorkerResult>::new()));
        let results_clone = results.clone();
        let cancelled = Arc::new(AtomicBool::new(false));

        executor
            .execute(
                task,
                move |res| {
                    results_clone.lock().unwrap().push(res);
                },
                cancelled,
            )
            .await
            .unwrap();

        server_handle.abort();

        let captured = results.lock().unwrap();
        let total_reqs: u64 = captured.iter().map(|r| r.total_requests).sum();
        let success_reqs: u64 = captured.iter().map(|r| r.success_count).sum();
        assert_eq!(total_reqs, success_reqs);
        // 200 RPS * 2s = 400 expected requests; allow slight OS scheduling tolerance (>= 360)
        // which strictly exceeds the old closed-loop ceiling of 50 / 0.4s * 2s = 250 requests.
        assert!(
            total_reqs >= 360,
            "Expected open-loop to send ~400 requests despite 400ms latency, got {}",
            total_reqs
        );
    }

    #[tokio::test]
    async fn test_coordinated_omission_accounts_for_intended_send_time_delay() {
        // Force max_inflight=1 against a 100ms target while scheduling at 50 RPS (20ms interval).
        // Requests wait in queue behind previous 100ms requests, so intended-send-time latency
        // must grow well past the 100ms service time (e.g. > 300ms for later requests).
        let (url, server_handle) = spawn_delayed_http_server(Duration::from_millis(100)).await;
        let http_cfg = HttpConfig {
            timeout_seconds: 5,
            max_idle_connections: 16,
            connect_timeout_seconds: 2,
        };
        let client = HttpClient::new(&http_cfg).unwrap();
        let executor = TaskExecutor::new(client, "test-worker".to_string()).with_max_inflight(1);

        let mut task = create_test_task(None);
        task.target_url = url;
        task.rps = 50;
        task.duration_seconds = 1;

        let results = Arc::new(StdMutex::new(Vec::<WorkerResult>::new()));
        let results_clone = results.clone();
        let cancelled = Arc::new(AtomicBool::new(false));

        executor
            .execute(
                task,
                move |res| {
                    results_clone.lock().unwrap().push(res);
                },
                cancelled,
            )
            .await
            .unwrap();

        server_handle.abort();

        let captured = results.lock().unwrap();
        assert!(!captured.is_empty(), "Expected flushed WorkerResult");
        let max_p99 = captured
            .iter()
            .map(|r| r.p99_latency_ms)
            .fold(0.0_f64, f64::max);
        let max_lat = captured
            .iter()
            .map(|r| r.max_latency_ms)
            .fold(0.0_f64, f64::max);
        assert!(
            max_lat > 300.0 && max_p99 > 200.0,
            "Expected CO-corrected latency to capture queue delay (>300ms max, >200ms p99), got max={}ms p99={}ms",
            max_lat,
            max_p99
        );
    }
}
