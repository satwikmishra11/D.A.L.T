package com.loadtest.model;

import lombok.Data;
import lombok.Builder;
import lombok.AllArgsConstructor;
import lombok.NoArgsConstructor;
import java.time.Instant;

@Data
@Builder
@NoArgsConstructor
@AllArgsConstructor
public class WorkerResult {
    private String scenarioId; // Added for context
    private String executionId;
    private String taskId;
    private String workerId;
    private Instant timestamp;
    
    private long latencyMs;
    private int statusCode;
    private boolean success;
    private String error;
    
    // Batch results
    private int totalRequests;
    private int successCount;
    private int errorCount;
    private double minLatencyMs;
    private double avgLatencyMs;
    private double p50LatencyMs;
    private double p90LatencyMs;
    private double p95LatencyMs;
    private double p99LatencyMs;
    private double p999LatencyMs;
    private double maxLatencyMs;
    private double actualRps;
    private String histogramB64;
    private String errorMsg;
    
    private java.util.Map<Integer, Long> statusCodes;
    private java.util.Map<String, Long> errorTypes;
}