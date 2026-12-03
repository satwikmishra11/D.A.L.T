package com.loadtest.model;

import lombok.Data;
import lombok.Builder;
import lombok.AllArgsConstructor;
import lombok.NoArgsConstructor;
import java.time.Instant;
import java.util.Map;
import java.util.List;
import java.util.ArrayList;

@Data
@Builder
@NoArgsConstructor
@AllArgsConstructor
public class WorkerTask {
    private String taskId;
    private String executionId;
    private String scenarioId;
    private String orgId;
    private String targetUrl;
    private HttpMethod method;
    private Map<String, String> headers;
    private String body;
    
    private int rps;
    private int durationSeconds;
    private Instant startTime;
    private Integer timeoutSeconds;
    private Boolean ignoreTlsErrors;
    private LoadProfile loadProfile;

    public static List<WorkerTask> fromScenario(LoadTestScenario scenario, String executionId) {
        List<WorkerTask> tasks = new ArrayList<>();
        int workers = scenario.getNumWorkers() > 0 ? scenario.getNumWorkers() : 1;

        for (int i = 0; i < workers; i++) {
            LoadProfile workerProfile = splitProfileForWorker(scenario.getLoadProfile(), i, workers);
            int baseRps = 10;
            if (workerProfile != null) {
                baseRps = workerProfile.getTargetRps() > 0
                        ? workerProfile.getTargetRps()
                        : workerProfile.getInitialRps();
                if (baseRps <= 0) baseRps = 1;
            }

            tasks.add(WorkerTask.builder()
                    .taskId(executionId + "-w" + i)
                    .executionId(executionId)
                    .scenarioId(scenario.getId())
                    .orgId(scenario.getUserId() != null ? scenario.getUserId() : "default-org")
                    .targetUrl(scenario.getTargetUrl())
                    .method(scenario.getMethod())
                    .headers(scenario.getHeaders())
                    .body(scenario.getBody())
                    .rps(baseRps)
                    .durationSeconds(scenario.getDurationSeconds())
                    .startTime(Instant.now())
                    .timeoutSeconds(30)
                    .ignoreTlsErrors(scenario.isIgnoreTlsErrors())
                    .loadProfile(workerProfile)
                    .build());
        }
        return tasks;
    }

    private static int distributeRps(int total, int workerIndex, int workers) {
        if (total <= 0) {
            return 0;
        }
        int base = total / workers;
        int rem = total % workers;
        return base + (workerIndex < rem ? 1 : 0);
    }

    private static LoadProfile splitProfileForWorker(LoadProfile source, int workerIndex, int workers) {
        if (source == null) {
            return null;
        }
        List<BurstConfig> splitBursts = null;
        if (source.getBursts() != null) {
            splitBursts = new ArrayList<>(source.getBursts().size());
            for (BurstConfig b : source.getBursts()) {
                splitBursts.add(BurstConfig.builder()
                        .startSecond(b.getStartSecond())
                        .durationSeconds(b.getDurationSeconds())
                        .rps(distributeRps(b.getRps(), workerIndex, workers))
                        .build());
            }
        }
        return LoadProfile.builder()
                .type(source.getType())
                .initialRps(distributeRps(source.getInitialRps(), workerIndex, workers))
                .targetRps(distributeRps(source.getTargetRps(), workerIndex, workers))
                .rampUpSeconds(source.getRampUpSeconds())
                .bursts(splitBursts)
                .build();
    }
}

