package com.repopilot.it;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.repopilot.common.hash.Sha256;
import com.repopilot.common.id.Ulid;
import org.junit.jupiter.api.BeforeEach;
import org.springframework.core.io.ByteArrayResource;
import org.springframework.http.HttpEntity;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpMethod;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.util.LinkedMultiValueMap;
import org.springframework.util.MultiValueMap;

import java.math.BigDecimal;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;

/**
 * 执行链路测试基类：用**真实 HTTP** 造出"已发布版本 + 实验 + Worker 协议"的完整前置。
 *
 * <p>为什么不用 {@code Fixtures} 直接插表：TASK-004 的核心是"提交时校验版本状态与数量"，
 * 绕过 API 造数据会把被测的校验逻辑整个跳过。这里只在需要突破上限时用 JDBC 补充。
 */
abstract class AbstractExecutionIT extends AbstractApiIT {

    protected static final String WORKER_TOKEN = "it-worker-token";

    /** 重试预算属于配置，不属于用例。写死数字会让"改了配置忘了改用例"变成一批莫名其妙的重试失败。 */
    @org.springframework.beans.factory.annotation.Autowired
    protected com.repopilot.common.worker.WorkerProperties workerProps;

    /** 单 Run 的尝试预算（含首次）。 */
    protected int attemptBudget() {
        return workerProps.maxAttemptsPerRun();
    }

    /**
     * 每个用例从**干净的执行状态**开始。
     *
     * <p>为什么需要：领取（{@code /internal/v1/work/claim}）是全局队列语义，
     * 没有"只领我这个实验"的参数——这正是生产要的行为。上一个用例留下的 QUEUED Run
     * 会被下一个用例领走，断言就会指向别人的 Run。清理只覆盖执行域，不动 Agent/数据集/算子
     * 等 TASK-002/003 的种子与用例数据。
     *
     * <p>删除顺序受外键约束：先断开 {@code evaluation_runs} 指向 Attempt 与 Artifact 的列
     * （存在循环引用），再自底向上删。
     */
    @BeforeEach
    void resetExecutionState() {
        // TASK-005：导入回执外键指向 Run，必须在删 Run 之前清掉，
        // 否则上一个用例留下的批次记录会让清理本身失败。
        jdbc.update("DELETE FROM import_records");
        jdbc.update("DELETE FROM import_errors");
        jdbc.update("UPDATE evaluation_runs SET active_attempt_id = NULL, accepted_attempt_id = NULL,"
                + " output_artifact_id = NULL");
        jdbc.update("DELETE FROM annotation_records");
        jdbc.update("DELETE FROM annotation_tasks");
        jdbc.update("DELETE FROM evaluation_results");
        // V3 之后没有评测 Job 与批次：一题一任务，结论直接挂在 Run 上。
        // 这段清理因此短了一条"回执 → Job → 批次"的链路，只剩下 Run 域。
        jdbc.update("DELETE FROM trace_events");
        jdbc.update("DELETE FROM run_attempts");
        // 只删除 Run 侧产物：导入用的 Artifact 没有 run_id，属于 TASK-003 的用例数据
        jdbc.update("DELETE FROM artifacts WHERE run_id IS NOT NULL");
        jdbc.update("DELETE FROM evaluation_runs");
        // Run 删完，批次才没有引用者（evaluation_runs.import_batch_id 反向依赖这里）
        jdbc.update("DELETE FROM import_batches");
        // TASK-011：Outbox 是多态表（无外键），必须显式清理。
        // 不清会让上一个用例的 PENDING 事件被本用例的发布扫描捞走，
        // 断言"本轮发布了 N 条"就会数到别人的事件
        jdbc.update("DELETE FROM outbox_events");
        // V2 Step 4 起 inbox_events 已被 V8 迁移删除，消息去重改由
        // claim-one 的条件更新保证，这里没有需要清理的去重表了
    }

    /** 一次可用实验所需的已发布版本。 */
    protected record Scenario(String suffix,
                              String agentVersionId,
                              String datasetVersionId,
                              String planVersionId,
                              String planItemId) {
    }

    protected Scenario seedPublished(int caseCount) {
        return seedPublished(caseCount, "MOCK");
    }

    /**
     * 指定 RunnerType 的已发布版本。
     *
     * <p>{@code runnerType} 同时决定 {@code agentType}：MOCK Runner 配 MOCK Agent，
     * 其余配 CODING——两者语义不同，混着写会让报告里的"这是什么 Agent"变成噪音。
     */
    protected Scenario seedPublished(int caseCount, String runnerType) {
        String suffix = Ulid.newId().substring(18);
        String agentType = "MOCK".equals(runnerType) ? "MOCK" : "CODING";
        String model = "MOCK".equals(runnerType) ? "mock-model" : "cli-default";

        String agentId = dataId(post("/api/v1/agents", "it-agent-" + suffix,
                """
                {"code":"agent-%s","name":"执行测试 Agent","agentType":"%s"}
                """.formatted(suffix, agentType)));
        String agentVersionId = dataId(post("/api/v1/agents/" + agentId + "/versions",
                "it-agent-version-" + suffix,
                """
                {"runnerType":"%s","config":{"model":"%s","temperature":0}}
                """.formatted(runnerType, model)));
        assertThat(post("/api/v1/agent-versions/" + agentVersionId + "/publish",
                "it-agent-publish-" + suffix, "{}").getStatusCode().value()).isEqualTo(200);

        String datasetId = dataId(post("/api/v1/datasets", "it-dataset-" + suffix,
                """
                {"code":"ds-%s","name":"执行测试数据集"}
                """.formatted(suffix)));
        String datasetVersionId = dataId(post("/api/v1/datasets/" + datasetId + "/versions",
                "it-dataset-version-" + suffix,
                """
                {"description":"v1"}
                """));
        for (int i = 1; i <= caseCount; i++) {
            ResponseEntity<String> created = post(
                    "/api/v1/dataset-versions/" + datasetVersionId + "/cases",
                    "it-case-" + suffix + "-" + i,
                    """
                    {"caseKey":"case-%d","taskType":"AGENT_TASK",
                     "input":{"prompt":"请回答第 %d 题"},"expected":{"answer":"42"}}
                    """.formatted(i, i));
            assertThat(created.getStatusCode().value()).isEqualTo(201);
        }
        assertThat(post("/api/v1/dataset-versions/" + datasetVersionId + "/publish",
                "it-dataset-publish-" + suffix, "{}").getStatusCode().value()).isEqualTo(200);

        String evaluatorId = evaluatorId("output.non_empty");
        String planId = dataId(post("/api/v1/evaluation-plans", "it-plan-" + suffix,
                """
                {"code":"plan-%s","name":"执行测试方案"}
                """.formatted(suffix)));
        ResponseEntity<String> planVersion = post("/api/v1/evaluation-plans/" + planId + "/versions",
                "it-plan-version-" + suffix,
                """
                {"config":{"threshold":0.5},"items":[{"evaluatorDefinitionId":"%s",
                 "executionOrder":1,"required":true,"config":{}}]}
                """.formatted(evaluatorId));
        String planVersionId = dataId(planVersion);
        String planItemId = data(planVersion).path("items").path(0).path("id").asText();
        assertThat(post("/api/v1/evaluation-plan-versions/" + planVersionId + "/publish",
                "it-plan-publish-" + suffix, "{}").getStatusCode().value()).isEqualTo(200);

        return new Scenario(suffix, agentVersionId, datasetVersionId, planVersionId, planItemId);
    }

    protected String evaluatorId(String key) {
        JsonNode page = data(get("/api/v1/evaluators?page=1&pageSize=100&key=" + key));
        JsonNode items = page.path("items");
        assertThat(items.isArray()).as("算子清单应已由种子导入").isTrue();
        assertThat(items.size()).as("算子 " + key + " 应存在").isGreaterThan(0);
        return items.get(0).path("id").asText();
    }

    protected String createExperiment(Scenario scenario, int targetCount, int repeatCount) {
        ArrayNode targets = objectMapper.createArrayNode();
        for (int i = 1; i <= targetCount; i++) {
            targets.addObject()
                    .put("targetKey", "target-" + i)
                    .put("displayName", "Target " + i)
                    .put("agentVersionId", scenario.agentVersionId())
                    .put("repeatCount", repeatCount);
        }
        ObjectNode body = objectMapper.createObjectNode();
        body.put("name", "实验-" + scenario.suffix() + "-" + targetCount + "x" + repeatCount);
        body.put("mode", "ONLINE");
        body.put("datasetVersionId", scenario.datasetVersionId());
        body.put("evaluationPlanVersionId", scenario.planVersionId());
        body.putObject("config").putObject("budget").put("maxCostUsd", 1.0);
        body.set("targets", targets);

        ResponseEntity<String> created = post("/api/v1/experiments",
                "it-exp-" + scenario.suffix() + "-" + targetCount + "x" + repeatCount, body.toString());
        assertThat(created.getStatusCode().value()).isEqualTo(201);
        return dataId(created);
    }

    protected ResponseEntity<String> start(String experimentId, String key) {
        ResponseEntity<String> response = post("/api/v1/experiments/" + experimentId + "/start", key, "{}");
        assertThat(response.getStatusCode().value())
                .as("start 应返回 202，实际: %s", response.getBody()).isEqualTo(202);
        return response;
    }

    protected List<JsonNode> claim(String workerId, int maxTasks) {
        ObjectNode body = objectMapper.createObjectNode();
        body.put("workerId", workerId);
        body.putArray("capabilities").add("RUN:MOCK");
        body.put("maxTasks", maxTasks);
        ResponseEntity<String> response = workerPost("/internal/v1/work/claim", body);
        assertThat(response.getStatusCode().value()).isEqualTo(200);
        List<JsonNode> tasks = new ArrayList<>();
        data(response).path("tasks").forEach(tasks::add);
        return tasks;
    }

    protected ResponseEntity<String> workerPost(String path, Object body) {
        HttpHeaders headers = new HttpHeaders();
        headers.setContentType(MediaType.APPLICATION_JSON);
        headers.setBearerAuth(WORKER_TOKEN);
        return restTemplate.exchange(path, HttpMethod.POST, new HttpEntity<>(body, headers), String.class);
    }

    protected ResponseEntity<String> workerPostNoAuth(String path, Object body) {
        HttpHeaders headers = new HttpHeaders();
        headers.setContentType(MediaType.APPLICATION_JSON);
        return restTemplate.exchange(path, HttpMethod.POST, new HttpEntity<>(body, headers), String.class);
    }

    /** 上传一批事件并返回后端确认的 eventId（顺序与请求一致）。 */
    protected List<String> appendEvents(String attemptId, String token, List<Map<String, Object>> events) {
        ResponseEntity<String> response = appendEventsRaw(attemptId, token, events);
        assertThat(response.getStatusCode().value())
                .as("事件写入应成功: %s", response.getBody()).isEqualTo(200);
        List<String> ids = new ArrayList<>();
        data(response).path("items").forEach(item -> ids.add(item.path("eventId").asText()));
        return ids;
    }

    /** 不做状态码断言的原始调用：用于"应当被拒绝"的场景。 */
    protected ResponseEntity<String> appendEventsRaw(String attemptId, String token,
                                                     List<Map<String, Object>> events) {
        ObjectNode body = objectMapper.createObjectNode();
        body.put("leaseToken", token);
        body.set("events", objectMapper.valueToTree(events));
        return workerPost("/internal/v1/run-attempts/" + attemptId + "/events", body);
    }

    protected ResponseEntity<String> heartbeat(String attemptId, String token) {
        ObjectNode body = objectMapper.createObjectNode();
        body.put("leaseToken", token);
        return workerPost("/internal/v1/run-attempts/" + attemptId + "/heartbeat", body);
    }

    /** 请求里带的 eventId（不经过服务端确认），用于"整批被拒"后的断言。 */
    protected static List<String> eventIdsOf(List<Map<String, Object>> events) {
        return events.stream().map(e -> String.valueOf(e.get("eventId"))).toList();
    }

    /** 服务端对每条事件的判定：ACCEPTED / DUPLICATE。 */
    protected List<String> ackStatuses(ResponseEntity<String> response) {
        List<String> statuses = new ArrayList<>();
        data(response).path("items").forEach(item -> statuses.add(item.path("status").asText()));
        return statuses;
    }

    protected static String manifest(List<String> eventIds) {
        List<String> sorted = new ArrayList<>(eventIds);
        sorted.sort(String::compareTo);
        return Sha256.ofUtf8(String.join("\n", sorted));
    }

    protected ResponseEntity<String> complete(String attemptId, String token, String outcome,
                                              JsonNode output, List<String> eventIds) {
        ObjectNode body = objectMapper.createObjectNode();
        body.put("leaseToken", token);
        body.put("taskOutcome", outcome);
        body.set("output", output);
        body.putObject("usage").put("totalTokens", 12);
        body.put("expectedEventCount", eventIds.size());
        body.put("eventManifestSha256", manifest(eventIds));
        // V3：结论与执行结果同一次交回，缺必需项会被 400 拒绝。
        // 这个辅助方法代表"正常封口"，因此默认补齐"全部方案项通过"；
        // 想验证"缺结论被拒"的用例用 completeRunWith(..., null) 显式构造。
        body.set("evaluations", evaluationsNode(defaultPassEvalsOfAttempt(attemptId)));
        return workerPost("/internal/v1/run-attempts/" + attemptId + "/complete", body);
    }

    protected ResponseEntity<String> fail(String attemptId, String token, String code, boolean retryable) {
        ObjectNode body = objectMapper.createObjectNode();
        body.put("leaseToken", token);
        body.put("errorCode", code);
        body.put("errorMessage", "测试失败: " + code);
        body.put("retryableHint", retryable);
        return workerPost("/internal/v1/run-attempts/" + attemptId + "/fail", body);
    }

    protected ResponseEntity<String> uploadArtifact(String runId, String attemptId, String token,
                                                    String content) {
        HttpHeaders headers = new HttpHeaders();
        headers.setContentType(MediaType.MULTIPART_FORM_DATA);
        headers.setBearerAuth(WORKER_TOKEN);
        MultiValueMap<String, Object> form = new LinkedMultiValueMap<>();
        form.add("runId", runId);
        form.add("attemptId", attemptId);
        form.add("leaseToken", token);
        form.add("artifactType", "OUTPUT");
        form.add("file", new ByteArrayResource(content.getBytes()) {
            @Override
            public String getFilename() {
                return "output.txt";
            }
        });
        return restTemplate.exchange("/internal/v1/artifacts", HttpMethod.POST,
                new HttpEntity<>(form, headers), String.class);
    }

    /**
     * Worker 回拉输出制品（{@code WORKER_UPLOAD_ARTIFACT=true} 时的纯评测依赖）。
     *
     * <p>{@code runId} 传 null 表示"不带归属校验"，用来验证它的缺省行为。
     */
    protected ResponseEntity<byte[]> downloadWorkerArtifact(String artifactId, String runId) {
        HttpHeaders headers = new HttpHeaders();
        headers.setBearerAuth(WORKER_TOKEN);
        return downloadWorkerArtifact(artifactId, runId, headers);
    }

    protected ResponseEntity<byte[]> downloadWorkerArtifact(String artifactId, String runId,
                                                            HttpHeaders headers) {
        String path = "/internal/v1/artifacts/" + artifactId
                + (runId == null || runId.isBlank() ? "" : "?runId=" + runId);
        return restTemplate.exchange(path, HttpMethod.GET,
                new HttpEntity<>(headers), byte[].class);
    }

    /**
     * 标准五个事件（与服务端注册表的必填字段一致）。
     *
     * <p>eventId 与 occurredAt 都由"Worker"生成并在重发时保持不变——服务端把它们都计入
     * eventHash，重发时换掉任何一个都会被判成"同 ID 异内容"而不是重放。
     */
    protected List<Map<String, Object>> sampleEvents() {
        String at = "2026-10-18T00:00:00.000Z";
        return List.of(
                Map.of("eventId", Ulid.newId(), "eventType", "RUN_STARTED", "sequenceNo", 1,
                        "occurredAt", at, "payload", Map.of("runnerType", "MOCK")),
                Map.of("eventId", Ulid.newId(), "eventType", "MODEL_REQUEST", "sequenceNo", 2,
                        "occurredAt", at, "payload", Map.of("model", "mock-model", "requestSummary", "q")),
                Map.of("eventId", Ulid.newId(), "eventType", "MODEL_RESPONSE", "sequenceNo", 3,
                        "occurredAt", at, "payload", Map.of("model", "mock-model", "outputSummary", "a")),
                Map.of("eventId", Ulid.newId(), "eventType", "OUTPUT_PRODUCED", "sequenceNo", 4,
                        "occurredAt", at, "payload", Map.of("outputSummary", "answer")),
                Map.of("eventId", Ulid.newId(), "eventType", "RUN_COMPLETED", "sequenceNo", 5,
                        "occurredAt", at, "payload", Map.of("taskOutcome", "SUCCESS"))
        );
    }

    protected String runIdOf(String experimentId, String status) {
        return jdbc.queryForObject("SELECT id FROM evaluation_runs WHERE experiment_id = ? AND status = ?"
                + " ORDER BY created_at, id LIMIT 1", String.class, experimentId, status);
    }

    // ==================================================================
    // 评测侧助手（TASK-007 建立，TASK-009 复用，V3 按"一题一任务"重写）
    //
    // V3 之前这里有一整套 "jobComplete / jobFail / singleJobId / forceRetryDue"：
    // 因为评测是**第二个任务**，测试必须扮演第二个 Worker 再领一次。
    // 现在评测结论随同一次 /complete 交回，所以助手的形状变成了
    // "把结论塞进完成请求" —— 少一次领取、少一张表、少一套重试时钟。
    //
    // 仍保留"真的走 Worker 协议"的做法（而不是直接 INSERT 结论）：
    // 标注工作台、报告、门禁要验证的都是"真实协议产出的数据能否被正确读出"，
    // 直接插表会让被测的校验路径整个跳过。
    // ==================================================================

    /** 方案里的一项：算子 + 串行顺序 + 算子配置。 */
    protected record PlanItem(String evaluatorKey, int order, String config) {
    }

    protected static PlanItem item(String key, int order, String config) {
        return new PlanItem(key, order, config);
    }

    /** 一条待提交的评测结论。 */
    protected record Eval(String planItemId, String verdict, BigDecimal score, String reason,
                          String evidenceJson, String resultJson, String generatedBy) {
    }

    /** 在既有方案下追加一个已发布版本：需要"同 Run 不同方案版本"或自定义算子集时用。 */
    protected String publishPlan(List<PlanItem> items) {
        return publishPlan(items, null);
    }

    /**
     * 同上，但可额外写入 {@code config.gateRules}（TASK-010 报告门禁用）。
     *
     * <p>{@code gateJson} 是 {@code gateRules} 对象的 JSON 文本；为 {@code null} 时不写该字段，
     * 用于验证"没有配置门禁规则"这一分支。
     */
    protected String publishPlan(List<PlanItem> items, String gateJson) {
        Scenario seed = seedPublished(1);
        String planId = jdbc.queryForObject("SELECT plan_id FROM evaluation_plan_versions WHERE id = ?",
                String.class, seed.planVersionId());
        ArrayNode array = objectMapper.createArrayNode();
        for (PlanItem planItem : items) {
            ObjectNode node = array.addObject();
            node.put("evaluatorDefinitionId", evaluatorId(planItem.evaluatorKey()));
            node.put("executionOrder", planItem.order());
            node.put("required", true);
            node.set("config", json(planItem.config()));
        }
        ObjectNode body = objectMapper.createObjectNode();
        ObjectNode config = body.putObject("config");
        config.put("threshold", 0.5);
        if (gateJson != null) {
            config.set("gateRules", json(gateJson));
        }
        body.set("items", array);
        ResponseEntity<String> created = post("/api/v1/evaluation-plans/" + planId + "/versions",
                idem("plan"), body.toString());
        assertThat(created.getStatusCode().value())
                .as("创建方案版本: %s", created.getBody()).isEqualTo(201);
        String versionId = dataId(created);
        ResponseEntity<String> published = post(
                "/api/v1/evaluation-plan-versions/" + versionId + "/publish", idem("publish"), "{}");
        assertThat(published.getStatusCode().value())
                .as("发布方案版本: %s", published.getBody()).isEqualTo(200);
        return versionId;
    }

    /** 用指定的方案版本 + 指定的用例数造一份场景。 */
    protected Scenario scenarioWith(String planVersionId, int caseCount) {
        Scenario seed = seedPublished(caseCount);
        return new Scenario(seed.suffix(), seed.agentVersionId(), seed.datasetVersionId(),
                planVersionId, seed.planItemId());
    }

    /**
     * 以指定能力领取任务。
     *
     * <p>V3 起只有 {@code RUN:<runnerType>} 一种能力有意义：评测跟着执行走，
     * 最后一个能领任务的人必须也能跑 Agent。{@code EVAL:*} 仍可被解析
     * （旧 Worker 不会因为声明了它而报错），但它不再决定谁能领。
     */
    protected List<JsonNode> claimAs(String workerId, String... capabilities) {
        ObjectNode body = objectMapper.createObjectNode();
        body.put("workerId", workerId);
        ArrayNode array = body.putArray("capabilities");
        for (String capability : capabilities) {
            array.add(capability);
        }
        body.put("maxTasks", 5);
        ResponseEntity<String> response = workerPost("/internal/v1/work/claim", body);
        assertThat(response.getStatusCode().value())
                .as("领取: %s", response.getBody()).isEqualTo(200);
        List<JsonNode> tasks = new ArrayList<>();
        data(response).path("tasks").forEach(tasks::add);
        return tasks;
    }

    protected static JsonNode single(List<JsonNode> tasks) {
        assertThat(tasks).hasSize(1);
        return tasks.get(0);
    }

    protected static JsonNode taskOf(List<JsonNode> tasks, String runId) {
        return tasks.stream()
                .filter(task -> runId.equals(task.path("runId").asText()))
                .findFirst()
                .orElseThrow(() -> new AssertionError("没有领到 Run " + runId + " 的任务"));
    }

    // ------------------------------------------------------------------ 方案项

    /** 任务下发的方案项 id，顺序即执行顺序。 */
    protected static List<String> planItemIds(JsonNode task) {
        List<String> ids = new ArrayList<>();
        task.path("input").path("planItems").forEach(node -> ids.add(node.path("planItemId").asText()));
        return ids;
    }

    /** 按算子 key 找到任务里的方案项 id。 */
    protected static String planItemIdOf(JsonNode task, String evaluatorKey) {
        for (JsonNode node : task.path("input").path("planItems")) {
            if (evaluatorKey.equals(node.path("evaluator").path("key").asText())) {
                return node.path("planItemId").asText();
            }
        }
        throw new AssertionError("任务里没有算子 " + evaluatorKey + " 的方案项");
    }

    /**
     * 该方案项应该由谁生成结论。
     *
     * <p>服务端会校验这个一致性（{@code EvaluationResultWriter.requireGeneratorMatchesEvaluator}），
     * 测试从这里推导而不是每处手写，才不会出现"改一个算子类型就要改十个用例"。
     */
    protected static String generatedByOf(JsonNode planItemNode) {
        return switch (planItemNode.path("evaluator").path("type").asText()) {
            case "LLM_JUDGE" -> "LLM";
            case "TEST" -> "TEST";
            default -> "RULE";
        };
    }

    /** 单个方案项的结论（按算子 key 定位）。 */
    protected Eval eval(JsonNode task, String evaluatorKey, String verdict, BigDecimal score, String reason) {
        JsonNode found = null;
        for (JsonNode node : task.path("input").path("planItems")) {
            if (evaluatorKey.equals(node.path("evaluator").path("key").asText())) {
                found = node;
            }
        }
        assertThat(found).as("任务里应包含算子 " + evaluatorKey).isNotNull();
        return new Eval(found.path("planItemId").asText(), verdict, score, reason, "[]",
                "{\"note\":\"it\"}", generatedByOf(found));
    }

    /** 全部方案项统一结论。 */
    protected List<Eval> evals(JsonNode task, String verdict, BigDecimal score, String reason) {
        List<Eval> list = new ArrayList<>();
        for (JsonNode node : task.path("input").path("planItems")) {
            list.add(new Eval(node.path("planItemId").asText(), verdict, score, reason, "[]",
                    "{\"note\":\"it\"}", generatedByOf(node)));
        }
        return list;
    }

    /** 全部方案项通过。 */
    protected List<Eval> passAll(JsonNode task) {
        return evals(task, "PASS", new BigDecimal("1.0"), "测试默认通过");
    }

    // -------------------------------------------------------------- 一次性交回

    /** 把结论列表转成请求体里的 {@code evaluations} 数组（手工拼 body 的用例复用）。 */
    protected ArrayNode evaluationsNode(List<Eval> evaluations) {
        ArrayNode array = objectMapper.createArrayNode();
        for (Eval evaluation : evaluations) {
            ObjectNode node = array.addObject();
            node.put("planItemId", evaluation.planItemId());
            node.put("verdict", evaluation.verdict());
            if (evaluation.score() != null) {
                node.set("score", objectMapper.getNodeFactory().numberNode(evaluation.score()));
            }
            node.put("reason", evaluation.reason());
            node.set("evidence", json(evaluation.evidenceJson() == null ? "[]" : evaluation.evidenceJson()));
            node.set("result", json(evaluation.resultJson() == null ? "{}" : evaluation.resultJson()));
            node.put("generatedBy", evaluation.generatedBy());
        }
        return array;
    }

    /** 以字符串 JSON 提交执行结果 + 评测结论（{@code outputJson} 传 null 表示没有输出）。 */
    protected ResponseEntity<String> completeRunWith(String attemptId, String token, String outcome,
                                                     String outputJson, List<String> eventIds,
                                                     List<Eval> evaluations) {
        ObjectNode body = objectMapper.createObjectNode();
        body.put("leaseToken", token);
        body.put("taskOutcome", outcome);
        if (outputJson != null) {
            body.set("output", json(outputJson));
        }
        body.putObject("usage").put("totalTokens", 12);
        body.put("expectedEventCount", eventIds.size());
        body.put("eventManifestSha256", manifest(eventIds));
        if (evaluations != null) {
            body.set("evaluations", evaluationsNode(evaluations));
        }
        return workerPost("/internal/v1/run-attempts/" + attemptId + "/complete", body);
    }

    /**
     * 标准完成：执行结果 + "全部方案项通过"。
     *
     * <p>为什么默认补齐结论而不是留空：V3 里没有"执行完了、评测另外排队"这个中间态，
     * 不交结论的回执会被 400 拒绝（缺必需项）。想验证那条拒绝路径的用例
     * 用 {@link #completeRunWith} 显式传 {@code null}。
     */
    protected ResponseEntity<String> completeRun(String attemptId, String token, String outcome,
                                                 String outputJson, List<String> eventIds) {
        return completeRunWith(attemptId, token, outcome, outputJson, eventIds,
                defaultPassEvalsOfAttempt(attemptId));
    }

    /**
     * 按库里的方案项生成"全通过"结论。
     *
     * <p>查库而不是读任务 JSON，是为了让 {@link #completeRun} 保持原来的四参数签名——
     * 绝大多数用例关心的是"正常跑完"，不该为此多传一个任务节点。
     */
    protected List<Eval> defaultPassEvalsOfAttempt(String attemptId) {
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT i.id AS item_id, e.evaluator_type AS evaluator_type"
                        + " FROM evaluation_plan_items i"
                        + " JOIN evaluator_definitions e ON e.id = i.evaluator_definition_id"
                        + " JOIN evaluation_runs r ON r.evaluation_plan_version_id = i.plan_version_id"
                        + " WHERE r.id = (SELECT run_id FROM run_attempts WHERE id = ?)"
                        + "   AND i.required = 1"
                        + " ORDER BY i.execution_order, i.id", attemptId);
        List<Eval> list = new ArrayList<>(rows.size());
        for (Map<String, Object> row : rows) {
            String type = String.valueOf(row.get("evaluator_type"));
            String generatedBy = switch (type) {
                case "LLM_JUDGE" -> "LLM";
                case "TEST" -> "TEST";
                default -> "RULE";
            };
            list.add(new Eval(String.valueOf(row.get("item_id")), "PASS", new BigDecimal("1.0"),
                    "测试默认通过", "[]", "{\"note\":\"it\"}", generatedBy));
        }
        return list;
    }

    /** 把重试时间提前，等下一次领取不用真的等退避窗口。 */
    protected void forceRetryDue(String runId) {
        jdbc.update("UPDATE evaluation_runs SET next_retry_at = ? WHERE id = ?",
                Timestamp.from(Instant.now().minusSeconds(5)), runId);
    }

    /** 空字段在 NON_NULL 序列化下表现为缺省节点，两种情况都算"没有值"。 */
    protected static boolean isNullOrMissing(JsonNode node) {
        return node == null || node.isNull() || node.isMissingNode();
    }

    protected String runStatus(String runId) {
        return jdbc.queryForObject("SELECT status FROM evaluation_runs WHERE id = ?",
                String.class, runId);
    }

    /** Run 当前的评测轮次（首次 1，每次重评 +1）。 */
    protected int evalRound(String runId) {
        return jdbc.queryForObject("SELECT eval_round FROM evaluation_runs WHERE id = ?",
                Integer.class, runId);
    }

    protected String attemptStatus(String attemptId) {
        return jdbc.queryForObject("SELECT status FROM run_attempts WHERE id = ?",
                String.class, attemptId);
    }

    /** 一个 Run 的全部尝试状态，按尝试序号升序。 */
    protected List<String> attemptStatuses(String runId) {
        return jdbc.queryForList("SELECT status FROM run_attempts WHERE run_id = ?"
                + " ORDER BY attempt_no", String.class, runId);
    }

    /** 该 Run 某一轮写下的结论条数。 */
    protected long resultCount(String runId, int evalRound) {
        return count("SELECT COUNT(*) FROM evaluation_results WHERE run_id = ? AND eval_round = ?",
                runId, evalRound);
    }

    /** 该 Run 全部轮次的结论条数。 */
    protected long resultCount(String runId) {
        return count("SELECT COUNT(*) FROM evaluation_results WHERE run_id = ?", runId);
    }

    protected JsonNode json(String text) {
        try {
            return objectMapper.readTree(text);
        } catch (Exception ex) {
            throw new AssertionError("测试内的 JSON 不合法: " + text, ex);
        }
    }

    protected static String idem(String prefix) {
        return "it-" + prefix + "-" + Ulid.newId();
    }

    protected static String workerId(String role) {
        return "it-" + role + "-" + Ulid.newId().substring(18);
    }
}
