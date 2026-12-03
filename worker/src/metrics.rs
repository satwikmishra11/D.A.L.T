use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use hdrhistogram::serialization::{Serializer, V2DeflateSerializer};
use hdrhistogram::Histogram;

use std::collections::HashMap;

const HIST_LOW_US: u64 = 1;
const HIST_HIGH_US: u64 = 60 * 60 * 1000 * 1000;

/// Per-window latency and outcome aggregator backed by HdrHistogram.
///
/// Latency values passed to `record_success` and `record_error` are measured
/// from each request's intended send time (coordinated-omission corrected).
pub struct MetricsCollector {
    histogram: Histogram<u64>,
    success_count: u64,
    error_count: u64,
    status_codes: HashMap<u16, u64>,
    error_types: HashMap<String, u64>,
}

impl MetricsCollector {
    pub fn new() -> Self {
        Self {
            // Track latency from 1us to 1hr with 3 significant figures
            histogram: Histogram::<u64>::new_with_bounds(HIST_LOW_US, HIST_HIGH_US, 3).unwrap(),
            success_count: 0,
            error_count: 0,
            status_codes: HashMap::new(),
            error_types: HashMap::new(),
        }
    }

    pub fn record_success(&mut self, latency_us: u64, status_code: u16) {
        self.success_count += 1;
        *self.status_codes.entry(status_code).or_insert(0) += 1;
        let _ = self.histogram.record(latency_us.clamp(HIST_LOW_US, HIST_HIGH_US));
    }

    pub fn record_error(
        &mut self,
        latency_us: u64,
        status_code: Option<u16>,
        error_type: Option<String>,
    ) {
        self.error_count += 1;
        if let Some(code) = status_code {
            *self.status_codes.entry(code).or_insert(0) += 1;
        } else {
            *self.status_codes.entry(0).or_insert(0) += 1; // 0 for network errors
        }

        if let Some(err_type) = error_type {
            *self.error_types.entry(err_type).or_insert(0) += 1;
        }

        let _ = self.histogram.record(latency_us.clamp(HIST_LOW_US, HIST_HIGH_US));
    }

    pub fn total_requests(&self) -> u64 {
        self.success_count + self.error_count
    }

    pub fn reset(&mut self) {
        self.histogram.reset();
        self.success_count = 0;
        self.error_count = 0;
        self.status_codes.clear();
        self.error_types.clear();
    }

    pub fn get_stats(&self) -> MetricsSnapshot {
        if self.histogram.is_empty() {
            return MetricsSnapshot {
                count: self.total_requests(),
                success: self.success_count,
                error: self.error_count,
                status_codes: self.status_codes.clone(),
                error_types: self.error_types.clone(),
                min: 0,
                max: 0,
                mean: 0.0,
                p50: 0,
                p90: 0,
                p95: 0,
                p99: 0,
                p999: 0,
                histogram_b64: None,
            };
        }

        let mut encoded_buf = Vec::new();
        let histogram_b64 = V2DeflateSerializer::new()
            .serialize(&self.histogram, &mut encoded_buf)
            .ok()
            .map(|_| BASE64.encode(&encoded_buf));

        MetricsSnapshot {
            count: self.total_requests(),
            success: self.success_count,
            error: self.error_count,
            status_codes: self.status_codes.clone(),
            error_types: self.error_types.clone(),
            min: self.histogram.min(),
            max: self.histogram.max(),
            mean: self.histogram.mean(),
            p50: self.histogram.value_at_percentile(50.0),
            p90: self.histogram.value_at_percentile(90.0),
            p95: self.histogram.value_at_percentile(95.0),
            p99: self.histogram.value_at_percentile(99.0),
            p999: self.histogram.value_at_percentile(99.9),
            histogram_b64,
        }
    }
}

pub struct MetricsSnapshot {
    pub count: u64,
    pub success: u64,
    pub error: u64,
    pub status_codes: HashMap<u16, u64>,
    pub error_types: HashMap<String, u64>,
    pub min: u64,
    pub max: u64,
    pub mean: f64,
    pub p50: u64,
    pub p90: u64,
    pub p95: u64,
    pub p99: u64,
    pub p999: u64,
    pub histogram_b64: Option<String>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use hdrhistogram::serialization::Deserializer;
    use std::io::Cursor;

    #[test]
    fn test_records_both_success_and_error_latencies_and_roundtrips_v2() {
        let mut collector = MetricsCollector::new();
        for i in 1..=989 {
            collector.record_success(i * 10, 200);
        }
        for _ in 0..11 {
            collector.record_error(500_000, Some(500), None);
        }

        let stats = collector.get_stats();
        assert_eq!(stats.count, 1000);
        assert_eq!(stats.success, 989);
        assert_eq!(stats.error, 11);
        assert!(stats.p95 < 10_000);
        assert!(stats.p99 >= 490_000);
        assert!(stats.p999 >= 490_000);
        assert!(stats.max >= 500_000);

        let b64 = stats.histogram_b64.expect("encoded histogram present");
        let raw = BASE64.decode(b64).expect("valid base64");
        let decoded: Histogram<u64> = Deserializer::new()
            .deserialize(&mut Cursor::new(raw))
            .expect("valid v2deflate histogram");
        assert_eq!(decoded.len(), 1000);
        assert_eq!(decoded.value_at_percentile(99.9), stats.p999);
    }

    #[test]
    fn test_empty_snapshot_returns_zero_without_panic() {
        let collector = MetricsCollector::new();
        let stats = collector.get_stats();
        assert_eq!(stats.count, 0);
        assert_eq!(stats.min, 0);
        assert_eq!(stats.max, 0);
        assert_eq!(stats.p999, 0);
        assert!(stats.histogram_b64.is_none());
    }
}
