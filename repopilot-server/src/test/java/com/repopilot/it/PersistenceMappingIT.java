package com.repopilot.it;

import com.fasterxml.jackson.databind.JsonNode;
import com.repopilot.common.id.Ulid;
import com.repopilot.common.state.GeneratedBy;
import com.repopilot.common.state.Verdict;
import com.repopilot.modules.agent.entity.Agent;
import com.repopilot.modules.agent.mapper.AgentMapper;
import com.repopilot.modules.dataset.entity.DatasetCase;
import com.repopilot.modules.dataset.mapper.DatasetCaseMapper;
import com.repopilot.modules.evaluation.entity.EvaluationResult;
import com.repopilot.modules.evaluation.mapper.EvaluationResultMapper;
import com.repopilot.modules.trace.entity.EvaluationRun;
import com.repopilot.modules.trace.mapper.EvaluationRunMapper;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.transaction.annotation.Transactional;

import java.math.BigDecimal;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.List;
import java.util.Optional;
import java.util.TimeZone;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/**
 * 持久化映射验收：JSON、UTC、ULID、枚举、轮次定位键。
 *
 * <p>只测"写进去能原样读回来"是不够的：时间还要验证落库值确实是 UTC，
 * 枚举要验证取到的是枚举而不是字符串，轮次要验证 {@code (run, 方案项, 轮次)}
 * 这个复合定位键真的能把两轮分开读。
 *
 * <p><b>V3 起本类不再覆盖批次与 Job 的映射</b>：{@code EvaluationBatch} /
 * {@code EvaluationBatchRun} / {@code EvaluationJob} 实体已随表删除。
 * 它们原本守的三类事实都还在，但落点变了：
 * <table border="1">
 *   <caption>被删用例的替代覆盖</caption>
 *   <tr><th>原用例</th><th>现在由谁守</th></tr>
 *   <tr><td>compositePrimaryKeyShouldBeReadableByBothColumns（batch_runs 复合主键）</td>
 *       <td>{@code resultsShouldBeLocatableByRunItemAndRound} —— 结论的复合定位键</td></tr>
 *   <tr><td>generatedInitialColumnShouldBeDerivedByDatabase（批次生成列）</td>
 *       <td>删除：生成列只存在于批次表；V3 没有"派生列"这类映射，
 *           替代风险（数据库算出来的值读不回来）由 {@code instantShouldBeStoredAsUtc}
 *           这类"库值 ↔ 实体"往返断言共同覆盖</td></tr>
 *   <tr><td>statusColumnsShouldMapToEnums（批次枚举）</td>
 *       <td>{@code resultColumnsShouldMapToEnums} —— 结论的 verdict / generatedBy 枚举</td></tr>
 * </table>
 */
@Transactional
class PersistenceMappingIT extends AbstractDatabaseIT {

    @Autowired
    private AgentMapper agentMapper;

    @Autowired
    private DatasetCaseMapper datasetCaseMapper;

    @Autowired
    private EvaluationRunMapper evaluationRunMapper;

    @Autowired
    private EvaluationResultMapper evaluationResultMapper;

    @Autowired
    private JdbcTemplate jdbc;

    @Test
    void ulidPrimaryKeyShouldRoundTrip() {
        String id = Ulid.newId();
        agentMapper.insert(agent(id, "CODE-" + id.substring(18)));

        Optional<Agent> found = agentMapper.findById(id);

        assertThat(found).isPresent();
        assertThat(found.get().getId()).isEqualTo(id);
        assertThat(id).hasSize(26).matches("[0-9A-HJKMNP-TV-Z]{26}");
    }

    @Test
    void malformedUlidShouldBeRejectedBeforeHittingDatabase() {
        // 断言按 code 限定，而不是 COUNT(*) 全表：其它用例（AgentApiIT）会提交真实数据，
        // 全表计数会把"别人写了数据"误判成"这次非法插入落库了"。
        String code = "CODE-" + Ulid.newId();
        Agent agent = agent("not-a-ulid", code);

        assertThatThrownBy(() -> agentMapper.insert(agent))
                .hasStackTraceContaining("非法的 ULID");
        assertThat(jdbc.queryForObject("SELECT COUNT(*) FROM agents WHERE code = ?", Integer.class, code))
                .isZero();
    }

    @Test
    void nestedJsonShouldRoundTripWithoutLoss() {
        Fixtures fixtures = new Fixtures(jdbc);
        String datasetId = fixtures.dataset("json-" + Ulid.newId().substring(20));
        String versionId = fixtures.datasetVersion(datasetId, 1, "DRAFT");

        DatasetCase entity = new DatasetCase();
        entity.setId(Ulid.newId());
        entity.setDatasetVersionId(versionId);
        entity.setCaseKey("case-json");
        entity.setTaskType("CODING");
        entity.setInputJson(json("""
                {"prompt":"修复空指针","context":{"files":["a.java","b.java"],"tags":null},"retries":[1,2,3]}
                """));
        entity.setExpectedJson(json("{\"patch\":\"diff\"}"));
        entity.setCreatedAt(Instant.now());
        entity.setUpdatedAt(Instant.now());
        datasetCaseMapper.insert(entity);

        DatasetCase loaded = datasetCaseMapper.findById(entity.getId()).orElseThrow();
        assertThat(loaded.getInputJson()).isEqualTo(entity.getInputJson());
        assertThat(loaded.getInputJson().get("context").get("files")).hasSize(2);
        assertThat(loaded.getInputJson().get("context").get("tags").isNull()).isTrue();
        assertThat(loaded.getInputJson().get("prompt").asText()).isEqualTo("修复空指针");
        assertThat(loaded.getExpectedJson()).isEqualTo(entity.getExpectedJson());
    }

    @Test
    void instantShouldBeStoredAsUtcEvenWhenJvmTimeZoneIsNotUtc() {
        TimeZone original = TimeZone.getDefault();
        try {
            TimeZone.setDefault(TimeZone.getTimeZone("Asia/Shanghai"));
            Fixtures fixtures = new Fixtures(jdbc);
            Fixtures.Graph graph = fixtures.seed();

            Instant moment = Instant.parse("2026-01-02T03:04:05.678Z");
            jdbc.update("UPDATE evaluation_runs SET created_at = ?, updated_at = ? WHERE id = ?",
                    Timestamp.from(moment), Timestamp.from(moment), graph.runId());

            // 落库值本身必须是 UTC：JVM 时区是 +08，若驱动按本地时区编码，
            // 这里会读到 11:04:05
            String stored = jdbc.queryForObject(
                    "SELECT DATE_FORMAT(created_at, '%Y-%m-%d %H:%i:%s.%f') FROM evaluation_runs"
                            + " WHERE id = ?", String.class, graph.runId());
            assertThat(stored).startsWith("2026-01-02 03:04:05.678");

            assertThat(evaluationRunMapper.findById(graph.runId()).orElseThrow().getCreatedAt())
                    .isEqualTo(moment);
        } finally {
            TimeZone.setDefault(original);
        }
    }

    @Test
    void runColumnsShouldMapBackToEnums() {
        Fixtures fixtures = new Fixtures(jdbc);
        Fixtures.Graph graph = fixtures.seed();

        EvaluationRun run = evaluationRunMapper.findById(graph.runId()).orElseThrow();

        assertThat(run.getMode().name()).isEqualTo("ONLINE");
        assertThat(run.getTaskOutcome().name()).isEqualTo("UNKNOWN");
        assertThat(run.getObservationMetadataJson().isObject()).isTrue();
        assertThat(run.getDatasetCaseId()).isEqualTo(graph.caseId());
        // V9/V10 新增的两列：Run 自带方案版本快照与轮次，是"一题一任务"的定位基础
        assertThat(run.getEvaluationPlanVersionId()).isEqualTo(graph.planVersionId());
        assertThat(run.getEvalRound()).isEqualTo(1);
    }

    @Test
    void resultsShouldBeLocatableByRunItemAndRound() {
        Fixtures fixtures = new Fixtures(jdbc);
        Fixtures.Graph graph = fixtures.seed();
        String resultId = fixtures.evaluationResult(graph.runId(), graph.planItemId(),
                graph.planVersionId(), 1, "PASS", "0.75", "RULE");
        String nextRoundId = fixtures.evaluationResult(graph.runId(), graph.planItemId(),
                graph.planVersionId(), 2, "FAIL", "0.25", "RULE");

        // 同一 (run, 方案项) 的两轮结论必须能分别取到——这是重评"历史不被覆盖"的读侧保证
        List<EvaluationResult> round1 = evaluationResultMapper.findByRunAndRound(graph.runId(), 1);
        List<EvaluationResult> round2 = evaluationResultMapper.findByRunAndRound(graph.runId(), 2);
        assertThat(round1).extracting(EvaluationResult::getId).containsExactly(resultId);
        assertThat(round2).extracting(EvaluationResult::getId).containsExactly(nextRoundId);
        assertThat(evaluationResultMapper.findByRunAndRound(graph.runId(), 3)).isEmpty();

        assertThat(evaluationResultMapper.listRoundsOfRun(graph.runId())).containsExactly(1, 2);
        assertThat(evaluationResultMapper.findByRunIdsAndRound(List.of(graph.runId()), 2))
                .extracting(EvaluationResult::getId).containsExactly(nextRoundId);
        assertThat(evaluationResultMapper.findByRun(graph.runId())).hasSize(2);
    }

    @Test
    void resultColumnsShouldMapToEnums() {
        Fixtures fixtures = new Fixtures(jdbc);
        Fixtures.Graph graph = fixtures.seed();
        String resultId = fixtures.evaluationResult(graph.runId(), graph.planItemId(),
                graph.planVersionId(), 1, "NOT_APPLICABLE", null, "TEST");

        EvaluationResult loaded = evaluationResultMapper.findById(resultId).orElseThrow();
        assertThat(loaded.getVerdict()).isEqualTo(Verdict.NOT_APPLICABLE);
        assertThat(loaded.getGeneratedBy()).isEqualTo(GeneratedBy.TEST);
        // NULL 分数必须读回 null，而不是被 JSON 映射悄悄变成 0：
        // 0 会被汇总成"答错了"，null 才是"不适用"
        assertThat(loaded.getScore()).isNull();
        assertThat(loaded.getResultJson().isObject()).isTrue();
    }

    @Test
    void scoreShouldKeepFiveDecimals() {
        Fixtures fixtures = new Fixtures(jdbc);
        Fixtures.Graph graph = fixtures.seed();
        String resultId = fixtures.evaluationResult(graph.runId(), graph.planItemId(),
                graph.planVersionId(), 1, "PASS", "0.12345", "RULE");

        assertThat(evaluationResultMapper.findById(resultId).orElseThrow().getScore())
                .isEqualByComparingTo(new BigDecimal("0.12345"));
    }

    private Agent agent(String id, String code) {
        Instant now = Instant.now();
        Agent agent = new Agent();
        agent.setId(id);
        agent.setCode(code);
        agent.setName("测试 Agent");
        agent.setAgentType("MOCK");
        agent.setStatus(com.repopilot.common.state.LifecycleStatus.ACTIVE);
        agent.setCreatedAt(now);
        agent.setUpdatedAt(now);
        return agent;
    }

    private JsonNode json(String raw) {
        try {
            return new com.fasterxml.jackson.databind.ObjectMapper().readTree(raw);
        } catch (Exception ex) {
            throw new IllegalStateException(ex);
        }
    }
}
