package com.repopilot.it;

import com.repopilot.common.id.Ulid;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.dao.DataAccessException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.transaction.annotation.Transactional;

import java.sql.SQLException;
import java.sql.Timestamp;
import java.time.Instant;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/**
 * 数据库约束验收：每一条"应该被拒绝"的场景都真的被 MySQL 拒绝。
 *
 * <p>断言的是 MySQL 错误码而不是异常类型：
 * <ul>
 *   <li>1062 duplicate entry —— 唯一键/主键；</li>
 *   <li>3819 check constraint violated —— CHECK。</li>
 * </ul>
 * 只断言"抛异常"是不够的：语法错误也会抛异常，但那是测试写错而不是约束生效。
 *
 * <p><b>V2 Step 4 删掉了 1451 / 1452 那一组</b>：V8 迁移把 V1~V7 建的 47 条物理外键
 * 全部删除，MySQL 不会再返回这两个错误码，留着这些用例只会得到
 * "预期抛异常、实际插入成功"的假失败。它们原本守的三类不变式没有消失，只是换了守卫：
 * 父实体必须存在 → 写入入口的显式校验（{@code RESOURCE_NOT_FOUND}）；
 * 子记录必须属于同一实验 → Service 层归属校验（"Run 不属于该实验"）；
 * 父行被引用时不能删 → 没有删除 Run 的入口，这条路径不存在。
 *
 * <p><b>V3 删掉了原批次/Job 相关的 6 条</b>：{@code evaluation_batches} 与
 * {@code evaluation_jobs} 已被 V10 迁移删除，它们守的是"批次不能有父批次"、
 * "批次不能自引用"、"初始批次唯一"、"同批次不重复登记 Run"、
 * "同批次同方案项只能一个 Job"这些<b>批次模型内部</b>的结构规则。
 * 批次模型整体不存在了，这些规则没有"同一件事"的替代者，删除是正确的。
 * 它们守的<b>业务</b>不变式换了守卫方式，逐条对应如下：
 * <table border="1">
 *   <caption>被删用例的替代覆盖</caption>
 *   <tr><th>原用例</th><th>现在由谁守</th></tr>
 *   <tr><td>initialBatchMustNotHaveParent / batchMustNotBeItsOwnParent</td>
 *       <td>概念消失：V3 用 {@code evaluation_runs.eval_round} 表示"第几轮"，
 *           没有父子关系可自引用；`evalRoundMustBePositive` 守住轮次的另一端</td></tr>
 *   <tr><td>secondInitialBatchInSameExperimentShouldBeRejected</td>
 *       <td>换成 Run 的唯一槽位：{@code (experiment_target_id, dataset_case_id, repeat_index)}，
 *           见 {@code duplicateRunForSameSlotShouldBeRejected}</td></tr>
 *   <tr><td>reevaluationBatchInSameExperimentShouldBeAllowed</td>
 *       <td>{@code sameRunInSecondEvaluationRoundShouldBeAllowedButDuplicateSlotIsNot}</td></tr>
 *   <tr><td>registeringSameRunTwiceInBatchShouldBeRejected /
 *           sameRunInSecondBatchShouldBeAllowedButDuplicateJobInSameBatchIsNot /
 *           secondFinalResultForSameJobShouldBeRejected</td>
 *       <td>换成结论的定位键唯一：{@code (run_id, evaluation_plan_item_id, eval_round)}</td></tr>
 *   <tr><td>unknownStatusShouldBeRejected</td>
 *       <td>状态枚举的 CHECK 没有消失，只是从批次挪到 Run 上，
 *           见 {@code unknownRunStatusShouldBeRejected}</td></tr>
 * </table>
 *
 * <p>唯一键与 CHECK 仍然留在数据库里——它们的开销远小于外键的锁成本，
 * 而且防的是"两个并发请求撞同一行"这种应用层很难无锁判定的问题。
 */
@Transactional
class ConstraintIT extends AbstractDatabaseIT {

    private static final int DUPLICATE_ENTRY = 1062;
    private static final int CHECK_VIOLATED = 3819;

    @Autowired
    private JdbcTemplate jdbc;

    private Fixtures fixtures;
    private Fixtures.Graph graph;

    @BeforeEach
    void setUp() {
        fixtures = new Fixtures(jdbc);
        graph = fixtures.seed();
    }

    @Test
    void duplicateRunForSameSlotShouldBeRejected() {
        // 同一个 (target, case, repeatIndex) 只能有一个 Run：这是"一题一任务"的数据库底线。
        // 重复造 Run 会让同一道题出现两份执行结果，报告无法判断哪份有效。
        assertSqlState(DUPLICATE_ENTRY, () ->
                fixtures.run(graph.experimentId(), graph.targetId(), graph.caseId(),
                        graph.planVersionId(), "ONLINE", 1));
    }

    @Test
    void sameRunInSecondEvaluationRoundShouldBeAllowedButDuplicateSlotIsNot() {
        // 第 1 轮落库
        String first = fixtures.evaluationResult(graph.runId(), graph.planItemId(),
                graph.planVersionId(), 1, "PASS", "0.9", "RULE");
        assertThat(first).isNotBlank();

        // 同一个槽位再来一条 → 唯一键拒绝。它挡的是"同一轮写了两份结论"，
        // 这正是旧模型里 "第二个最终结果" 那条不变式的新形状。
        assertSqlState(DUPLICATE_ENTRY, () ->
                fixtures.evaluationResult(graph.runId(), graph.planItemId(),
                        graph.planVersionId(), 1, "FAIL", "0.1", "RULE"));

        // 换一轮则允许：重评保留历史，两轮并存
        String second = fixtures.evaluationResult(graph.runId(), graph.planItemId(),
                graph.planVersionId(), 2, "FAIL", "0.1", "RULE");
        assertThat(second).isNotEqualTo(first);
        assertThat(jdbc.queryForObject(
                "SELECT COUNT(*) FROM evaluation_results WHERE run_id = ?", Integer.class, graph.runId()))
                .isEqualTo(2);
    }

    @Test
    void duplicateAttemptNumberShouldBeRejected() {
        fixtures.runAttempt(graph.runId(), Ulid.newId(), 2);

        assertSqlState(DUPLICATE_ENTRY, () -> fixtures.runAttempt(graph.runId(), Ulid.newId(), 2));
    }

    @Test
    void scoreOutOfRangeShouldBeRejected() {
        assertSqlState(CHECK_VIOLATED, () ->
                fixtures.evaluationResult(graph.runId(), graph.planItemId(), graph.planVersionId(), 1,
                        "PASS", "1.5", "RULE"));
    }

    @Test
    void unknownVerdictShouldBeRejected() {
        // 枚举列不接受"拍脑袋的新值"：报告与门禁都按这四个值分支，
        // 多一个未定义值会让它们静默走 else 分支
        assertSqlState(CHECK_VIOLATED, () ->
                fixtures.evaluationResult(graph.runId(), graph.planItemId(), graph.planVersionId(), 1,
                        "MAYBE", "0.5", "RULE"));
    }

    @Test
    void unknownGeneratedByShouldBeRejected() {
        assertSqlState(CHECK_VIOLATED, () ->
                fixtures.evaluationResult(graph.runId(), graph.planItemId(), graph.planVersionId(), 1,
                        "PASS", "0.5", "AGENT"));
    }

    @Test
    void evalRoundMustBePositive() {
        // 轮次从 1 开始。0 会让"取最大轮次"的实现把第 1 轮当成第 0 轮的重复
        assertSqlState(CHECK_VIOLATED, () ->
                fixtures.evaluationResult(graph.runId(), graph.planItemId(), graph.planVersionId(), 0,
                        "PASS", "0.5", "RULE"));
    }

    @Test
    void unknownRunStatusShouldBeRejected() {
        assertSqlState(CHECK_VIOLATED, () -> jdbc.update(
                "UPDATE evaluation_runs SET status = 'DONE' WHERE id = ?", graph.runId()));
    }

    @Test
    void outputAndArtifactShouldNotCoexist() {
        // 输出只有一个权威来源：内联 JSON 或 Artifact。两者同时存在时报告不知道该读哪个，
        // 而且两份内容可能不一致
        assertSqlState(CHECK_VIOLATED, () -> jdbc.update(
                "UPDATE evaluation_runs SET output_json = '{\"answer\":\"42\"}',"
                        + " output_artifact_id = ? WHERE id = ?", Ulid.newId(), graph.runId()));
    }

    @Test
    void duplicateTraceEventIdShouldBeRejected() {
        String eventId = Ulid.newId();
        Timestamp now = Timestamp.from(Instant.now());
        String insert = "INSERT INTO trace_events (id, event_id, run_id, event_hash, event_type,"
                + " occurred_at, payload_json, created_at) VALUES (?,?,?,?,?,?,?,?)";
        jdbc.update(insert, Ulid.newId(), eventId, graph.runId(), "0".repeat(64), "MESSAGE", now, "{}", now);

        assertSqlState(DUPLICATE_ENTRY, () ->
                jdbc.update(insert, Ulid.newId(), eventId, graph.runId(), "0".repeat(64), "MESSAGE", now, "{}", now));
    }

    private void assertSqlState(int expectedCode, Runnable action) {
        assertThatThrownBy(action::run).isInstanceOf(DataAccessException.class)
                .satisfies(ex -> assertThat(sqlErrorCode(ex)).isEqualTo(expectedCode));
    }

    private int sqlErrorCode(Throwable throwable) {
        Throwable current = throwable;
        while (current != null) {
            if (current instanceof SQLException sqlException) {
                return sqlException.getErrorCode();
            }
            current = current.getCause();
        }
        throw new AssertionError("异常链中没有 SQLException", throwable);
    }
}
