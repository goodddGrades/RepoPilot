package com.repopilot.it;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.repopilot.common.id.Ulid;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.http.ResponseEntity;
import org.springframework.test.context.ActiveProfiles;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.Callable;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;

import static org.assertj.core.api.Assertions.assertThat;

/**
 * TASK-004 的并发不变量：同一 Run 只能有一个有效 Attempt，重复完成只能产生一套 Job。
 *
 * <p>这些用例跑在真 HTTP + 真 MySQL 上。把 {@code SKIP LOCKED} 去掉、或把完成回调里的
 * 状态检查换成"先查后写"，都会在这里失败，而不是等到线上出现两条 Attempt 才发现。
 */
@ActiveProfiles("it")
@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
@DisplayName("TASK-004 并发领取与完成")
class ExecutionConcurrencyIT extends AbstractExecutionIT {

    private static final int THREADS = 4;

    @Test
    @DisplayName("并发领取：每个 Run 恰好一个 Attempt，领取结果互不重叠")
    void concurrentClaimShouldGiveEachRunExactlyOneAttempt() throws Exception {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 4, 1);
        start(experimentId, "start-" + scenario.suffix());
        assertThat(count("SELECT COUNT(*) FROM evaluation_runs WHERE experiment_id = ? AND status = 'QUEUED'",
                experimentId)).isEqualTo(4);

        List<ResponseEntity<String>> responses = fire(THREADS, () -> {
            ObjectNode body = objectMapper.createObjectNode();
            body.put("workerId", "cc-worker-" + Ulid.newId().substring(20));
            body.putArray("capabilities").add("RUN:MOCK");
            body.put("maxTasks", 1);
            return workerPost("/internal/v1/work/claim", body);
        });

        Set<String> runIds = new HashSet<>();
        for (ResponseEntity<String> response : responses) {
            assertThat(response.getStatusCode().value()).isEqualTo(200);
            JsonNode tasks = data(response).path("tasks");
            assertThat(tasks.size()).isLessThanOrEqualTo(1);
            tasks.forEach(t -> assertThat(runIds.add(t.path("runId").asText())).isTrue());
        }
        assertThat(runIds).hasSize(THREADS);
        assertThat(count("SELECT COUNT(*) FROM run_attempts a JOIN evaluation_runs r ON r.id = a.run_id"
                + " WHERE r.experiment_id = ?", experimentId)).isEqualTo(THREADS);
        assertThat(count("SELECT COUNT(*) FROM (SELECT run_id FROM run_attempts GROUP BY run_id"
                + " HAVING COUNT(*) > 1) t")).isZero();
        assertThat(count("SELECT COUNT(*) FROM evaluation_runs WHERE experiment_id = ? AND status = 'RUNNING'",
                experimentId)).isEqualTo(THREADS);
    }

    @Test
    @DisplayName("并发重复完成：两方都拿到成功回执，结论只有一套")
    void concurrentDuplicateCompleteShouldCreateOnlyOneResultSet() throws Exception {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());

        JsonNode task = claim("cc-worker", 1).get(0);
        String attemptId = task.path("attemptId").asText();
        String runId = task.path("runId").asText();
        String token = task.path("leaseToken").asText();
        List<String> eventIds = appendEvents(attemptId, token, sampleEvents());
        List<Eval> evals = passAll(task);

        List<ResponseEntity<String>> responses = fire(2, () ->
                completeRunWith(attemptId, token, "SUCCESS", "{\"answer\":\"42\"}", eventIds, evals));

        assertThat(responses).allSatisfy(r -> assertThat(r.getStatusCode().value()).isEqualTo(200));
        // 一方封口、一方走幂等重放：结论集合必须与"只提交一次"完全相同
        assertThat(resultCount(runId, 1)).isEqualTo(1);
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?", runId)).isEqualTo(1);
        assertThat(runStatus(runId)).isEqualTo("COMPLETED");
    }

    @Test
    @DisplayName("取消与完成竞争：不复活为成功，不留下半套结论")
    void cancelRacingWithCompleteShouldNotResurrectRun() throws Exception {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "start-" + scenario.suffix());

        JsonNode task = claim("cc-worker", 1).get(0);
        String attemptId = task.path("attemptId").asText();
        String runId = task.path("runId").asText();
        String token = task.path("leaseToken").asText();
        List<String> eventIds = appendEvents(attemptId, token, sampleEvents());
        List<Eval> evals = passAll(task);

        ExecutorService pool = Executors.newFixedThreadPool(2);
        CountDownLatch go = new CountDownLatch(1);
        try {
            Future<ResponseEntity<String>> completeFuture = pool.submit(() -> {
                go.await();
                return completeRunWith(attemptId, token, "SUCCESS", "{\"answer\":\"42\"}",
                        eventIds, evals);
            });
            Future<ResponseEntity<String>> cancelFuture = pool.submit(() -> {
                go.await();
                return post("/api/v1/experiments/" + experimentId + "/cancel",
                        "cc-cancel-" + scenario.suffix(), "{\"reason\":\"race\"}");
            });
            go.countDown();
            ResponseEntity<String> completed = completeFuture.get(30, TimeUnit.SECONDS);
            ResponseEntity<String> cancelled = cancelFuture.get(30, TimeUnit.SECONDS);
            // 两种交错都合法，但不能出现"两个都成功却互相矛盾"的结果
            assertThat(cancelled.getStatusCode().value()).isIn(202, 409);
            assertThat(completed.getStatusCode().value()).isIn(200, 409);
        } finally {
            pool.shutdownNow();
        }

        // 不变量：要么取消先赢（Run 取消、没有结论），要么完成先赢
        // （Run 完成评测、恰好一套结论）。**不允许**出现"Run 已取消却有结论"的半套状态——
        // 结论写入与 Run 收口在同一个事务里，取消影响 0 行时整事务回滚。
        String runStatus = jdbc.queryForObject("SELECT status FROM evaluation_runs WHERE id = ?",
                String.class, runId);
        String experimentStatus = jdbc.queryForObject("SELECT status FROM experiments WHERE id = ?",
                String.class, experimentId);
        assertThat(runStatus).isIn("CANCELLED", "COMPLETED");
        if ("CANCELLED".equals(runStatus)) {
            assertThat(resultCount(runId)).isZero();
            assertThat(experimentStatus).isEqualTo("CANCELLED");
        } else {
            assertThat(resultCount(runId, 1)).isEqualTo(1);
            // 完成先赢 → COMPLETED。取消先赢、但最后一条 Run 在取消生效前就已提交封口时，
            // 实验留在 CANCELLED：取消表达的是"不要再派发新工作"，它不擦除已经提交的执行事实
            // （擦除会把一次真实发生过的执行从历史里抹掉）。两种结局都自洽，
            // 唯一不允许的是停在 RUNNING —— 那才是真的漏了收口。
            assertThat(experimentStatus).isIn("COMPLETED", "CANCELLED");
        }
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
}
