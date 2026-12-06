package com.repopilot.it;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.repopilot.common.id.Ulid;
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

    @Autowired
    private com.repopilot.common.worker.WorkerProperties props;

    @Autowired
    private com.repopilot.modules.trace.service.RunStore runStore;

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
    @DisplayName("重试预算耗尽：即使退避到点也 409，不再产生新 Attempt")
    void exhaustedAttemptBudgetIsNotClaimable() {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());
        String runId = runIdOf(experimentId, "QUEUED");

        // 第一次正常抢到并失败 → 产生 1 次 Attempt，安排在退避后重试
        JsonNode task = data(claimOne("budget-worker", "RUN", runId, "RUN:MOCK"));
        assertThat(fail(task.path("attemptId").asText(), task.path("leaseToken").asText(),
                "MODEL_UNAVAILABLE", true).getStatusCode().value()).isEqualTo(200);

        // 造出"除预算外全部条件都满足"的状态：RUNNING + 无活跃 Attempt + 退避已到点，
        // 并把 attempt_count 推到预算上限。
        //
        // 这一步是**关键**：如果只把 next_retry_at 清成 NULL，用例会因为
        // "退避条件不满足"而变绿，跟预算毫无关系——那样的测试什么都没证明。
        int maxAttempts = props.maxAttemptsPerRun();
        jdbc.update("""
                UPDATE evaluation_runs
                   SET attempt_count = ?, active_attempt_id = NULL, status = 'RUNNING',
                       next_retry_at = DATE_SUB(NOW(3), INTERVAL 1 SECOND)
                 WHERE id = ?
                """, maxAttempts, runId);

        // 断言一：HTTP 层 409（廉价预检命中，不进入写路径）
        ResponseEntity<String> blocked = claimOne("budget-worker-2", "RUN", runId, "RUN:MOCK");
        assertThat(blocked.getStatusCode().value()).isEqualTo(409);
        assertThat(codeOf(blocked)).isEqualTo("NOT_CLAIMABLE");
        assertThat(blocked.getBody()).contains("重试预算已耗尽");
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?", runId)).isEqualTo(1);

        // 断言二：**直接打那条 UPDATE**，绕开廉价预检。
        // 预检只是省一次写路径，权威判据是 WHERE；两处都实现同一条规则时，
        // 只测预检等于没测 WHERE——而 WHERE 才是并发下唯一真正生效的那道闸。
        int affected = runStore.claimById(runId, Ulid.newId(), maxAttempts + 1, maxAttempts,
                List.of("MOCK"), java.time.Instant.now());
        assertThat(affected)
                .as("预算耗尽时 claimById 必须影响 0 行——否则失败侧算错一次就会无限重试")
                .isZero();
        assertThat(runStatus(runId)).isEqualTo("RUNNING");
    }

    @Test
    @DisplayName("实验已取消：Run 再就绪也 409（取消不能被一条迟到的消息翻盘）")
    void cancelledExperimentIsNotClaimable() {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());
        String runId = runIdOf(experimentId, "QUEUED");

        // 取消实验：claimById 的第一个条件就是 e.status IN ('QUEUED','RUNNING')，
        // 所以这条路径必须在同一条 UPDATE 里被挡住，不能靠"取消逻辑顺手改了 Run"。
        jdbc.update("UPDATE experiments SET status = 'CANCELLED' WHERE id = ?", experimentId);

        ResponseEntity<String> cancelled = claimOne("cancel-worker", "RUN", runId, "RUN:MOCK");
        assertThat(cancelled.getStatusCode().value()).isEqualTo(409);
        assertThat(codeOf(cancelled)).isEqualTo("NOT_CLAIMABLE");
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?", runId)).isZero();
        assertThat(runStatus(runId)).isEqualTo("QUEUED");
    }

    @Test
    @DisplayName("claim-one 只认 RUN：kind=EVALUATION 直接 400，同一 Run 第二次抢 409")
    void claimOneAcceptsOnlyRunKindAndIsSingleWinner() {
        // 这条用例替代了旧的「评测 Job 串行门控」。
        //
        // 旧用例守的是：Job 之间的 execution_order 门控由 claim-one 的同一条条件 UPDATE 判定。
        // V3 之后**不存在评测 Job**，算子串行是同一台 Worker 内部的执行顺序
        // （由 repopilot-worker/tests/test_evaluator_dispatch.py 覆盖）。
        // 队列侧剩下的不变式只有两条，正好由这里守住：
        //   1. 不存在第二种可领取的任务类型——否则"两拨 Worker 抢单"会悄悄回来；
        //   2. 同一个 Run 只能被一个执行者领走——claim-one 的条件 UPDATE 仍是权威判据。
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"$.output\"}"),
                item("answer.exact_match", 2,
                        "{\"outputPath\":\"$.output\",\"expectedPath\":\"$.expected\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());
        String runId = runIdOf(experimentId, "QUEUED");

        // kind=EVALUATION：明确拒绝，而不是静默忽略后返回一个别的东西
        ResponseEntity<String> evaluation = claimOne("gate-worker", "EVALUATION", runId, "RUN:MOCK");
        assertThat(evaluation.getStatusCode().value()).isEqualTo(400);
        assertThat(firstError(evaluation).path("field").asText()).isEqualTo("kind");
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?", runId)).isZero();

        // kind 省略等价于 RUN
        JsonNode runTask = data(claimOne("gate-worker-2", "RUN", runId, "RUN:MOCK"));
        assertThat(runTask.path("kind").asText()).isEqualTo("RUN");
        assertThat(runTask.path("runId").asText()).isEqualTo(runId);
        // 方案项一次给全：两个算子都在这一个任务里跑
        assertThat(runTask.path("input").path("planItems").size()).isEqualTo(2);

        // 已被领走 → 第二个执行者抢不到，且不会多插一条 Attempt
        ResponseEntity<String> secondWinner = claimOne("gate-worker-3", "RUN", runId, "RUN:MOCK");
        assertThat(secondWinner.getStatusCode().value()).isEqualTo(409);
        assertThat(codeOf(secondWinner)).isEqualTo("NOT_CLAIMABLE");
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?", runId)).isEqualTo(1);

        completeRunTask(runTask);
        // 收口后这个 Run 不再是候选：再抢一次仍然是 409
        assertThat(claimOne("gate-worker-4", "RUN", runId, "RUN:MOCK").getStatusCode().value())
                .isEqualTo(409);
    }

    @Test
    @DisplayName("巡逻重投：超时无人认领的 Run 会被重新投递")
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

        // V3 之后每个 Run 只有一个任务，因此孤儿重投也只有这一条路径：
        // "评测 Job 的孤儿重投"随 Job 表一起消失，取而代之的是
        // "离线/重评把 Run 推进到 EVALUATING 却没有消息"——同样由这里兜底，
        // 并且在 EvaluationEngineIT#offlineRunUsesTheSameEngine 里被复用。
        JsonNode runTask = data(claimOne("orphan-worker", "RUN", runId, "RUN:MOCK"));
        completeRunTask(runTask);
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
     * 提交一次成功执行（含评测结论）并断言收口成功。
     *
     * <p>走的是真实协议：先上报样例事件拿到受理清单，再用清单摘要 + 方案项结论一起交回——
     * 少了任一步，封口或结论校验会被拒。
     */
    private void completeRunTask(JsonNode task) {
        String attemptId = task.path("attemptId").asText();
        String token = task.path("leaseToken").asText();
        List<String> eventIds = appendEvents(attemptId, token, sampleEvents());
        ResponseEntity<String> response = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds, passAll(task));
        assertThat(response.getStatusCode().value())
                .as("Run 收口: %s", response.getBody()).isEqualTo(200);
    }
}
