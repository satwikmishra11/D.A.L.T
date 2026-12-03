use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use hdrhistogram::serialization::Deserializer;
use hdrhistogram::Histogram;
use serde::Serialize;
use std::io::{self, Cursor, Read};

#[derive(Serialize)]
struct Summary {
    count: u64,
    min_ms: f64,
    mean_ms: f64,
    p50_ms: f64,
    p90_ms: f64,
    p95_ms: f64,
    p99_ms: f64,
    p999_ms: f64,
    max_ms: f64,
}

fn main() {
    let mut input = String::new();
    io::stdin().read_to_string(&mut input).expect("read stdin");
    let payloads: Vec<String> = serde_json::from_str(&input).expect("JSON array of base64 histograms");

    let mut merged: Option<Histogram<u64>> = None;
    let mut deserializer = Deserializer::new();

    for b64 in payloads {
        if b64.is_empty() {
            continue;
        }
        let raw = BASE64.decode(b64.trim()).expect("valid base64");
        let hist: Histogram<u64> = deserializer
            .deserialize(&mut Cursor::new(raw))
            .expect("valid v2deflate histogram");
        match &mut merged {
            Some(acc) => acc.add(&hist).expect("merge histograms"),
            None => merged = Some(hist),
        }
    }

    let summary = match merged {
        Some(h) if !h.is_empty() => Summary {
            count: h.len(),
            min_ms: h.min() as f64 / 1000.0,
            mean_ms: h.mean() / 1000.0,
            p50_ms: h.value_at_percentile(50.0) as f64 / 1000.0,
            p90_ms: h.value_at_percentile(90.0) as f64 / 1000.0,
            p95_ms: h.value_at_percentile(95.0) as f64 / 1000.0,
            p99_ms: h.value_at_percentile(99.0) as f64 / 1000.0,
            p999_ms: h.value_at_percentile(99.9) as f64 / 1000.0,
            max_ms: h.max() as f64 / 1000.0,
        },
        _ => Summary {
            count: 0,
            min_ms: 0.0,
            mean_ms: 0.0,
            p50_ms: 0.0,
            p90_ms: 0.0,
            p95_ms: 0.0,
            p99_ms: 0.0,
            p999_ms: 0.0,
            max_ms: 0.0,
        },
    };

    println!("{}", serde_json::to_string(&summary).unwrap());
}
