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

import java.math.BigDecimal;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;

/**
 * 评测主链路验收：从一次领取到「执行结果 + 评测结论」一次交回。
 *
 * <p>全部走真实 HTTP 与真实 MySQL，不 mock 服务层：这些用例同时验证了
 * 领取 SQL（{@code FOR UPDATE ... SKIP LOCKED} + 串行条件）、租约摘要、
 * 完成回执的幂等、结论缺项的拒绝、证据归属校验与收口的事务边界。
 *
 * <p>Worker 一侧的算子实现由 {@code repopilot-worker/tests} 覆盖；这里扮演 Worker：
 * 领取任务、读取服务端下发的方案项与快照、按算子语义提交结论。
 * 因此"提交什么"是被测契约的一部分，断言都落在<b>持久化结果</b>与<b>状态机</b>上，
 * 而不是 HTTP 200。
 *
 * <p><b>V3 的形态变化：一次领取、一次交回。</b>V2 的用例里每个算子都要
 * "再由评测 Worker 领一次 Job"，因此有 {@code jobStatus} / {@code singleJobId} /
 * {@code batchId} 一路断言。现在结论与执行结果在同一次 {@code /complete} 里到达，
 * 用例的断言目标从"Job 状态机"变成"结论行 + Run 状态"。
 * 算子之间的串行领取（order=1 未终态不发 order=2）是<b>同一批结论内部的顺序</b>，
 * 由 Python Worker 本地执行顺序保证，由 {@code repopilot-worker/tests} 覆盖；
 * 服务端能且只该断言"结论最终齐全、可定位"。
 */
@ActiveProfiles("it")
@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
@DisplayName("TASK-007 评测执行引擎")
class EvaluationEngineIT extends AbstractOfflineIT {

    @Autowired
    private WorkService workService;

    // ================================================================== ① 一次交回

    @Test
    @DisplayName("领取一次即含方案项，交回后输出、结论、Run 与实验同步收口")
    void runAndEvaluationArriveInOneCall() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));

        JsonNode task = single(claimAs(workerId("runner"), "RUN:MOCK"));
        String runId = task.path("runId").asText();
        String attemptId = task.path("attemptId").asText();
        String token = task.path("leaseToken").asText();
        assertThat(task.path("kind").asText()).isEqualTo("RUN");
        assertThat(task.path("attemptNo").asInt()).isEqualTo(1);

        // 下发的输入：一次任务已经带齐"怎么跑 + 按什么评"
        JsonNode input = task.path("input");
        assertThat(input.path("phase").asText()).isEqualTo("EXECUTE_AND_EVALUATE");
        assertThat(input.path("evalRound").asInt()).isEqualTo(1);
        assertThat(input.path("planVersionId").asText()).isEqualTo(planVersionId);
        assertThat(input.path("runnerType").asText()).isEqualTo("MOCK");
        assertThat(input.path("datasetCase").path("expected").path("answer").asText())
                .as("执行阶段要能拿到 ground truth，评测阶段才不必再查库").isEqualTo("42");
        // 首次执行时 Run 还没封口，没有快照可给
        assertThat(isNullOrMissing(input.path("runSnapshot"))).isTrue();

        JsonNode items = input.path("planItems");
        assertThat(items).hasSize(1);
        assertThat(items.get(0).path("executionOrder").asInt()).isEqualTo(1);
        assertThat(items.get(0).path("required").asBoolean()).isTrue();
        assertThat(items.get(0).path("evaluator").path("key").asText()).isEqualTo("output.non_empty");
        assertThat(items.get(0).path("evaluator").path("version").asInt()).isEqualTo(1);
        assertThat(items.get(0).path("evaluator").path("type").asText()).isEqualTo("RULE");
        assertThat(items.get(0).path("config").path("outputPath").asText()).isEqualTo("answer");

        List<String> eventIds = appendEvents(attemptId, token, sampleEvents());
        ResponseEntity<String> completed = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds,
                List.of(eval(task, "output.non_empty", "PASS", new BigDecimal("1.0"), "输出非空")));
        assertThat(completed.getStatusCode().value())
                .as("一次交回: %s", completed.getBody()).isEqualTo(200);
        assertThat(codeOf(completed)).isEqualTo("OK");
        assertThat(data(completed).path("evaluationCount").asInt()).isEqualTo(1);

        // 结论行：定位键是 (run, 方案项, 轮次)，且自带方案版本快照
        Map<String, Object> row = jdbc.queryForMap(
                "SELECT verdict, score, reason, generated_by, run_attempt_id, eval_round,"
                        + " evaluation_plan_version_id, result_json FROM evaluation_results WHERE run_id = ?",
                runId);
        assertThat(row.get("verdict")).isEqualTo("PASS");
        assertThat((BigDecimal) row.get("score")).isEqualByComparingTo("1.00000");
        assertThat(row.get("reason")).isEqualTo("输出非空");
        assertThat(row.get("generated_by")).isEqualTo("RULE");
        assertThat(row.get("run_attempt_id")).isEqualTo(attemptId);
        assertThat(row.get("eval_round")).isEqualTo(1);
        assertThat(row.get("evaluation_plan_version_id")).isEqualTo(planVersionId);

        // 执行结果与 Attempt 同时成立：封口与结论在同一事务里
        assertThat(attemptStatus(attemptId)).isEqualTo("COMPLETED");
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE id = ?"
                + " AND completion_hash IS NOT NULL AND finished_at IS NOT NULL", attemptId)).isEqualTo(1);
        assertThat(count("SELECT COUNT(*) FROM evaluation_runs WHERE id = ?"
                + " AND sealed_at IS NOT NULL AND finished_at IS NOT NULL AND status = 'COMPLETED'",
                runId)).isEqualTo(1);
        assertThat(count("SELECT COUNT(*) FROM experiments WHERE id = ? AND status = 'COMPLETED'",
                experimentId)).isEqualTo(1);

        // 前端读到的就是库里这份结果
        JsonNode detail = data(get("/api/v1/runs/" + runId));
        assertThat(detail.path("run").path("status").asText()).isEqualTo("COMPLETED");
        assertThat(detail.path("output").path("answer").asText()).isEqualTo("42");
        assertThat(detail.path("attempts").get(0).path("workerId").asText()).startsWith("it-runner");
        assertThat(detail.path("attempts").get(0).path("status").asText()).isEqualTo("COMPLETED");

        JsonNode rounds = detail.path("evaluationRounds");
        assertThat(rounds).as("只评过一轮").hasSize(1);
        assertThat(rounds.get(0).path("round").asInt()).isEqualTo(1);
        assertThat(rounds.get(0).path("planVersionId").asText()).isEqualTo(planVersionId);
        JsonNode item = rounds.get(0).path("items").get(0);
        assertThat(item.path("evaluatorKey").asText()).isEqualTo("output.non_empty");
        assertThat(item.path("evaluatorType").asText()).isEqualTo("RULE");
        assertThat(item.path("executionOrder").asInt()).isEqualTo(1);
        assertThat(item.path("verdict").asText()).isEqualTo("PASS");
        assertThat(item.path("score").decimalValue()).isEqualByComparingTo("1.0");
        assertThat(item.path("generatedBy").asText()).isEqualTo("RULE");

        assertThat(data(get("/api/v1/runs/" + runId + "/evaluation-rounds")))
                .extracting(JsonNode::asInt).containsExactly(1);
    }

    // ================================================================== ② 算子语义

    @Test
    @DisplayName("四种 verdict 各自落库：FAIL 是质量结论而非执行失败，Run 仍 COMPLETED")
    void verdictsPersistWithoutFailingTheRun() {
        String planVersionId = publishPlan(List.of(
                item("answer.exact_match", 1, "{\"outputPath\":\"answer\",\"expectedPath\":\"answer\"}"),
                item("cost.budget", 2, "{\"maxCost\":0.05,\"currency\":\"USD\"}"),
                item("trace.tool_error", 3, "{}"),
                item("output.non_empty", 4, "{\"outputPath\":\"answer\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));

        JsonNode task = single(claimAs(workerId("runner"), "RUN:MOCK"));
        String runId = task.path("runId").asText();
        String attemptId = task.path("attemptId").asText();
        String token = task.path("leaseToken").asText();
        // usage 只有 totalTokens：没有成本、没有币种
        List<String> eventIds = appendEvents(attemptId, token, sampleEvents());

        List<Eval> evals = List.of(
                new Eval(planItemIdOf(task, "answer.exact_match"), "PASS", new BigDecimal("1.0"),
                        "与期望值完全一致",
                        "[{\"type\":\"casePath\",\"path\":\"expected.answer\"},"
                                + "{\"type\":\"outputPath\",\"path\":\"answer\"}]",
                        "{\"expected\":\"42\",\"actual\":\"42\"}", "RULE"),
                // 没有成本与币种 → NOT_APPLICABLE，分数为 NULL 而不是 0
                new Eval(planItemIdOf(task, "cost.budget"), "NOT_APPLICABLE", null,
                        "缺少成本数据，不自动按 0 分或通过处理", "[]",
                        "{\"costPresent\":false}", "RULE"),
                // 轨迹里没有工具观测 → NOT_APPLICABLE，不能凭"没看到失败"判 PASS
                new Eval(planItemIdOf(task, "trace.tool_error"), "NOT_APPLICABLE", null,
                        "轨迹中没有工具调用观测，不能据此判定通过",
                        "[{\"type\":\"event\",\"eventId\":\"" + eventIds.get(3) + "\"}]",
                        "{\"toolCalls\":0,\"failures\":[]}", "RULE"),
                // 质量失败 → verdict=FAIL，但任务仍然算完成
                new Eval(planItemIdOf(task, "output.non_empty"), "FAIL", new BigDecimal("0.0"),
                        "输出为空", "[{\"type\":\"outputPath\",\"path\":\"answer\"}]",
                        "{\"outputPath\":\"answer\",\"empty\":true}", "RULE"));

        ResponseEntity<String> completed = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds, evals);
        assertThat(completed.getStatusCode().value()).as("%s", completed.getBody()).isEqualTo(200);

        assertThat(jdbc.queryForList("SELECT r.verdict FROM evaluation_results r"
                + " JOIN evaluation_plan_items i ON i.id = r.evaluation_plan_item_id"
                + " WHERE r.run_id = ? ORDER BY i.execution_order", String.class, runId))
                .containsExactly("PASS", "NOT_APPLICABLE", "NOT_APPLICABLE", "FAIL");
        // NOT_APPLICABLE 的分数必须是 NULL：写 0 会被汇总成"答错了"
        assertThat(count("SELECT COUNT(*) FROM evaluation_results WHERE run_id = ?"
                + " AND verdict = 'NOT_APPLICABLE' AND score IS NULL", runId)).isEqualTo(2);
        // 质量 FAIL 不影响收口：Run 仍然评测完成，没有技术失败被混进结果
        assertThat(runStatus(runId)).isEqualTo("COMPLETED");
        assertThat(count("SELECT COUNT(*) FROM run_attempts WHERE id = ? AND error_code IS NOT NULL",
                attemptId)).isZero();
    }

    @Test
    @DisplayName("越界分数、超精度与错误 generatedBy 都被拒绝，且不落库")
    void invalidEvaluationIsRejectedWithoutSideEffects() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));

        JsonNode task = single(claimAs(workerId("runner"), "RUN:MOCK"));
        String runId = task.path("runId").asText();
        String attemptId = task.path("attemptId").asText();
        String token = task.path("leaseToken").asText();
        List<String> eventIds = appendEvents(attemptId, token, sampleEvents());
        String itemId = planItemIdOf(task, "output.non_empty");

        ResponseEntity<String> outOfRange = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds,
                List.of(new Eval(itemId, "PASS", new BigDecimal("1.5"), "越界", "[]", "{}", "RULE")));
        assertThat(outOfRange.getStatusCode().value()).isEqualTo(400);
        assertThat(firstError(outOfRange).path("field").asText()).isEqualTo("evaluations[0].score");

        // DECIMAL(6,5) 只有 5 位小数：多出来的位数会被 MySQL 静默舍入，所以直接拒绝
        ResponseEntity<String> badScale = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds,
                List.of(new Eval(itemId, "PASS", new BigDecimal("0.123456"), "精度过高", "[]", "{}", "RULE")));
        assertThat(badScale.getStatusCode().value()).isEqualTo(400);
        assertThat(firstError(badScale).path("field").asText()).isEqualTo("evaluations[0].score");

        // RULE 算子的结果不能标成 LLM：否则前端会把它当成模型判断
        ResponseEntity<String> wrongGenerator = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds,
                List.of(new Eval(itemId, "PASS", new BigDecimal("1.0"), "错标来源", "[]", "{}", "LLM")));
        assertThat(wrongGenerator.getStatusCode().value()).isEqualTo(400);
        assertThat(firstError(wrongGenerator).path("field").asText()).isEqualTo("evaluations[0].generatedBy");

        ResponseEntity<String> badVerdict = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds,
                List.of(new Eval(itemId, "MAYBE", new BigDecimal("1.0"), "没有这个结论", "[]", "{}", "RULE")));
        assertThat(badVerdict.getStatusCode().value()).isEqualTo(400);
        assertThat(firstError(badVerdict).path("field").asText()).isEqualTo("evaluations[0].verdict");

        // 漏跑必需算子 = 协议错误，不是"报告里慢慢发现的瑕疵"
        ResponseEntity<String> missing = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds, List.of());
        assertThat(missing.getStatusCode().value()).isEqualTo(400);
        assertThat(firstError(missing).path("field").asText()).isEqualTo("evaluations");
        assertThat(missing.getBody()).contains(itemId);

        // 方案项不属于本 Run 冻结的方案版本
        ResponseEntity<String> foreignItem = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds,
                List.of(new Eval(Ulid.newId(), "PASS", new BigDecimal("1.0"), "别人的方案项",
                        "[]", "{}", "RULE")));
        assertThat(foreignItem.getStatusCode().value()).isEqualTo(400);
        assertThat(foreignItem.getBody()).contains("不属于本 Run 冻结的方案版本");

        // 同一方案项两条结论：不知道该信哪一条
        ResponseEntity<String> duplicated = completeRunWith(attemptId, token, "SUCCESS",
                "{\"answer\":\"42\"}", eventIds,
                List.of(new Eval(itemId, "PASS", new BigDecimal("1.0"), "第一份", "[]", "{}", "RULE"),
                        new Eval(itemId, "FAIL", new BigDecimal("0.0"), "第二份", "[]", "{}", "RULE")));
        assertThat(duplicated.getStatusCode().value()).isEqualTo(400);
        assertThat(duplicated.getBody()).contains("本轮只能有一条结论");

        // 六次拒绝之后 Attempt 仍然可用、Run 仍是 RUNNING、库里一条结论都没有
        assertThat(attemptStatus(attemptId)).isEqualTo("RUNNING");
        assertThat(runStatus(runId)).isEqualTo("RUNNING");
        assertThat(resultCount(runId)).isZero();

        // 一次合法提交仍然成功——拒绝不是因为把状态弄坏了
        assertThat(completeRun(attemptId, token, "SUCCESS", "{\"answer\":\"42\"}", eventIds)
                .getStatusCode().value()).isEqualTo(200);
        assertThat(resultCount(runId, 1)).isEqualTo(1);
        assertThat(runStatus(runId)).isEqualTo("COMPLETED");
    }

    // ================================================================== ③ 技术失败

    @Test
    @DisplayName("算子配置错误是技术失败：Run FAILED、无结论、实验判失败")
    void workerFailureFailsTheRunTechnically() {
        // 方案发布只校验"配置是对象"，不按算子的 inputSchema 校验——这是刻意的：
        // 方案是配置快照，语法校验在算子执行时由 Worker 做，服务端不复制一份 schema 引擎。
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":123}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));

        JsonNode task = single(claimAs(workerId("runner"), "RUN:MOCK"));
        String runId = task.path("runId").asText();
        String attemptId = task.path("attemptId").asText();
        List<String> eventIds = appendEvents(attemptId, task.path("leaseToken").asText(), sampleEvents());

        ResponseEntity<String> failed = fail(attemptId, task.path("leaseToken").asText(),
                "EVALUATOR_CONFIG_INVALID", false);
        assertThat(failed.getStatusCode().value()).as("失败回执: %s", failed.getBody()).isEqualTo(200);
        assertThat(data(failed).path("retryScheduled").asBoolean())
                .as("配置错误重试多少次都一样").isFalse();

        assertThat(attemptStatus(attemptId)).isEqualTo("FAILED");
        assertThat(jdbc.queryForObject("SELECT error_code FROM run_attempts WHERE id = ?",
                String.class, attemptId)).isEqualTo("EVALUATOR_CONFIG_INVALID");
        assertThat(resultCount(runId)).as("技术失败不能留下一条伪造的结论").isZero();
        assertThat(runStatus(runId)).as("required 算子技术失败 → Run 判失败").isEqualTo("FAILED");
        assertThat(count("SELECT COUNT(*) FROM experiments WHERE id = ? AND status = 'FAILED'",
                experimentId)).isEqualTo(1);
        // 执行阶段的事件照样留在轨迹里：失败 Attempt 的轨迹也是证据
        assertThat(count("SELECT COUNT(*) FROM trace_events WHERE run_id = ?", runId))
                .isEqualTo(eventIds.size());

        // 前端需要看到"为什么失败"，而不是一个空白结论
        JsonNode detail = data(get("/api/v1/runs/" + runId));
        assertThat(detail.path("run").path("status").asText()).isEqualTo("FAILED");
        assertThat(detail.path("attempts").get(0).path("errorCode").asText())
                .isEqualTo("EVALUATOR_CONFIG_INVALID");
        assertThat(detail.path("evaluationRounds").size()).as("没有结论时不造假轮次").isZero();
    }

    // ================================================================== ④ 能力

    @Test
    @DisplayName("评测不再从队列侧筛选：只声明 EVAL:* 的 Worker 领不到任务，能力写错仍 400")
    void evaluationCapabilitiesNoLongerGateClaiming() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));

        // V3 之前这里能领到"评测 Job"；现在评测跟着执行走，只有能跑 Agent 的 Worker 才领得到。
        // 这条断言守的是"不存在第二个队列"这件事本身——它一旦悄悄回来，就会重新出现两拨 Worker 抢单。
        assertThat(claimAs(workerId("eval"), "EVAL:output.non_empty"))
                .as("只声明算子能力的 Worker 领不到任何任务").isEmpty();
        assertThat(count("SELECT COUNT(*) FROM evaluation_runs WHERE experiment_id = ? AND status = 'QUEUED'",
                experimentId)).isEqualTo(1);

        // 能力字符串写错时立即 400，而不是"一直领不到"的静默现象
        ObjectNode typo = objectMapper.createObjectNode();
        typo.put("workerId", workerId("typo"));
        typo.putArray("capabilities").add("EVAL:");
        typo.put("maxTasks", 1);
        ResponseEntity<String> badFormat = workerPost("/internal/v1/work/claim", typo);
        assertThat(badFormat.getStatusCode().value()).isEqualTo(400);
        assertThat(firstError(badFormat).path("field").asText()).isEqualTo("capabilities");

        ObjectNode unregistered = objectMapper.createObjectNode();
        unregistered.put("workerId", workerId("runner"));
        unregistered.putArray("capabilities").add("RUN:CODEX");
        unregistered.put("maxTasks", 1);
        ResponseEntity<String> noAdapter = workerPost("/internal/v1/work/claim", unregistered);
        assertThat(noAdapter.getStatusCode().value()).isEqualTo(400);
        assertThat(noAdapter.getBody()).contains("未注册");

        // 只有 RUN:MOCK 能领到，而且领到就是完整任务（执行 + 评测）
        JsonNode task = single(claimAs(workerId("runner"), "RUN:MOCK"));
        assertThat(task.path("input").path("phase").asText()).isEqualTo("EXECUTE_AND_EVALUATE");
    }

    // ================================================================== ⑤ 幂等与租约

    @Test
    @DisplayName("同一正文重复交回是幂等的：只产生一套结论；换正文则 409")
    void duplicateCompletionIsIdempotent() {
        Online online = claimedOnlineRun();
        List<Eval> evals = passAll(online.task());

        ResponseEntity<String> first = completeRunWith(online.attemptId(), online.token(), "SUCCESS",
                "{\"answer\":\"42\"}", online.eventIds(), evals);
        assertThat(first.getStatusCode().value()).as("%s", first.getBody()).isEqualTo(200);

        ResponseEntity<String> replay = completeRunWith(online.attemptId(), online.token(), "SUCCESS",
                "{\"answer\":\"42\"}", online.eventIds(), evals);
        assertThat(replay.getStatusCode().value()).as("按正文摘要重放应当成功").isEqualTo(200);
        assertThat(data(replay).path("status").asText()).isEqualTo("COMPLETED");
        assertThat(data(replay).path("evaluationCount").asInt()).isEqualTo(1);
        assertThat(resultCount(online.runId(), 1)).isEqualTo(1);

        // 同一 Attempt 换一份结论 = 两个不同事实，必须拒绝
        ResponseEntity<String> conflicting = completeRunWith(online.attemptId(), online.token(),
                "SUCCESS", "{\"answer\":\"42\"}", online.eventIds(),
                List.of(new Eval(planItemIds(online.task()).get(0), "FAIL", new BigDecimal("0.0"),
                        "换了一份结论", "[]", "{}", "RULE")));
        assertThat(conflicting.getStatusCode().value()).isEqualTo(409);
        assertThat(codeOf(conflicting)).isEqualTo("STALE_ATTEMPT");
        assertThat(jdbc.queryForObject("SELECT verdict FROM evaluation_results WHERE run_id = ?",
                String.class, online.runId())).isEqualTo("PASS");
        assertThat(resultCount(online.runId(), 1)).isEqualTo(1);
    }

    @Test
    @DisplayName("租约过期由回收器终止；旧执行者晚到的交回被拒绝，不覆盖新尝试")
    void expiredLeaseCannotWriteResults() {
        Online online = claimedOnlineRun();
        String firstAttempt = online.attemptId();
        String firstToken = online.token();

        // 模拟 Worker 卡死：租约过期
        jdbc.update("UPDATE run_attempts SET lease_until = ? WHERE id = ?",
                Timestamp.from(Instant.now().minusSeconds(30)), firstAttempt);
        assertThat(workService.maintain().reaped()).isEqualTo(1);

        assertThat(attemptStatus(firstAttempt)).isEqualTo("FAILED");
        assertThat(jdbc.queryForObject("SELECT error_code FROM run_attempts WHERE id = ?",
                String.class, firstAttempt)).isEqualTo("LEASE_EXPIRED");
        // 还有重试预算：Run 保持 RUNNING、等待下一次可领取，但退避未到点前不可领取
        assertThat(runStatus(online.runId())).isEqualTo("RUNNING");
        assertThat(count("SELECT COUNT(*) FROM evaluation_runs WHERE id = ?"
                + " AND active_attempt_id IS NULL AND next_retry_at IS NOT NULL",
                online.runId())).isEqualTo(1);
        jdbc.update("UPDATE evaluation_runs SET next_retry_at = ? WHERE id = ?",
                Timestamp.from(Instant.now().plusSeconds(600)), online.runId());
        assertThat(claimAs(workerId("runner"), "RUN:MOCK"))
                .as("退避未到点不应重新领取").isEmpty();

        forceRetryDue(online.runId());
        JsonNode second = single(claimAs(workerId("runner"), "RUN:MOCK"));
        String secondAttempt = second.path("attemptId").asText();
        assertThat(second.path("attemptNo").asInt()).isEqualTo(2);
        assertThat(secondAttempt).isNotEqualTo(firstAttempt);

        // 旧令牌对同一次交回与旧 Attempt 都已失效
        assertThat(completeRunWith(secondAttempt, firstToken, "SUCCESS", "{\"answer\":\"42\"}",
                List.of(), passAll(second)).getStatusCode().value()).isEqualTo(409);
        assertThat(completeRunWith(firstAttempt, firstToken, "SUCCESS", "{\"answer\":\"42\"}",
                List.of(), passAll(second)).getStatusCode().value()).isEqualTo(409);

        // 新 Attempt 正常完成，结论记在它名下
        List<String> eventIds = appendEvents(secondAttempt, second.path("leaseToken").asText(),
                sampleEvents());
        assertThat(completeRunWith(secondAttempt, second.path("leaseToken").asText(), "SUCCESS",
                "{\"answer\":\"42\"}", eventIds, passAll(second)).getStatusCode().value()).isEqualTo(200);
        assertThat(resultCount(online.runId(), 1)).isEqualTo(1);
        assertThat(jdbc.queryForObject("SELECT run_attempt_id FROM evaluation_results WHERE run_id = ?",
                String.class, online.runId())).isEqualTo(secondAttempt);
    }

    // ================================================================== ⑥ 重试

    @Test
    @DisplayName("可重试失败安排下一次尝试；成功后晚到的失败回执不再改动历史")
    void retryAfterFailureKeepsSuccessfulResult() {
        Online online = claimedOnlineRun();

        ResponseEntity<String> scheduled = fail(online.attemptId(), online.token(),
                "TRACE_FETCH_FAILED", true);
        assertThat(scheduled.getStatusCode().value()).isEqualTo(200);
        assertThat(data(scheduled).path("retryScheduled").asBoolean()).isTrue();
        assertThat(data(scheduled).path("nextRetryAt").isNull()).isFalse();
        assertThat(resultCount(online.runId())).isZero();
        assertThat(runStatus(online.runId())).isEqualTo("RUNNING");

        forceRetryDue(online.runId());
        JsonNode second = single(claimAs(workerId("runner"), "RUN:MOCK"));
        assertThat(second.path("attemptNo").asInt()).isEqualTo(2);
        List<String> eventIds = appendEvents(second.path("attemptId").asText(),
                second.path("leaseToken").asText(), sampleEvents());
        assertThat(completeRunWith(second.path("attemptId").asText(),
                second.path("leaseToken").asText(), "SUCCESS", "{\"answer\":\"42\"}", eventIds,
                passAll(second)).getStatusCode().value()).isEqualTo(200);

        // 第一次尝试的失败回执晚到：Attempt 早已终结，任何写入都必须无效。
        //
        // 同正文重发走的是幂等回放（这个词面在服务端就是"重放"，重放的口径是
        // "回执里的重试信息以 Run 当前状态为准"）：返回 200、FAILED、retryScheduled=false。
        // 但它绝不产生第二次状态变化——下面的断言逐条钉住这一点。
        ResponseEntity<String> late = fail(online.attemptId(), online.token(),
                "TRACE_FETCH_FAILED", true);
        assertThat(late.getStatusCode().value()).as("%s", late.getBody()).isEqualTo(200);
        assertThat(data(late).path("status").asText()).isEqualTo("FAILED");
        assertThat(data(late).path("retryScheduled").asBoolean())
                .as("Run 已经收口，晚到的失败回执不能再排一次重试").isFalse();
        // 换一份内容（这里换了错误码）就不是重放了，是一份迟到的新事实 → 409
        ResponseEntity<String> conflicting = fail(online.attemptId(), online.token(),
                "TIMEOUT", true);
        assertThat(conflicting.getStatusCode().value()).isEqualTo(409);
        assertThat(codeOf(conflicting)).isEqualTo("STALE_ATTEMPT");
        assertThat(jdbc.queryForObject("SELECT verdict FROM evaluation_results WHERE run_id = ?",
                String.class, online.runId())).isEqualTo("PASS");
        assertThat(runStatus(online.runId())).isEqualTo("COMPLETED");
        // 两次尝试都留在历史里，便于排障
        assertThat(attemptStatuses(online.runId())).containsExactly("FAILED", "COMPLETED");
        JsonNode detail = data(get("/api/v1/runs/" + online.runId()));
        assertThat(detail.path("attempts").size()).isEqualTo(2);
        assertThat(detail.path("run").path("attemptCount").asInt()).isEqualTo(2);
    }

    @Test
    @DisplayName("重试预算耗尽后 Run 判失败，不再无限重试")
    void retryBudgetIsBounded() {
        Online online = claimedOnlineRun();
        // 预算来自配置（max-attempts-per-run），不写死数字
        int budget = attemptBudget();
        for (int attempt = 1; attempt <= budget; attempt++) {
            JsonNode task = attempt == 1 ? online.task() : single(claimAs(workerId("runner"), "RUN:MOCK"));
            assertThat(task.path("attemptNo").asInt()).isEqualTo(attempt);
            ResponseEntity<String> response = fail(task.path("attemptId").asText(),
                    task.path("leaseToken").asText(), "TRACE_FETCH_FAILED", true);
            assertThat(response.getStatusCode().value()).isEqualTo(200);
            assertThat(data(response).path("retryScheduled").asBoolean())
                    .as("第 %s 次之后是否还有预算", attempt).isEqualTo(attempt < budget);
            forceRetryDue(online.runId());
        }
        assertThat(runStatus(online.runId())).isEqualTo("FAILED");
        assertThat(attemptStatuses(online.runId())).hasSize(budget).containsOnly("FAILED");
        assertThat(resultCount(online.runId())).isZero();
        assertThat(claimAs(workerId("runner"), "RUN:MOCK")).isEmpty();
        assertThat(count("SELECT COUNT(*) FROM experiments WHERE id = ? AND status = 'FAILED'",
                online.experimentId())).isEqualTo(1);
    }

    // ================================================================== ⑦ 多 Run 收口

    @Test
    @DisplayName("多 Run 多算子：逐个交回，全部结束实验才收口")
    void experimentSettlesOnlyWhenAllRunsSettle() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}"),
                item("trace.tool_error", 2, "{}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 2);
        start(experimentId, idem("start"));

        // 1 target × 1 case × 2 重复 = 2 个 Run
        List<JsonNode> tasks = claimAs(workerId("runner"), "RUN:MOCK");
        assertThat(tasks).hasSize(2);
        List<String> runIds = new ArrayList<>();
        for (JsonNode task : tasks) {
            List<String> eventIds = appendEvents(task.path("attemptId").asText(),
                    task.path("leaseToken").asText(), sampleEvents());
            assertThat(completeRunWith(task.path("attemptId").asText(),
                    task.path("leaseToken").asText(), "SUCCESS", "{\"answer\":\"42\"}",
                    eventIds, passAll(task)).getStatusCode().value()).isEqualTo(200);
            runIds.add(task.path("runId").asText());
        }
        assertThat(runIds).hasSize(2);
        assertThat(count("SELECT COUNT(*) FROM evaluation_results WHERE run_id IN (?, ?)",
                runIds.get(0), runIds.get(1))).as("2 个 Run × 2 个方案项").isEqualTo(4);
        runIds.forEach(runId -> assertThat(runStatus(runId)).isEqualTo("COMPLETED"));
        assertThat(count("SELECT COUNT(*) FROM experiments WHERE id = ? AND status = 'COMPLETED'",
                experimentId)).isEqualTo(1);
        assertThat(data(get("/api/v1/experiments/" + experimentId)).path("status").asText())
                .isEqualTo("COMPLETED");
    }

    @Test
    @DisplayName("部分 Run 技术失败 → 实验 PARTIAL_FAILED，成功的 Run 仍 COMPLETED")
    void partiallyFailedExperimentIsDistinguished() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}"),
                item("answer.exact_match", 2,
                        "{\"outputPath\":\"answer\",\"expectedPath\":\"answer\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 2);
        start(experimentId, idem("start"));

        List<JsonNode> tasks = claimAs(workerId("runner"), "RUN:MOCK");
        assertThat(tasks).hasSize(2);
        JsonNode good = tasks.get(0);
        JsonNode bad = tasks.get(1);
        String goodRun = good.path("runId").asText();
        String badRun = bad.path("runId").asText();

        List<String> eventIds = appendEvents(good.path("attemptId").asText(),
                good.path("leaseToken").asText(), sampleEvents());
        assertThat(completeRunWith(good.path("attemptId").asText(), good.path("leaseToken").asText(),
                "SUCCESS", "{\"answer\":\"42\"}", eventIds, passAll(good))
                .getStatusCode().value()).isEqualTo(200);

        // 另一个 Run 的算子直接技术失败（不可重试 → 立即终态）
        assertThat(fail(bad.path("attemptId").asText(), bad.path("leaseToken").asText(),
                "EVALUATOR_CRASHED", false).getStatusCode().value()).isEqualTo(200);

        assertThat(runStatus(goodRun)).isEqualTo("COMPLETED");
        assertThat(runStatus(badRun)).isEqualTo("FAILED");
        assertThat(resultCount(badRun)).isZero();
        assertThat(count("SELECT COUNT(*) FROM experiments WHERE id = ? AND status = 'PARTIAL_FAILED'",
                experimentId)).isEqualTo(1);
    }

    // ================================================================== ⑧ 重评

    @Test
    @DisplayName("同一 Run 用不同方案版本重评：轮次 +1、旧结论不被覆盖、状态不回退")
    void reevaluationWithAnotherPlanKeepsHistory() {
        String planA = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}")));
        Scenario scenario = scenarioWith(planA, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));

        JsonNode task = single(claimAs(workerId("runner"), "RUN:MOCK"));
        String runId = task.path("runId").asText();
        List<String> eventIds = appendEvents(task.path("attemptId").asText(),
                task.path("leaseToken").asText(), sampleEvents());
        assertThat(completeRunWith(task.path("attemptId").asText(), task.path("leaseToken").asText(),
                "SUCCESS", "{\"answer\":\"42\"}", eventIds, passAll(task))
                .getStatusCode().value()).isEqualTo(200);
        String originalResultId = jdbc.queryForObject(
                "SELECT id FROM evaluation_results WHERE run_id = ? AND eval_round = 1",
                String.class, runId);

        // 第二个方案版本：引用样本里不存在的 ground truth，因此重评结论必然是 NOT_APPLICABLE。
        // 不改样本数据——已封口的样本是历史事实，重评只能换"怎么看"，不能换"看的是什么"。
        String planB = publishPlan(List.of(
                item("answer.exact_match", 1,
                        "{\"outputPath\":\"answer\",\"expectedPath\":\"missing\"}")));

        ObjectNode body = objectMapper.createObjectNode();
        body.put("planVersionId", planB);
        body.putArray("runIds").add(runId);
        // 幂等重放要用**同一个** key：idem() 每次生成新 ULID，换一个 key 就不是重放，
        // 而是"第二次重评请求"——那时 Run 已是 EVALUATING，会被状态闸门 409 拦下。
        String reevalKey = idem("reeval");
        ResponseEntity<String> created = post("/api/v1/experiments/" + experimentId + "/reevaluations",
                reevalKey, body.toString());
        assertThat(created.getStatusCode().value()).as("%s", created.getBody()).isEqualTo(202);
        assertThat(data(created).path("evalRound").asInt()).isEqualTo(2);
        assertThat(data(created).path("runCount").asInt()).isEqualTo(1);

        // 幂等键重放：不产生第二轮
        ResponseEntity<String> replay = post("/api/v1/experiments/" + experimentId + "/reevaluations",
                reevalKey, body.toString());
        assertThat(replay.getStatusCode().value()).isEqualTo(202);
        assertThat(data(replay).path("evalRound").asInt()).isEqualTo(2);
        assertThat(evalRound(runId)).isEqualTo(2);
        assertThat(runStatus(runId)).as("重评排队中：已封口、待评测").isEqualTo("EVALUATING");

        // 领到的任务是纯评测：不跑 Agent，直接拿已封口输出
        JsonNode reTask = single(claimAs(workerId("runner"), "RUN:MOCK"));
        assertThat(reTask.path("runId").asText()).isEqualTo(runId);
        JsonNode input = reTask.path("input");
        assertThat(input.path("phase").asText()).isEqualTo("EVALUATE_ONLY");
        assertThat(input.path("evalRound").asInt()).isEqualTo(2);
        assertThat(input.path("planVersionId").asText()).isEqualTo(planB);
        assertThat(input.path("planItems").get(0).path("evaluator").path("key").asText())
                .isEqualTo("answer.exact_match");
        JsonNode snapshot = input.path("runSnapshot");
        assertThat(snapshot.path("mode").asText()).isEqualTo("ONLINE");
        assertThat(snapshot.path("taskOutcome").asText()).isEqualTo("SUCCESS");
        assertThat(snapshot.path("output").path("answer").asText())
                .as("重评读到的是原始输出，不是被重评改写过的").isEqualTo("42");
        assertThat(snapshot.path("trace").path("sealed").asBoolean()).isTrue();
        assertThat(snapshot.path("trace").path("eventCount").asInt()).isEqualTo(eventIds.size());

        ResponseEntity<String> done = completeRunWith(reTask.path("attemptId").asText(),
                reTask.path("leaseToken").asText(), "SUCCESS", null,
                // 纯评测任务不再写业务事件
                List.of(),
                List.of(new Eval(planItemIdOf(reTask, "answer.exact_match"), "NOT_APPLICABLE", null,
                        "样本缺少 ground truth: missing",
                        "[{\"type\":\"casePath\",\"path\":\"expected.missing\"}]",
                        "{\"expectedPath\":\"missing\",\"expectedPresent\":false}", "RULE")));
        assertThat(done.getStatusCode().value()).as("%s", done.getBody()).isEqualTo(200);

        // 历史轮次原封不动：同一 id、同一 verdict、仍指向旧方案版本
        assertThat(jdbc.queryForObject(
                "SELECT id FROM evaluation_results WHERE run_id = ? AND eval_round = 1",
                String.class, runId)).isEqualTo(originalResultId);
        assertThat(jdbc.queryForObject(
                "SELECT verdict FROM evaluation_results WHERE run_id = ? AND eval_round = 1",
                String.class, runId)).isEqualTo("PASS");
        assertThat(jdbc.queryForObject(
                "SELECT verdict FROM evaluation_results WHERE run_id = ? AND eval_round = 2",
                String.class, runId)).isEqualTo("NOT_APPLICABLE");
        // 结论自带方案版本快照：切回旧轮时不会用新方案解释旧结论
        assertThat(jdbc.queryForList("SELECT evaluation_plan_version_id FROM evaluation_results"
                + " WHERE run_id = ? ORDER BY eval_round", String.class, runId))
                .containsExactly(planA, planB);
        // 重评不会把已完成的历史 Run 打回 FAILED，输出也没有被 null 覆盖
        assertThat(runStatus(runId)).isEqualTo("COMPLETED");
        assertThat(jdbc.queryForObject("SELECT output_json ->> '$.answer' FROM evaluation_runs WHERE id = ?",
                String.class, runId)).isEqualTo("42");

        // 一次查询能看到两个轮次
        assertThat(data(get("/api/v1/runs/" + runId + "/evaluation-rounds")))
                .extracting(JsonNode::asInt).containsExactly(1, 2);
        JsonNode detail = data(get("/api/v1/runs/" + runId));
        assertThat(detail.path("evaluationRounds").size()).isEqualTo(2);
        assertThat(detail.path("evaluationRounds").get(0).path("planVersionId").asText())
                .isEqualTo(planA);
        assertThat(detail.path("evaluationRounds").get(0).path("items").get(0).path("verdict").asText())
                .isEqualTo("PASS");
        assertThat(detail.path("evaluationRounds").get(1).path("planVersionId").asText())
                .isEqualTo(planB);
    }

    @Test
    @DisplayName("重评前置校验：未封口、跨实验、未完成的 Run 一律拒绝")
    void reevaluationRejectsUnsealedAndForeignRuns() {
        Online finished = claimedOnlineRun();
        assertThat(completeRun(finished.attemptId(), finished.token(), "SUCCESS",
                "{\"answer\":\"42\"}", finished.eventIds()).getStatusCode().value()).isEqualTo(200);

        // 另一个实验里放一个还没被封口的 Run（避免被后续领取顺手带走）
        Scenario scenario = scenarioWith(publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}"))), 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));
        String pendingRunId = runIdOf(experimentId, "QUEUED");

        ObjectNode unsealedBody = objectMapper.createObjectNode();
        unsealedBody.put("planVersionId", scenario.planVersionId());
        unsealedBody.putArray("runIds").add(pendingRunId);
        ResponseEntity<String> unsealed = post("/api/v1/experiments/" + experimentId + "/reevaluations",
                idem("reeval-unsealed"), unsealedBody.toString());
        assertThat(unsealed.getStatusCode().value()).isEqualTo(409);
        assertThat(codeOf(unsealed)).isEqualTo("INVALID_STATE_TRANSITION");
        assertThat(unsealed.getBody()).contains("只有已封口的 Run 才能重评");

        // 跨实验：Run 属于另一个实验
        ObjectNode cross = objectMapper.createObjectNode();
        cross.put("planVersionId", planVersionOf(finished.runId()));
        cross.putArray("runIds").add(pendingRunId);
        ResponseEntity<String> foreign = post(
                "/api/v1/experiments/" + finished.experimentId() + "/reevaluations",
                idem("reeval-cross"), cross.toString());
        assertThat(foreign.getStatusCode().value()).isEqualTo(400);
        assertThat(foreign.getBody()).contains("不属于该实验");
        assertThat(evalRound(pendingRunId)).as("被拒的请求不得改动任何 Run").isEqualTo(1);

        // 缺 planVersionId 且实验没绑定方案 → 400，而不是静默用空方案去评
        ObjectNode noPlan = objectMapper.createObjectNode();
        noPlan.putArray("runIds").add(finished.runId());
        ResponseEntity<String> missingPlan = post(
                "/api/v1/experiments/" + finished.experimentId() + "/reevaluations",
                idem("reeval-noplan"), noPlan.toString());
        // 实验有绑定方案，因此这里应当成功；用它证明"省略 planVersionId 就沿用实验当前版本"
        assertThat(missingPlan.getStatusCode().value()).isEqualTo(202);
        assertThat(data(missingPlan).path("planVersionId").asText())
                .isEqualTo(planVersionOf(finished.runId()));
    }

    // ================================================================== ⑨ 离线

    @Test
    @DisplayName("离线 Run 走同一入口：纯评测任务、按 Run 读轨迹、结论同样落库")
    void offlineRunUsesTheSameEngine() {
        Scenario scenario = scenarioWith(publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}"))), 2);
        String experimentId = createOfflineExperiment(scenario, "historical_a", 1);
        String artifactId = uploadLines(List.of(
                runLine("historical_a", "case-1", 1, "record-001", "{\"answer\":\"2\"}"),
                runLine("historical_a", "case-2", 1, "record-002", "{\"answer\":\"\"}")));
        String importBatchId = dataId(createImport(experimentId, scenario.datasetVersionId(),
                artifactId, idem("import")));
        process(importBatchId);
        start(experimentId, idem("start"));

        // 导入不产生"评测 Job"，两个 Run 直接处于"已封口、待评测"
        assertThat(count("SELECT COUNT(*) FROM evaluation_runs WHERE experiment_id = ? AND status = 'EVALUATING'"
                + " AND sealed_at IS NOT NULL", experimentId)).isEqualTo(2);

        List<JsonNode> tasks = claimAs(workerId("runner"), "RUN:MOCK");
        assertThat(tasks).hasSize(2);
        assertThat(tasks).allSatisfy(task -> {
            assertThat(task.path("kind").asText()).isEqualTo("RUN");
            JsonNode input = task.path("input");
            assertThat(input.path("phase").asText()).isEqualTo("EVALUATE_ONLY");
            assertThat(input.path("evalRound").asInt()).isEqualTo(1);
            JsonNode snapshot = input.path("runSnapshot");
            assertThat(snapshot.path("mode").asText()).isEqualTo("OFFLINE");
            // 离线 Run 没有执行 Attempt；NON_NULL 序列化下该字段整体缺省
            assertThat(isNullOrMissing(snapshot.path("acceptedAttemptId"))).isTrue();
            assertThat(snapshot.path("trace").path("sealed").asBoolean()).isTrue();
            // 离线轨迹来自导入，按 run_id 读取
            assertThat(snapshot.path("trace").path("eventsUrl").asText()).doesNotContain("attemptId=");
            assertThat(snapshot.path("trace").path("eventCount").asInt()).isEqualTo(1);
        });

        // 一条有输出、一条输出为空：同一引擎给出两个不同结论
        JsonNode withOutput = tasks.stream()
                .filter(t -> t.path("input").path("runSnapshot").path("output").path("answer").asText()
                        .equals("2"))
                .findFirst().orElseThrow(() -> new AssertionError("没有领到有输出的那个离线 Run"));
        JsonNode emptyOutput = taskOf(tasks, tasks.stream()
                .map(t -> t.path("runId").asText())
                .filter(id -> !id.equals(withOutput.path("runId").asText()))
                .findFirst().orElseThrow());

        assertThat(completeRunWith(withOutput.path("attemptId").asText(),
                withOutput.path("leaseToken").asText(), "UNKNOWN", null, List.of(),
                List.of(eval(withOutput, "output.non_empty", "PASS", new BigDecimal("1.0"),
                        "输出非空"))).getStatusCode().value()).isEqualTo(200);
        assertThat(completeRunWith(emptyOutput.path("attemptId").asText(),
                emptyOutput.path("leaseToken").asText(), "UNKNOWN", null, List.of(),
                List.of(eval(emptyOutput, "output.non_empty", "FAIL", new BigDecimal("0.0"),
                        "输出为空"))).getStatusCode().value()).isEqualTo(200);

        assertThat(count("SELECT COUNT(*) FROM evaluation_runs WHERE experiment_id = ?"
                + " AND status = 'COMPLETED'", experimentId)).isEqualTo(2);
        assertThat(count("SELECT COUNT(*) FROM evaluation_results r JOIN evaluation_runs u"
                + " ON u.id = r.run_id WHERE u.experiment_id = ?", experimentId)).isEqualTo(2);
        // 纯评测 Attempt 会留下记录（它是"谁评的"审计线索），但它不产生新的业务事件：
        // 轨迹仍然只有导入时的那一条，评测尝试不会污染被评测对象的观测
        assertThat(count("SELECT COUNT(*) FROM run_attempts a JOIN evaluation_runs r"
                + " ON r.id = a.run_id WHERE r.experiment_id = ?", experimentId)).isEqualTo(2);
        assertThat(count("SELECT COUNT(*) FROM trace_events e JOIN evaluation_runs r"
                + " ON r.id = e.run_id WHERE r.experiment_id = ?", experimentId)).isEqualTo(2);
        assertThat(count("SELECT COUNT(*) FROM experiments WHERE id = ? AND status = 'COMPLETED'",
                experimentId)).isEqualTo(1);
    }

    @Test
    @DisplayName("业务失败的 Run 仍进入评测，缺失输出报不适用")
    void businessFailureIsStillEvaluated() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));

        JsonNode task = single(claimAs(workerId("runner"), "RUN:MOCK"));
        String runId = task.path("runId").asText();
        String attemptId = task.path("attemptId").asText();
        String token = task.path("leaseToken").asText();
        List<String> eventIds = appendEvents(attemptId, token, sampleEvents());

        // 业务失败、没有输出；评测仍然要给出结论（"不适配"而不是"通过"）
        ResponseEntity<String> completed = completeRunWith(attemptId, token, "FAILURE", null,
                eventIds,
                List.of(new Eval(planItemIdOf(task, "output.non_empty"), "NOT_APPLICABLE", null,
                        "来源缺失输出，无法判断是否为空", "[]",
                        "{\"outputPath\":\"answer\",\"outputPresent\":false}", "RULE")));
        assertThat(completed.getStatusCode().value()).as("%s", completed.getBody()).isEqualTo(200);

        assertThat(jdbc.queryForObject("SELECT task_outcome FROM evaluation_runs WHERE id = ?",
                String.class, runId)).isEqualTo("FAILURE");
        // 评测完成不等于执行成功：Run 的 task_outcome 仍然记录业务失败
        assertThat(runStatus(runId)).isEqualTo("COMPLETED");
        assertThat(runStatus(runId)).isNotEqualTo("FAILED");
        assertThat(jdbc.queryForObject("SELECT verdict FROM evaluation_results WHERE run_id = ?",
                String.class, runId)).isEqualTo("NOT_APPLICABLE");
        assertThat(jdbc.queryForObject("SELECT score FROM evaluation_results WHERE run_id = ?",
                BigDecimal.class, runId)).isNull();
    }

    // ================================================================== 辅助

    /** 已领取、尚未完成的在线任务。 */
    private record Online(String experimentId, String runId, JsonNode task, String attemptId,
                          String token, List<String> eventIds) {
    }

    private Online claimedOnlineRun() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));
        JsonNode task = single(claimAs(workerId("runner"), "RUN:MOCK"));
        String attemptId = task.path("attemptId").asText();
        String token = task.path("leaseToken").asText();
        List<String> eventIds = appendEvents(attemptId, token, sampleEvents());
        return new Online(experimentId, task.path("runId").asText(), task, attemptId, token, eventIds);
    }

    private String planVersionOf(String runId) {
        return jdbc.queryForObject("SELECT evaluation_plan_version_id FROM evaluation_runs WHERE id = ?",
                String.class, runId);
    }
}
