package com.loadtest.model;

import lombok.Data;
import lombok.Builder;
import lombok.NoArgsConstructor;
import lombok.AllArgsConstructor;
import org.springframework.data.annotation.Id;
import org.springframework.data.mongodb.core.index.Indexed;
import org.springframework.data.mongodb.core.mapping.Document;
import java.time.Instant;
import java.util.Map;

@Data
@Builder
@NoArgsConstructor
@AllArgsConstructor
@Document(collection = "metrics")
public class Metric {
    @Id
    private String id;
    @Indexed
    private String scenarioId;
    @Indexed
    private String executionId;
    private String workerId;
    
    @Indexed
    private Instant timestamp;
    private long latencyMs;
    private double minLatencyMs;
    private double avgLatencyMs;
    private double p50LatencyMs;
    private double p90LatencyMs;
    private double p95LatencyMs;
    private double p99LatencyMs;
    private double p999LatencyMs;
    private double maxLatencyMs;
    private double actualRps;

    private int statusCode;
    private boolean success;
    private String errorMessage;
    
    // Aggregated data
    private int requestCount;
    private long successCount;
    private long errorCount;
    private Map<String, Long> statusCodeCounts;
    private Map<String, Long> errorTypes;
    private String histogramB64;
}
