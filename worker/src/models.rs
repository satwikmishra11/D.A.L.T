use serde::{Deserialize, Serialize};
use chrono::{DateTime, Utc};
use std::collections::HashMap;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum HttpMethod {
    GET,
    POST,
    PUT,
    DELETE,
    PATCH,
    HEAD,
    OPTIONS,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkerTask {
    pub task_id: String,
    #[serde(default)]
    pub execution_id: String,
    #[serde(default)]
    pub scenario_id: String,
    pub target_url: String,
    pub method: HttpMethod,
    pub headers: Option<HashMap<String, String>>,
    pub body: Option<String>,
    pub rps: u32,
    pub duration_seconds: u32,
    #[serde(default)]
    pub org_id: String,
    #[serde(default)]
    pub timeout_seconds: Option<u32>,
    #[serde(default)]
    pub ignore_tls_errors: Option<bool>,
    pub load_profile: Option<LoadProfile>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum ProfileType {
    CONSTANT,
    #[serde(rename = "RAMP_UP", alias = "RAMP")]
    RampUp,
    SPIKE,
    BURST,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BurstConfig {
    #[serde(rename = "startSecond")]
    pub start_second: u32,
    #[serde(rename = "durationSeconds")]
    pub duration_seconds: u32,
    pub rps: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LoadProfile {
    #[serde(rename = "type")]
    pub profile_type: ProfileType,
    #[serde(rename = "initialRps")]
    pub initial_rps: u32,
    #[serde(rename = "targetRps")]
    pub target_rps: u32,
    #[serde(rename = "rampUpSeconds")]
    pub ramp_up_seconds: u32,
    pub bursts: Option<Vec<BurstConfig>>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkerResult {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scenario_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub execution_id: Option<String>,
    pub task_id: String,
    pub worker_id: String,
    pub timestamp: DateTime<Utc>,
    
    // Core stats
    pub success: bool,
    pub total_requests: u64,
    pub success_count: u64,
    pub error_count: u64,
    
    // Latency stats (ms)
    pub min_latency_ms: f64,
    pub avg_latency_ms: f64,
    pub p50_latency_ms: f64,
    pub p90_latency_ms: f64,
    pub p95_latency_ms: f64,
    pub p99_latency_ms: f64,
    pub p999_latency_ms: f64,
    pub max_latency_ms: f64,

    /// Base64-encoded HdrHistogram V2Deflate snapshot for exact cross-worker/window merging.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub histogram_b64: Option<String>,
    
    // Throughput
    pub actual_rps: f64,
    
    // Status codes tracking
    pub status_codes: HashMap<u16, u64>,
    
    // Detailed error types
    #[serde(default)]
    pub error_types: HashMap<String, u64>,
    
    pub error_msg: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "UPPERCASE")]
pub enum WorkerStatus {
    Idle,
    Busy,
    Draining,
    Offline,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkerHeartbeat {
    pub worker_id: String,
    pub timestamp: DateTime<Utc>,
    pub status: WorkerStatus,
    pub current_task_id: Option<String>,
    pub requests_processed: u64,
    pub cpu_usage: f32,
    pub memory_usage_mb: u64,
    pub active_threads: usize,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_camel_case_wire_compatibility_with_controller() {
        let java_task_json = r#"{
            "taskId": "exec-1-w0",
            "executionId": "exec-1",
            "scenarioId": "scen-1",
            "orgId": "user-1",
            "targetUrl": "http://bench-target:8090/",
            "method": "GET",
            "headers": null,
            "body": null,
            "rps": 500,
            "durationSeconds": 60,
            "timeoutSeconds": 30,
            "ignoreTlsErrors": false,
            "loadProfile": {
                "type": "RAMP",
                "initialRps": 100,
                "targetRps": 500,
                "rampUpSeconds": 20,
                "bursts": null
            }
        }"#;

        let task: WorkerTask = serde_json::from_str(java_task_json).expect("deserializes Java WorkerTask");
        assert_eq!(task.task_id, "exec-1-w0");
        assert_eq!(task.execution_id, "exec-1");
        assert_eq!(task.scenario_id, "scen-1");
        assert_eq!(task.duration_seconds, 60);
        let lp = task.load_profile.expect("load profile present");
        assert_eq!(lp.profile_type, ProfileType::RampUp);
        assert_eq!(lp.initial_rps, 100);
        assert_eq!(lp.target_rps, 500);

        let hb = WorkerHeartbeat {
            worker_id: "w-1".to_string(),
            timestamp: Utc::now(),
            status: WorkerStatus::Busy,
            current_task_id: Some("exec-1-w0".to_string()),
            requests_processed: 42,
            cpu_usage: 12.5,
            memory_usage_mb: 32,
            active_threads: 4,
        };
        let hb_json = serde_json::to_string(&hb).unwrap();
        assert!(hb_json.contains("\"workerId\":\"w-1\""));
        assert!(hb_json.contains("\"status\":\"BUSY\""));
        assert!(hb_json.contains("\"requestsProcessed\":42"));
    }
}