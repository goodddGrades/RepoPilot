package com.repopilot.it;

import com.repopilot.common.id.Ulid;
import org.springframework.jdbc.core.JdbcTemplate;

import java.sql.Timestamp;
import java.time.Instant;

/**
 * 集成测试夹具：用原生 SQL 造出最小可用的实验图。
 *
 * <p>刻意不使用 Mapper：如果夹具本身依赖被测的持久化代码，Mapper 写错时夹具也会一起错，
 * 测试就失去意义。原生 SQL 只依赖真实表结构，能独立地证明约束行为。
 *
 * <p><b>V3 之后夹具里没有"批次"与"评测 Job"</b>：那两张表连同它们的派生逻辑一起消失，
 * 一题一任务意味着一个 Run 就是 One and Only 的调度单元。需要"同一 Run 第二个结论"时，
 * 造的是 {@code evaluation_results} 里 {@code eval_round = 2} 的行，
 * 而不是一个指向新批次的 Job。
 */
public final class Fixtures {

    /** 一次实验图涉及的主键，供各个断言按需引用。 */
    public record Graph(String agentId, String agentVersionId, String datasetId, String datasetVersionId,
                        String caseId, String evaluatorId, String planId, String planVersionId,
                        String planItemId, String experimentId, String targetId, String runId,
                        String attemptId) {
    }

    private final JdbcTemplate jdbc;
    private final Timestamp now = Timestamp.from(Instant.now());

    public Fixtures(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    private void insert(String sql, Object... args) {
        jdbc.update(sql, args);
    }

    public String agent(String code) {
        String id = Ulid.newId();
        insert("INSERT INTO agents (id, code, name, agent_type, status, created_at, updated_at)"
                + " VALUES (?,?,?,?,?,?,?)", id, code, "测试 Agent", "MOCK", "ACTIVE", now, now);
        return id;
    }

    public String agentVersion(String agentId, int version) {
        String id = Ulid.newId();
        insert("INSERT INTO agent_versions (id, agent_id, version, runner_type, config_json, config_hash,"
                        + " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                id, agentId, version, "MOCK", "{}", "0".repeat(64), "PUBLISHED", now, now);
        return id;
    }

    public String dataset(String code) {
        String id = Ulid.newId();
        insert("INSERT INTO datasets (id, code, name, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                id, code, "测试数据集", "ACTIVE", now, now);
        return id;
    }

    public String datasetVersion(String datasetId, int version, String status) {
        String id = Ulid.newId();
        insert("INSERT INTO dataset_versions (id, dataset_id, version, status, created_at, updated_at)"
                + " VALUES (?,?,?,?,?,?)", id, datasetId, version, status, now, now);
        return id;
    }

    public String datasetCase(String datasetVersionId, String caseKey) {
        String id = Ulid.newId();
        insert("INSERT INTO dataset_cases (id, dataset_version_id, case_key, task_type, input_json,"
                        + " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                id, datasetVersionId, caseKey, "CODING", "{\"prompt\":\"修复空指针\"}", now, now);
        return id;
    }

    public String evaluator(String key, int version) {
        String id = Ulid.newId();
        insert("INSERT INTO evaluator_definitions (id, evaluator_key, version, display_name, evaluator_type,"
                        + " implementation_ref, input_schema_json, output_schema_json, status,"
                        + " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                id, key, version, "测试算子", "RULE", "rule://noop", "{}", "{}", "PUBLISHED", now, now);
        return id;
    }

    public String plan(String code) {
        String id = Ulid.newId();
        insert("INSERT INTO evaluation_plans (id, code, name, created_at, updated_at) VALUES (?,?,?,?,?)",
                id, code, "测试方案", now, now);
        return id;
    }

    public String planVersion(String planId, int version) {
        String id = Ulid.newId();
        insert("INSERT INTO evaluation_plan_versions (id, plan_id, version, status, config_json,"
                        + " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                id, planId, version, "PUBLISHED", "{}", now, now);
        return id;
    }

    public String planItem(String planVersionId, String evaluatorId, int order) {
        String id = Ulid.newId();
        insert("INSERT INTO evaluation_plan_items (id, plan_version_id, evaluator_definition_id,"
                        + " execution_order, required, config_json, created_at, updated_at)"
                        + " VALUES (?,?,?,?,?,?,?,?)",
                id, planVersionId, evaluatorId, order, true, "{}", now, now);
        return id;
    }

    public String experiment(String name, String mode, String datasetVersionId, String planVersionId) {
        String id = Ulid.newId();
        insert("INSERT INTO experiments (id, name, mode, dataset_version_id, evaluation_plan_version_id,"
                        + " status, config_json, expected_run_count, created_at, updated_at)"
                        + " VALUES (?,?,?,?,?,?,?,?,?,?)",
                id, name, mode, datasetVersionId, planVersionId, "RUNNING", "{}", 1L, now, now);
        return id;
    }

    public String target(String experimentId, String targetKey, String agentVersionId, int repeatCount) {
        String id = Ulid.newId();
        insert("INSERT INTO experiment_targets (id, experiment_id, target_key, display_name,"
                        + " agent_version_id, repeat_count, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                id, experimentId, targetKey, "测试目标", agentVersionId, repeatCount, now, now);
        return id;
    }

    /**
     * 一个 Run。
     *
     * <p>{@code evaluation_plan_version_id} 与 {@code eval_round} 在 V10 之后都是 NOT NULL：
     * 前者是"这个 Run 按哪版方案评"的快照，后者是"第几轮"。
     * 方案版本从这里读而不是从实验读，是为了让检查约束的用例能造出
     * "Run 的方案版本与实验当前版本不同"这种重评后的真实形态。
     */
    public String run(String experimentId, String targetId, String caseId, String planVersionId,
                      String mode, int repeatIndex) {
        String id = Ulid.newId();
        insert("INSERT INTO evaluation_runs (id, experiment_id, experiment_target_id, dataset_case_id,"
                        + " evaluation_plan_version_id, eval_round, repeat_index, mode, status, task_outcome,"
                        + " observation_metadata_json, attempt_count, created_at, updated_at)"
                        + " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                id, experimentId, targetId, caseId, planVersionId, 1, repeatIndex, mode, "PENDING",
                "UNKNOWN", "{}", 0, now, now);
        return id;
    }

    public String runAttempt(String runId, String attemptId, int attemptNo) {
        insert("INSERT INTO run_attempts (id, run_id, attempt_no, worker_id, status, lease_token_hash,"
                        + " lease_until, deadline_at, started_at, created_at, updated_at)"
                        + " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                attemptId, runId, attemptNo, "worker-1", "RUNNING", "0".repeat(64),
                Timestamp.from(Instant.now().plusSeconds(60)),
                Timestamp.from(Instant.now().plusSeconds(120)), now, now, now);
        return attemptId;
    }

    /**
     * 一条评测结论。
     *
     * <p>定位键是 {@code (run_id, evaluation_plan_item_id, eval_round)}——V3 用它取代了
     * 旧的 {@code job_id} 唯一键。{@code eval_round} 传不同值就能造出"同一 Run 第 2 轮"，
     * 这正是重评在数据层的样子。
     */
    public String evaluationResult(String runId, String planItemId, String planVersionId, int evalRound,
                                   String verdict, String score, String generatedBy) {
        String id = Ulid.newId();
        insert("INSERT INTO evaluation_results (id, run_id, evaluation_plan_item_id, eval_round,"
                        + " evaluation_plan_version_id, verdict, score, result_json, generated_by, created_at)"
                        + " VALUES (?,?,?,?,?,?,?,?,?,?)",
                id, runId, planItemId, evalRound, planVersionId, verdict, score, "{}", generatedBy, now);
        return id;
    }

    /**
     * 最小在线实验图：一个 Agent/数据集/方案，一个 Run 及其 Attempt。
     */
    public Graph seed() {
        String agentId = agent("agent-" + Ulid.newId().substring(20));
        String agentVersionId = agentVersion(agentId, 1);
        String datasetId = dataset("ds-" + Ulid.newId().substring(20));
        String datasetVersionId = datasetVersion(datasetId, 1, "PUBLISHED");
        String caseId = datasetCase(datasetVersionId, "case-1");
        String evaluatorId = evaluator("rule.noop", 1);
        String planId = plan("plan-" + Ulid.newId().substring(20));
        String planVersionId = planVersion(planId, 1);
        String planItemId = planItem(planVersionId, evaluatorId, 1);
        String experimentId = experiment("exp-" + Ulid.newId().substring(20), "ONLINE",
                datasetVersionId, planVersionId);
        String targetId = target(experimentId, "target-a", agentVersionId, 1);
        String runId = run(experimentId, targetId, caseId, planVersionId, "ONLINE", 1);
        String attemptId = runAttempt(runId, Ulid.newId(), 1);
        return new Graph(agentId, agentVersionId, datasetId, datasetVersionId, caseId, evaluatorId,
                planId, planVersionId, planItemId, experimentId, targetId, runId, attemptId);
    }

    /** 同方案的第二个已发布版本，用于"同一 Run 用另一版方案重评必须另起一轮"。 */
    public String secondPlanVersion(String planId, int version) {
        return planVersion(planId, version);
    }
}
