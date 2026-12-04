package com.repopilot.it;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.repopilot.modules.experiment.service.WorkService;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.http.ResponseEntity;
import org.springframework.test.context.ActiveProfiles;

import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.Callable;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

import static org.assertj.core.api.Assertions.assertThat;

/**
 * V2 重构 Step 1：按 ID 抢占（{@code POST /internal/v1/work/claim-one}）。
 *
 * <p>取代原来的"5 倍候选无锁扫表 + 逐行 {@code SKIP LOCKED} 重新校验 + 外层死锁重试"。
 * 抢占判定收敛成<b>一条 UPDATE</b>，所以这里要证明的正是那条 UPDATE 的边界：
 * 并发只有一个赢家、重复投递幂等、退避与终态不可抢、串行门控不能绕过、
 * 抢输的一方不留孤儿 Attempt。
 *
 * <p>全部跑在真 HTTP + 真 MySQL 上。把 WHERE 里任一条件删掉，对应用例会红。
 */
@ActiveProfiles("it")
@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
@DisplayName("V2 Step 1 按 ID 抢占")
class ClaimByIdIT extends AbstractExecutionIT {

    @Autowired
    private WorkService workService;

    @Test
    @DisplayName("并发抢占同一 Run：恰好一个赢家，Attempt 只有一条")
    void concurrentClaimOneGivesExactlyOneWinner() throws Exception {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());
        String runId = runIdOf(experimentId, "QUEUED");
        assertThat(runId).isNotNull();

        AtomicInteger workers = new AtomicInteger();
        List<ResponseEntity<String>> responses = fire(8, () ->
                claimOne("one-worker-" + workers.incrementAndGet(), "RUN", runId, "RUN:MOCK"));

        long ok = responses.stream().filter(r -> r.getStatusCode().value() == 200).count();
        long conflicted = responses.stream().filter(r -> r.getStatusCode().value() == 409).count();
        assertThat(ok).as("恰好一个 Worker 抢到").isEqualTo(1);
        assertThat(conflicted).isEqualTo(7);
        assertThat(responses.stream()
                .filter(r -> r.getStatusCode().value() == 409)
                .allMatch(r -> "NOT_CLAIMABLE".equals(codeOf(r))))
                .as("抢输的一方必须收到 NOT_CLAIMABLE，而不是笼统的 409")
                .isTrue();

        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?", runId)).isEqualTo(1);
        assertThat(runStatus(runId)).isEqualTo("RUNNING");
    }

    @Test
    @DisplayName("重复投递幂等：第二次抢占 409，不产生第二条 Attempt")
    void duplicateClaimOneIsIdempotent() {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());
        String runId = runIdOf(experimentId, "QUEUED");

        ResponseEntity<String> first = claimOne("dup-worker", "RUN", runId, "RUN:MOCK");
        assertThat(first.getStatusCode().value()).isEqualTo(200);
        String attemptId = data(first).path("attemptId").asText();
        assertThat(attemptId).isNotBlank();

        ResponseEntity<String> second = claimOne("dup-worker-2", "RUN", runId, "RUN:MOCK");
        assertThat(second.getStatusCode().value()).isEqualTo(409);
        assertThat(codeOf(second)).isEqualTo("NOT_CLAIMABLE");
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?", runId)).isEqualTo(1);
    }

    @Test
    @DisplayName("退避未到点不可抢；到点后重试抢到的是第二次 Attempt")
    void retryBackoffBlocksClaimUntilDue() {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());
        String runId = runIdOf(experimentId, "QUEUED");

        JsonNode task = data(claimOne("retry-worker", "RUN", runId, "RUN:MOCK"));
        String attemptId = task.path("attemptId").asText();
        String token = task.path("leaseToken").asText();

        // 可重试失败 → Run 保持 RUNNING，写 next_retry_at
        assertThat(fail(attemptId, token, "MODEL_UNAVAILABLE", true).getStatusCode().value())
                .isEqualTo(200);
        assertThat(count("SELECT COUNT(*) FROM evaluation_runs WHERE id = ? AND next_retry_at IS NOT NULL",
                runId)).isEqualTo(1);

        ResponseEntity<String> tooEarly = claimOne("retry-worker-2", "RUN", runId, "RUN:MOCK");
        assertThat(tooEarly.getStatusCode().value()).isEqualTo(409);
        assertThat(codeOf(tooEarly)).isEqualTo("NOT_CLAIMABLE");

        // 把退避时间推到过去，模拟"到点"
        jdbc.update("UPDATE evaluation_runs SET next_retry_at = DATE_SUB(UTC_TIMESTAMP(3), INTERVAL 1 SECOND)"
                + " WHERE id = ?", runId);
        ResponseEntity<String> due = claimOne("retry-worker-3", "RUN", runId, "RUN:MOCK");
        assertThat(due.getStatusCode().value()).isEqualTo(200);
        assertThat(data(due).path("attemptNo").asInt()).isEqualTo(2);
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?", runId)).isEqualTo(2);
    }

    @Test
    @DisplayName("能力不匹配：409 而不是把消息变成毒丸")
    void capabilityMismatchIsNotClaimable() {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());
        String runId = runIdOf(experimentId, "QUEUED");

        // 该 Run 的 runner_type 是 MOCK，用 EVAL 能力来抢必然抢不到
        ResponseEntity<String> wrong = claimOne("cap-worker", "RUN", runId, "EVAL:output.non_empty");
        assertThat(wrong.getStatusCode().value()).isEqualTo(409);
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?", runId)).isZero();
        assertThat(runStatus(runId)).isEqualTo("QUEUED");
    }

    @Test
    @DisplayName("评测 Job 串行门控：前序未终态时后一个 409，前序完成后可抢")
    void evaluationJobSerialGateIsEnforcedByTheSameUpdate() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"$.output\"}"),
                item("answer.exact_match", 2, "{\"outputPath\":\"$.output\",\"expectedPath\":\"$.expected\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());
        String runId = runIdOf(experimentId, "QUEUED");

        JsonNode runTask = data(claimOne("gate-worker", "RUN", runId, "RUN:MOCK"));
        completeRunTask(runTask);

        List<String> jobIds = jdbc.queryForList("""
                SELECT j.id FROM evaluation_jobs j
                JOIN evaluation_plan_items i ON i.id = j.evaluation_plan_item_id
                WHERE j.run_id = ? ORDER BY i.execution_order ASC
                """, String.class, runId);
        assertThat(jobIds).hasSize(2);

        ResponseEntity<String> second = claimOne("gate-worker-2", "EVALUATION", jobIds.get(1),
                "EVAL:output.non_empty,EVAL:answer.exact_match");
        assertThat(second.getStatusCode().value()).isEqualTo(409);
        assertThat(codeOf(second)).isEqualTo("NOT_CLAIMABLE");

        ResponseEntity<String> first = claimOne("gate-worker-3", "EVALUATION", jobIds.get(0),
                "EVAL:output.non_empty,EVAL:answer.exact_match");
        assertThat(first.getStatusCode().value()).isEqualTo(200);
        JsonNode jobTask = data(first);
        assertThat(jobTask.path("kind").asText()).isEqualTo("EVALUATION");
        assertThat(jobTask.path("jobId").asText()).isEqualTo(jobIds.get(0));

        // 第一个 Job 终态后：链式派发把第二个 Job 的唤醒写进 Outbox，
        // 且此时再抢第二个 Job 就能成功（门控条件已满足）
        jdbc.update("DELETE FROM outbox_events WHERE aggregate_id = ?", jobIds.get(1));
        completeClaimed(jobTask, "PASS", new java.math.BigDecimal("1.0"), "ok",
                "[]", "{\"ok\":true}", "RULE");
        assertThat(count("SELECT COUNT(*) FROM outbox_events WHERE aggregate_id = ?"
                + " AND event_type = 'evaluation.ready'", jobIds.get(1)))
                .as("Job 终态必须在同一事务里补发下一个 Job 的唤醒")
                .isEqualTo(1);

        ResponseEntity<String> next = claimOne("gate-worker-4", "EVALUATION", jobIds.get(1),
                "EVAL:output.non_empty,EVAL:answer.exact_match");
        assertThat(next.getStatusCode().value()).isEqualTo(200);
    }

    @Test
    @DisplayName("巡逻重投：超时无人认领的 Run 与可执行 Job 都会被重新投递")
    void maintenanceRedispatchesOrphans() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"$.output\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());
        String runId = runIdOf(experimentId, "QUEUED");

        jdbc.update("DELETE FROM outbox_events");
        jdbc.update("UPDATE evaluation_runs SET updated_at = DATE_SUB(UTC_TIMESTAMP(3), INTERVAL 10 MINUTE)"
                + " WHERE id = ?", runId);

        WorkService.MaintenanceResult first = workService.maintain();
        assertThat(first.redispatched()).isGreaterThanOrEqualTo(1);
        assertThat(count("SELECT COUNT(*) FROM outbox_events WHERE aggregate_id = ?"
                + " AND event_type = 'run.ready'", runId))
                .as("无人认领的 Run 必须被重新投递")
                .isEqualTo(1);

        // 同一任务在节流窗口内不会被重复重投
        jdbc.update("DELETE FROM outbox_events");
        WorkService.MaintenanceResult again = workService.maintain();
        assertThat(again.redispatched()).isZero();
        assertThat(count("SELECT COUNT(*) FROM outbox_events")).isZero();

        // 评测 Job 的孤儿重投：只有"前序已终态"的那一个可执行，另一个不能投
        JsonNode runTask = data(claimOne("orphan-worker", "RUN", runId, "RUN:MOCK"));
        completeRunTask(runTask);
        List<String> jobIds = jdbc.queryForList("""
                SELECT j.id FROM evaluation_jobs j
                JOIN evaluation_plan_items i ON i.id = j.evaluation_plan_item_id
                WHERE j.run_id = ? ORDER BY i.execution_order ASC
                """, String.class, runId);
        assertThat(jobIds).hasSize(1);

        jdbc.update("DELETE FROM outbox_events");
        jdbc.update("UPDATE evaluation_jobs SET updated_at = DATE_SUB(UTC_TIMESTAMP(3), INTERVAL 10 MINUTE)"
                + " WHERE run_id = ?", runId);
        workService.maintain();
        assertThat(count("SELECT COUNT(*) FROM outbox_events WHERE aggregate_id = ?"
                + " AND event_type = 'evaluation.ready'", jobIds.get(0)))
                .as("孤儿评测 Job 必须被重新投递")
                .isEqualTo(1);
    }

    // ------------------------------------------------------------------ 辅助

    private ResponseEntity<String> claimOne(String workerId, String kind, String id,
                                            String... capabilities) {
        ObjectNode body = objectMapper.createObjectNode();
        body.put("workerId", workerId);
        body.put("kind", kind);
        body.put("id", id);
        for (String capability : capabilities) {
            // 允许调用方写成一个逗号串，避免 varargs 把 "EVAL:a,EVAL:b" 当成单个能力
            for (String part : capability.split(",")) {
                if (!part.isBlank()) {
                    body.withArray("capabilities").add(part.trim());
                }
            }
        }
        return workerPost("/internal/v1/work/claim-one", body);
    }

    private List<ResponseEntity<String>> fire(int threads, Callable<ResponseEntity<String>> task)
            throws Exception {
        ExecutorService pool = Executors.newFixedThreadPool(threads);
        CountDownLatch ready = new CountDownLatch(threads);
        CountDownLatch go = new CountDownLatch(1);
        try {
            List<Future<ResponseEntity<String>>> futures = new ArrayList<>(threads);
            for (int i = 0; i < threads; i++) {
                futures.add(pool.submit(() -> {
                    ready.countDown();
                    go.await();
                    return task.call();
                }));
            }
            assertThat(ready.await(10, TimeUnit.SECONDS)).isTrue();
            go.countDown();
            List<ResponseEntity<String>> results = new ArrayList<>(threads);
            for (Future<ResponseEntity<String>> future : futures) {
                results.add(future.get(30, TimeUnit.SECONDS));
            }
            return results;
        } finally {
            pool.shutdownNow();
        }
    }

    /**
     * 提交一次成功执行并断言封口成功。
     *
     * <p>走的是真实协议：先上报样例事件拿到受理清单，再用清单摘要封口——
     * 少了这一步 {@code expectedEventCount}/{@code eventManifestSha256} 对不上，封口会被拒。
     */
    private void completeRunTask(JsonNode task) {
        String attemptId = task.path("attemptId").asText();
        String token = task.path("leaseToken").asText();
        List<String> eventIds = appendEvents(attemptId, token, sampleEvents());
        ResponseEntity<String> response = complete(attemptId, token, "SUCCESS",
                objectMapper.createObjectNode().put("answer", "42"), eventIds);
        assertThat(response.getStatusCode().value())
                .as("Run 封口: %s", response.getBody()).isEqualTo(200);
    }
}
