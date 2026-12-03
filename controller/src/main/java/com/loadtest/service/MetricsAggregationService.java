package com.loadtest.service;

import com.loadtest.model.LoadTestScenario;
import com.loadtest.model.Metric;
import com.loadtest.model.ScenarioStats;
import com.loadtest.model.WorkerResult;
import com.loadtest.repository.MetricRepository;
import com.loadtest.repository.ScenarioRepository;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import org.HdrHistogram.Histogram;
import org.springframework.stereotype.Service;

import java.nio.ByteBuffer;
import java.time.Duration;
import java.time.Instant;
import java.util.Base64;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.concurrent.ConcurrentHashMap;

@Slf4j
@Service
@RequiredArgsConstructor
public class MetricsAggregationService {

    private final MetricRepository metricRepository;
    private final ScenarioRepository scenarioRepository;
    private final Map<String, String> executionToScenarioCache = new ConcurrentHashMap<>();
    private final Map<String, String> scenarioToLatestExecutionCache = new ConcurrentHashMap<>();

    public void registerExecution(String scenarioId, String executionId) {
        if (scenarioId != null && executionId != null) {
            executionToScenarioCache.put(executionId, scenarioId);
            scenarioToLatestExecutionCache.put(scenarioId, executionId);
        }
    }

    public String extractExecutionId(WorkerResult result) {
        if (result.getExecutionId() != null && !result.getExecutionId().isBlank()) {
            return result.getExecutionId();
        }
        String taskId = result.getTaskId();
        if (taskId != null && taskId.contains("-w")) {
            return taskId.substring(0, taskId.lastIndexOf("-w"));
        }
        return null;
    }

    public String getScenarioIdForTask(String taskId) {
        if (taskId == null || !taskId.contains("-w")) {
            return null;
        }
        String executionId = taskId.substring(0, taskId.lastIndexOf("-w"));
        return executionToScenarioCache.computeIfAbsent(executionId, execId ->
            scenarioRepository.findByLastExecutionId(execId)
                .map(LoadTestScenario::getId)
                .orElse(null)
        );
    }

    private String resolveLatestExecutionId(String scenarioId) {
        return scenarioToLatestExecutionCache.computeIfAbsent(scenarioId, id ->
            scenarioRepository.findById(id)
                .map(LoadTestScenario::getLastExecutionId)
                .orElse(null)
        );
    }

    public void saveWorkerResult(WorkerResult result) {
        try {
            String executionId = extractExecutionId(result);
            String scenarioId = result.getScenarioId();
            if (scenarioId == null) {
                scenarioId = getScenarioIdForTask(result.getTaskId());
            }
            if (scenarioId == null) {
                log.warn("Could not map taskId {} to scenarioId", result.getTaskId());
                return;
            }

            int totalRequests = result.getTotalRequests() > 0 ? result.getTotalRequests() : 1;
            long successCount;
            long errorCount;
            if (result.getSuccessCount() > 0 || result.getErrorCount() > 0) {
                successCount = result.getSuccessCount();
                errorCount = result.getErrorCount();
            } else {
                successCount = result.isSuccess() ? totalRequests : 0L;
                errorCount = totalRequests - successCount;
            }

            int dominantStatusCode = 200;
            if (result.getStatusCode() > 0) {
                dominantStatusCode = result.getStatusCode();
            } else if (result.getStatusCodes() != null && !result.getStatusCodes().isEmpty()) {
                dominantStatusCode = result.getStatusCodes().entrySet().stream()
                        .max(Map.Entry.comparingByValue())
                        .map(Map.Entry::getKey)
                        .orElse(200);
            } else if (errorCount > 0 && successCount == 0) {
                dominantStatusCode = 500;
            }

            Map<String, Long> statusCodeCounts = new HashMap<>();
            if (result.getStatusCodes() != null && !result.getStatusCodes().isEmpty()) {
                result.getStatusCodes().forEach((code, cnt) -> {
                    if (code != null && cnt != null && cnt > 0) {
                        statusCodeCounts.merge(String.valueOf(code), cnt, Long::sum);
                    }
                });
            } else {
                if (successCount > 0) {
                    statusCodeCounts.merge(String.valueOf(dominantStatusCode), successCount, Long::sum);
                }
                if (errorCount > 0) {
                    statusCodeCounts.merge(String.valueOf(dominantStatusCode >= 400 ? dominantStatusCode : 500), errorCount, Long::sum);
                }
            }

            String errorMsg = result.getError();
            if (errorMsg == null && result.getErrorMsg() != null) {
                errorMsg = result.getErrorMsg();
            }
            if (errorMsg == null && result.getErrorTypes() != null && !result.getErrorTypes().isEmpty()) {
                errorMsg = result.getErrorTypes().entrySet().stream()
                        .max(Map.Entry.comparingByValue())
                        .map(Map.Entry::getKey)
                        .orElse(null);
            }

            double avgLatencyMs = result.getAvgLatencyMs() > 0 ? result.getAvgLatencyMs() : result.getLatencyMs();

            Metric metric = Metric.builder()
                    .scenarioId(scenarioId)
                    .executionId(executionId)
                    .workerId(result.getWorkerId())
                    .timestamp(result.getTimestamp() != null ? result.getTimestamp() : Instant.now())
                    .latencyMs(Math.round(avgLatencyMs))
                    .minLatencyMs(result.getMinLatencyMs())
                    .avgLatencyMs(avgLatencyMs)
                    .p50LatencyMs(result.getP50LatencyMs())
                    .p90LatencyMs(result.getP90LatencyMs())
                    .p95LatencyMs(result.getP95LatencyMs())
                    .p99LatencyMs(result.getP99LatencyMs())
                    .p999LatencyMs(result.getP999LatencyMs())
                    .maxLatencyMs(result.getMaxLatencyMs())
                    .actualRps(result.getActualRps())
                    .success(errorCount == 0)
                    .statusCode(dominantStatusCode)
                    .errorMessage(errorMsg)
                    .requestCount(totalRequests)
                    .successCount(successCount)
                    .errorCount(errorCount)
                    .statusCodeCounts(statusCodeCounts)
                    .errorTypes(result.getErrorTypes())
                    .histogramB64(result.getHistogramB64())
                    .build();

            metricRepository.save(metric);
        } catch (Exception e) {
            log.error("Failed to save metric", e);
        }
    }

    public ScenarioStats getRealTimeStats(String scenarioId, int seconds) {
        Instant now = Instant.now();
        Instant start = now.minusSeconds(seconds);
        String executionId = resolveLatestExecutionId(scenarioId);

        List<Metric> metrics = executionId != null
                ? metricRepository.findByExecutionIdAndTimestampBetween(executionId, start, now)
                : metricRepository.findByScenarioIdAndTimestampBetween(scenarioId, start, now);

        return aggregateMetrics(scenarioId, metrics, now, seconds);
    }

    public ScenarioStats getAggregatedStats(String scenarioId) {
        Instant now = Instant.now();
        String executionId = resolveLatestExecutionId(scenarioId);

        List<Metric> metrics = executionId != null
                ? metricRepository.findByExecutionIdOrderByTimestampAsc(executionId)
                : metricRepository.findByScenarioIdOrderByTimestampAsc(scenarioId);

        return aggregateMetrics(scenarioId, metrics, now, null);
    }

    private ScenarioStats aggregateMetrics(
            String scenarioId,
            List<Metric> metrics,
            Instant now,
            Integer windowSeconds
    ) {
        if (metrics.isEmpty()) {
            return ScenarioStats.builder()
                    .scenarioId(scenarioId)
                    .lastUpdated(now)
                    .statusCodeDistribution(new HashMap<>())
                    .errorTypeDistribution(new HashMap<>())
                    .build();
        }

        long totalReqs = 0;
        long successReqs = 0;
        long failedReqs = 0;
        double weightedAvgSum = 0;
        double weightedP50Sum = 0;
        double weightedP90Sum = 0;
        double weightedP95Sum = 0;
        double weightedP99Sum = 0;
        double weightedP999Sum = 0;
        double minLatency = Double.MAX_VALUE;
        double maxLatency = 0;

        Map<Integer, Long> statusDist = new HashMap<>();
        Map<String, Long> errorDist = new HashMap<>();
        Map<Long, Long> perSecondReqs = new TreeMap<>();
        Histogram mergedHistogram = null;

        Instant earliest = null;
        Instant latest = null;

        for (Metric m : metrics) {
            long count = m.getRequestCount() > 0 ? m.getRequestCount() : 1L;
            totalReqs += count;

            long mSuccess;
            long mFail;
            if (m.getSuccessCount() > 0 || m.getErrorCount() > 0) {
                mSuccess = m.getSuccessCount();
                mFail = m.getErrorCount();
            } else {
                mSuccess = m.isSuccess() ? count : 0L;
                mFail = count - mSuccess;
            }
            successReqs += mSuccess;
            failedReqs += mFail;

            double mAvg = m.getAvgLatencyMs() > 0 ? m.getAvgLatencyMs() : m.getLatencyMs();
            double mMin = m.getMinLatencyMs() > 0 ? m.getMinLatencyMs() : mAvg;
            double mMax = m.getMaxLatencyMs() > 0 ? m.getMaxLatencyMs() : mAvg;

            weightedAvgSum += mAvg * count;
            weightedP50Sum += (m.getP50LatencyMs() > 0 ? m.getP50LatencyMs() : mAvg) * count;
            weightedP90Sum += (m.getP90LatencyMs() > 0 ? m.getP90LatencyMs() : mAvg) * count;
            weightedP95Sum += (m.getP95LatencyMs() > 0 ? m.getP95LatencyMs() : mAvg) * count;
            weightedP99Sum += (m.getP99LatencyMs() > 0 ? m.getP99LatencyMs() : mAvg) * count;
            weightedP999Sum += (m.getP999LatencyMs() > 0 ? m.getP999LatencyMs() : mAvg) * count;

            minLatency = Math.min(minLatency, mMin);
            maxLatency = Math.max(maxLatency, mMax);

            if (m.getStatusCodeCounts() != null && !m.getStatusCodeCounts().isEmpty()) {
                m.getStatusCodeCounts().forEach((k, v) -> {
                    if (v != null && v > 0) {
                        try {
                            statusDist.merge(Integer.parseInt(k), v, Long::sum);
                        } catch (NumberFormatException ignored) {
                        }
                    }
                });
            } else {
                statusDist.merge(m.getStatusCode(), count, Long::sum);
            }

            if (m.getErrorTypes() != null && !m.getErrorTypes().isEmpty()) {
                m.getErrorTypes().forEach((k, v) -> {
                    if (k != null && v != null && v > 0) {
                        errorDist.merge(k, v, Long::sum);
                    }
                });
            } else if (m.getErrorMessage() != null && mFail > 0) {
                errorDist.merge(m.getErrorMessage(), mFail, Long::sum);
            }

            if (m.getTimestamp() != null) {
                Instant ts = m.getTimestamp();
                if (earliest == null || ts.isBefore(earliest)) earliest = ts;
                if (latest == null || ts.isAfter(latest)) latest = ts;
                perSecondReqs.merge(ts.getEpochSecond(), count, Long::sum);
            }

            if (m.getHistogramB64() != null && !m.getHistogramB64().isEmpty()) {
                try {
                    byte[] raw = Base64.getDecoder().decode(m.getHistogramB64());
                    Histogram decoded = Histogram.decodeFromCompressedByteBuffer(ByteBuffer.wrap(raw), 0);
                    if (mergedHistogram == null) {
                        mergedHistogram = decoded;
                    } else {
                        mergedHistogram.add(decoded);
                    }
                } catch (Exception e) {
                    log.debug("Failed to decode worker HdrHistogram snapshot: {}", e.getMessage());
                }
            }
        }

        double avgLatency;
        double p50;
        double p75;
        double p90;
        double p95;
        double p99;
        double p999;

        if (mergedHistogram != null && mergedHistogram.getTotalCount() > 0) {
            avgLatency = mergedHistogram.getMean() / 1000.0;
            minLatency = mergedHistogram.getMinValue() / 1000.0;
            maxLatency = mergedHistogram.getMaxValue() / 1000.0;
            p50 = mergedHistogram.getValueAtPercentile(50.0) / 1000.0;
            p75 = mergedHistogram.getValueAtPercentile(75.0) / 1000.0;
            p90 = mergedHistogram.getValueAtPercentile(90.0) / 1000.0;
            p95 = mergedHistogram.getValueAtPercentile(95.0) / 1000.0;
            p99 = mergedHistogram.getValueAtPercentile(99.0) / 1000.0;
            p999 = mergedHistogram.getValueAtPercentile(99.9) / 1000.0;
        } else {
            avgLatency = totalReqs > 0 ? weightedAvgSum / totalReqs : 0;
            p50 = totalReqs > 0 ? weightedP50Sum / totalReqs : 0;
            p75 = totalReqs > 0 ? ((weightedP50Sum + weightedP90Sum) / 2.0) / totalReqs : 0;
            p90 = totalReqs > 0 ? weightedP90Sum / totalReqs : 0;
            p95 = totalReqs > 0 ? weightedP95Sum / totalReqs : 0;
            p99 = totalReqs > 0 ? weightedP99Sum / totalReqs : 0;
            p999 = totalReqs > 0 ? weightedP999Sum / totalReqs : 0;
        }

        double peakRps = perSecondReqs.values().stream()
                .mapToDouble(Long::doubleValue)
                .max()
                .orElse(0.0);

        double spanSeconds = 1.0;
        if (earliest != null && latest != null) {
            double betweenSecs = Duration.between(earliest, latest).toMillis() / 1000.0;
            spanSeconds = Math.max(1.0, betweenSecs + 1.0);
        }

        double rps;
        if (windowSeconds != null) {
            double effectiveWindow = Math.max(1.0, Math.min((double) windowSeconds, spanSeconds));
            rps = totalReqs / effectiveWindow;
        } else {
            rps = totalReqs / spanSeconds;
        }

        return ScenarioStats.builder()
                .scenarioId(scenarioId)
                .totalRequests(totalReqs)
                .successfulRequests(successReqs)
                .failedRequests(failedReqs)
                .successRate(totalReqs > 0 ? (double) successReqs / totalReqs : 0)
                .avgLatencyMs(avgLatency)
                .minLatencyMs(totalReqs > 0 ? minLatency : 0)
                .maxLatencyMs(maxLatency)
                .p50LatencyMs(p50)
                .p75LatencyMs(p75)
                .p90LatencyMs(p90)
                .p95LatencyMs(p95)
                .p99LatencyMs(p99)
                .p999LatencyMs(p999)
                .avgRps(rps)
                .currentRps(rps)
                .peakRps(peakRps)
                .statusCodeDistribution(statusDist)
                .errorTypeDistribution(errorDist)
                .lastUpdated(now)
                .lastWorkerTimestamp(latest)
                .build();
    }
}
