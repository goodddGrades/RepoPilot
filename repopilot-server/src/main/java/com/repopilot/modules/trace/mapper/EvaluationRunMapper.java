package com.repopilot.modules.trace.mapper;

import com.fasterxml.jackson.databind.JsonNode;
import com.repopilot.common.state.RunStatus;
import com.repopilot.common.state.TaskOutcome;
import com.repopilot.modules.trace.dto.RunListRow;
import com.repopilot.modules.trace.entity.EvaluationRun;
import org.apache.ibatis.annotations.Insert;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Param;
import org.apache.ibatis.annotations.Select;
import org.apache.ibatis.annotations.Update;

import java.time.Instant;
import java.util.List;
import java.util.Optional;

/**
 * {@code evaluation_runs} 的基础读写。
 *
 * <p>只开放本任务需要的最小集合：插入与按主键读取。批量写入、条件查询与状态变更
 * 由后续 TASK 按各自用例添加，避免提前长成"什么都能做"的通用 DAO。
 * 插入语句显式列出列，生成列（如批次表的 INITIAL 标记列）不参与写入。
 */
@Mapper
public interface EvaluationRunMapper {

    @Insert("""
            INSERT INTO evaluation_runs (id, experiment_id, experiment_target_id, dataset_case_id, evaluation_plan_version_id, eval_round, repeat_index, import_batch_id, mode, status, task_outcome, source_system, source_record_id, source_record_hash, trace_id, external_trace_ref, output_json, output_artifact_id, usage_json, observation_metadata_json, attempt_count, active_attempt_id, accepted_attempt_id, next_retry_at, sealed_at, started_at, finished_at, created_at, updated_at)
            VALUES (#{id,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{experimentId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{experimentTargetId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{datasetCaseId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{evaluationPlanVersionId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{evalRound},
                   #{repeatIndex},
                   #{importBatchId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{mode},
                   #{status},
                   #{taskOutcome},
                   #{sourceSystem},
                   #{sourceRecordId},
                   #{sourceRecordHash},
                   #{traceId},
                   #{externalTraceRef},
                   #{outputJson},
                   #{outputArtifactId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{usageJson},
                   #{observationMetadataJson},
                   #{attemptCount},
                   #{activeAttemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{acceptedAttemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{nextRetryAt},
                   #{sealedAt},
                   #{startedAt},
                   #{finishedAt},
                   #{createdAt},
                   #{updatedAt})
            """)
    int insert(EvaluationRun entity);

    @Select("""
            SELECT id,
                   experiment_id,
                   experiment_target_id,
                   dataset_case_id,
                   evaluation_plan_version_id,
                   eval_round,
                   repeat_index,
                   import_batch_id,
                   mode,
                   status,
                   task_outcome,
                   source_system,
                   source_record_id,
                   source_record_hash,
                   trace_id,
                   external_trace_ref,
                   output_json,
                   output_artifact_id,
                   usage_json,
                   observation_metadata_json,
                   attempt_count,
                   active_attempt_id,
                   accepted_attempt_id,
                   next_retry_at,
                   sealed_at,
                   started_at,
                   finished_at,
                   created_at,
                   updated_at
              FROM evaluation_runs
              WHERE id = #{id}
            """)
    Optional<EvaluationRun> findById(@Param("id") String id);

    // ---- TASK-004：槽位生成、领取、封口、取消与聚合 ----

    /**
     * 批量插入 Run 槽位。
     *
     * <p>上限 10000 行，单条多值 INSERT 会超过 MySQL 的 65535 占位符上限，
     * 因此由调用方按 500 行分片（与 TASK-003 的数据集样本写入同一个口径）。
     */
    @Insert("""
            <script>
            INSERT INTO evaluation_runs (id, experiment_id, experiment_target_id, dataset_case_id, evaluation_plan_version_id, eval_round, repeat_index, import_batch_id, mode, status, task_outcome, source_system, source_record_id, source_record_hash, trace_id, external_trace_ref, output_json, output_artifact_id, usage_json, observation_metadata_json, attempt_count, active_attempt_id, accepted_attempt_id, next_retry_at, sealed_at, started_at, finished_at, created_at, updated_at)
            VALUES
            <foreach collection="runs" item="r" separator=",">
            (#{r.id,typeHandler=com.repopilot.common.id.UlidTypeHandler},
             #{r.experimentId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
             #{r.experimentTargetId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
             #{r.datasetCaseId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
             #{r.evaluationPlanVersionId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
             #{r.evalRound},
             #{r.repeatIndex},
             #{r.importBatchId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
             #{r.mode},
             #{r.status},
             #{r.taskOutcome},
             #{r.sourceSystem},
             #{r.sourceRecordId},
             #{r.sourceRecordHash},
             #{r.traceId},
             #{r.externalTraceRef},
             #{r.outputJson},
             #{r.outputArtifactId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
             #{r.usageJson},
             #{r.observationMetadataJson},
             #{r.attemptCount},
             #{r.activeAttemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
             #{r.acceptedAttemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
             #{r.nextRetryAt},
             #{r.sealedAt},
             #{r.startedAt},
             #{r.finishedAt},
             #{r.createdAt},
             #{r.updatedAt})
            </foreach>
            </script>
            """)
    int batchInsert(@Param("runs") List<EvaluationRun> runs);

    /**
     * 加锁读取单个 Run。
     *
     * <p><b>列清单必须与 {@link #findById} 一致</b>：调用方拿到这行之后要写
     * {@code evaluation_results}，而结果行的 {@code evaluation_plan_version_id}
     * 就是从这里取的。少选一列的表现不是异常，而是"方案版本是 null"→
     * 后续以"Run 冻结的评测方案没有任何方案项: null"的形式炸在几百行之外，
     * 排查成本极高。
     */
    @Select("""
            SELECT id,
                   experiment_id,
                   experiment_target_id,
                   dataset_case_id,
                   evaluation_plan_version_id,
                   eval_round,
                   repeat_index,
                   import_batch_id,
                   mode,
                   status,
                   task_outcome,
                   source_system,
                   source_record_id,
                   source_record_hash,
                   trace_id,
                   external_trace_ref,
                   output_json,
                   output_artifact_id,
                   usage_json,
                   observation_metadata_json,
                   attempt_count,
                   active_attempt_id,
                   accepted_attempt_id,
                   next_retry_at,
                   sealed_at,
                   started_at,
                   finished_at,
                   created_at,
                   updated_at
              FROM evaluation_runs
             WHERE id = #{id}
               FOR UPDATE
            """)
    Optional<EvaluationRun> findByIdForUpdate(@Param("id") String id);

    /**
     * 领取候选（**不加锁**）。
     *
     * <p>为什么领取拆成"先取候选、再逐条加锁"：带 {@code ORDER BY ... LIMIT} 的
     * {@code SELECT ... FOR UPDATE} 会先把扫描到的行全部锁住再排序取前 N 条
     * （filesort 阶段就要加锁），于是一个 Worker 会把自己不返回的行也锁上，
     * 并发的其他 Worker 用 {@code SKIP LOCKED} 就全部跳过、领不到任何任务。
     * 候选查询只负责缩小范围，真正的抢占与条件重校验在 {@link #lockClaimCandidate} 里完成。
     *
     * <p><b>为什么要 {@code LEFT JOIN agent_versions}：</b>离线实验的目标是"历史上的某个对象"，
     * {@code experiment_targets.agent_version_id} 本来就可以为空（{@code V3} 建表即允许）。
     * V3 把评测并入执行任务后领取要按 Runner 类型过滤，若这里仍用内连接，
     * 离线 Run 会被整行丢弃——表现是库里明明是 {@code EVALUATING}，Worker 却永远领不到。
     *
     * <p><b>为什么能力条件写成 {@code sealed_at IS NOT NULL OR ...}：</b>
     * 能力只约束"得真的跑一次 Agent"这件事。已封口的 Run（离线导入、重评）
     * 只要跑算子，跑的是哪个 Runner 无关紧要，硬套 {@code RUN:*} 只会让
     * 一个纯粹的评测机被迫声明它并不使用的执行能力。
     */
    @Select("""
            <script>
            SELECT r.id
              FROM evaluation_runs r
              JOIN experiments e ON e.id = r.experiment_id
              JOIN experiment_targets t ON t.id = r.experiment_target_id
              LEFT JOIN agent_versions av ON av.id = t.agent_version_id
             WHERE e.status IN ('QUEUED', 'RUNNING')
               AND r.active_attempt_id IS NULL
               AND (r.status = 'QUEUED'
                    OR (r.status = 'EVALUATING')
                    OR (r.status = 'RUNNING' AND r.next_retry_at IS NOT NULL AND r.next_retry_at &lt;= #{now}))
               AND (r.sealed_at IS NOT NULL OR av.runner_type IN
               <foreach collection="runnerTypes" item="rt" open="(" separator="," close=")">#{rt}</foreach>)
             ORDER BY r.created_at ASC, r.id ASC
             LIMIT #{limit}
            </script>
            """)
    List<String> listClaimCandidates(@Param("runnerTypes") List<String> runnerTypes,
                                     @Param("now") Instant now,
                                     @Param("limit") int limit);

    /**
     * 对单个候选加锁并**重新校验**全部领取条件。
     *
     * <p>这是领取的唯一权威判定：{@code FOR UPDATE OF r SKIP LOCKED} 保证同一 Run 只会被一个
     * Worker 抢到；条件里重新带上实验状态，因此"候选查询之后实验被取消"不会继续发出任务。
     * 被其他 Worker 抢先锁住时返回空集合，由调用方试下一个候选。
     */
    @Select("""
            <script>
            SELECT r.id
              FROM evaluation_runs r
              JOIN experiments e ON e.id = r.experiment_id
              JOIN experiment_targets t ON t.id = r.experiment_target_id
              LEFT JOIN agent_versions av ON av.id = t.agent_version_id
             WHERE r.id = #{id}
               AND e.status IN ('QUEUED', 'RUNNING')
               AND r.active_attempt_id IS NULL
               AND (r.status = 'QUEUED'
                    OR (r.status = 'EVALUATING')
                    OR (r.status = 'RUNNING' AND r.next_retry_at IS NOT NULL AND r.next_retry_at &lt;= #{now}))
               AND (r.sealed_at IS NOT NULL OR av.runner_type IN
               <foreach collection="runnerTypes" item="rt" open="(" separator="," close=")">#{rt}</foreach>)
               FOR UPDATE OF r SKIP LOCKED
            </script>
            """)
    Optional<String> lockClaimCandidate(@Param("id") String id,
                                        @Param("runnerTypes") List<String> runnerTypes,
                                        @Param("now") Instant now);

    /** PENDING → QUEUED：提交事务后即便进程崩溃，重启后的扫描也能继续推进。 */
    @Update("""
            UPDATE evaluation_runs r
              JOIN experiments e ON e.id = r.experiment_id
               SET r.status = 'QUEUED',
                   r.updated_at = #{updatedAt}
             WHERE r.status = 'PENDING'
               AND r.mode = 'ONLINE'
               AND e.status IN ('QUEUED', 'RUNNING')
            """)
    int promotePending(@Param("updatedAt") Instant updatedAt);

    /** 可重试的 Run 到点后重新可领取（保持 RUNNING，只清空 next_retry_at 前的可见性）。 */
    @Update("""
            UPDATE evaluation_runs r
              JOIN experiments e ON e.id = r.experiment_id
               SET r.status = 'QUEUED',
                   r.next_retry_at = NULL,
                   r.updated_at = #{updatedAt}
             WHERE r.status = 'RUNNING'
               AND r.active_attempt_id IS NULL
               AND r.next_retry_at IS NOT NULL
               AND r.next_retry_at <= #{now}
               AND e.status IN ('QUEUED', 'RUNNING')
            """)
    int promoteRetries(@Param("now") Instant now, @Param("updatedAt") Instant updatedAt);

    /**
     * 状态推进为 RUNNING 并挂上 active Attempt。
     *
     * <p>{@code WHERE status IN ('QUEUED','RUNNING') AND active_attempt_id IS NULL} 是 fencing 的一半：
     * 若另一领取者已挂上 Attempt，这里影响行数为 0，调用方回滚整个事务。
     */
    @Update("""
            UPDATE evaluation_runs
               SET status = 'RUNNING',
                   active_attempt_id = #{attemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   attempt_count = #{attemptCount},
                   next_retry_at = NULL,
                   started_at = COALESCE(started_at, #{startedAt}),
                   updated_at = #{updatedAt}
             WHERE id = #{id}
               AND status IN ('QUEUED', 'RUNNING', 'EVALUATING')
               AND active_attempt_id IS NULL
            """)
    int markRunning(@Param("id") String id,
                    @Param("attemptId") String attemptId,
                    @Param("attemptCount") int attemptCount,
                    @Param("startedAt") Instant startedAt,
                    @Param("updatedAt") Instant updatedAt);

    /**
     * 按 ID 抢占（V2 重构 Step 1）：**一条 UPDATE 承担全部领取条件**。
     *
     * <p>与 {@link #lockClaimCandidate} 的条件逐条对应，并额外加了一条
     * {@code attempt_count < maxAttempts}：V1 把"重试预算"只放在失败侧
     * （{@code WorkService.fail} 里判 {@code attempt_no < maxAttemptsPerRun} 才安排重试），
     * 抢占侧不再复核。这在正常流程下等价，但它是**唯一能兜住"重试调度写错"的地方**——
     * 一旦失败侧算错、或有人手工把 {@code next_retry_at} 改到未来再改回来，
     * 没有这条条件就会无限重试下去。放在 WHERE 里成本为零，所以放进来。
     *
     * <p>与 {@link #lockClaimCandidate} 的区别只是<b>不再先扫候选再逐行加锁</b>——
     * 调用方拿着消息里的 runId 直接来抢，影响行数 1 就是赢、0 就是输，
     * 输的一方由调用方回滚整个事务。
     *
     * <p>为什么去掉 {@code FOR UPDATE SKIP LOCKED}：两方并发更新同一主键行时，
     * 后者会等行锁，拿到锁后 InnoDB 重新读取最新版本，发现
     * {@code active_attempt_id} 已被挂上，于是影响 0 行。条件更新本身就是互斥，
     * 不需要额外的悲观锁，也不需要"候选窗口"。
     */
    @Update("""
            <script>
            UPDATE evaluation_runs r
              JOIN experiments e        ON e.id = r.experiment_id
              JOIN experiment_targets t ON t.id = r.experiment_target_id
              LEFT JOIN agent_versions av ON av.id = t.agent_version_id
               SET r.status = 'RUNNING',
                   r.active_attempt_id = #{attemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   r.attempt_count = #{attemptCount},
                   r.next_retry_at = NULL,
                   r.started_at = COALESCE(r.started_at, #{startedAt}),
                   r.updated_at = #{updatedAt}
             WHERE r.id = #{id}
               AND e.status IN ('QUEUED', 'RUNNING')
               AND r.active_attempt_id IS NULL
               AND r.attempt_count &lt; #{maxAttempts}
               AND (r.status = 'QUEUED'
                    OR (r.status = 'EVALUATING')
                    OR (r.status = 'RUNNING' AND r.next_retry_at IS NOT NULL AND r.next_retry_at &lt;= #{now}))
               AND (r.sealed_at IS NOT NULL OR av.runner_type IN
               <foreach collection="runnerTypes" item="rt" open="(" separator="," close=")">#{rt}</foreach>)
            </script>
            """)
    int claimById(@Param("id") String id,
                  @Param("attemptId") String attemptId,
                  @Param("attemptCount") int attemptCount,
                  @Param("maxAttempts") int maxAttempts,
                  @Param("runnerTypes") List<String> runnerTypes,
                  @Param("now") Instant now,
                  @Param("startedAt") Instant startedAt,
                  @Param("updatedAt") Instant updatedAt);

    /**
     * 巡逻重投的候选：**可执行但长时间没人领**的 Run。
     *
     * <p>{@code updated_at < staleBefore} 是节流阀：每重投一次就把 {@code updated_at}
     * 推到当前（见 {@link #touch}），于是同一个任务最多每 N 秒被重投一次，
     * 不会形成"投递—抢不到—立刻再投"的空转。
     */
    @Select("""
            SELECT r.id
              FROM evaluation_runs r
              JOIN experiments e ON e.id = r.experiment_id
             WHERE e.status IN ('QUEUED', 'RUNNING')
               AND r.active_attempt_id IS NULL
               AND (r.status = 'QUEUED'
                    OR r.status = 'EVALUATING'
                    OR (r.status = 'RUNNING' AND r.next_retry_at IS NOT NULL AND r.next_retry_at <= #{now}))
               AND r.updated_at < #{staleBefore}
             ORDER BY r.updated_at ASC
             LIMIT #{limit}
            """)
    List<String> listRedispatchCandidates(@Param("now") Instant now,
                                          @Param("staleBefore") Instant staleBefore,
                                          @Param("limit") int limit);

    /** 重投节流：只碰仍无人认领的行，避免把正在跑的任务的 updated_at 改成"刚更新"。 */
    @Update("""
            UPDATE evaluation_runs
               SET updated_at = #{now}
             WHERE id = #{id}
               AND active_attempt_id IS NULL
               AND status IN ('QUEUED', 'RUNNING', 'EVALUATING')
            """)
    int touch(@Param("id") String id, @Param("now") Instant now);

    /**
     * 单个 Run 的 PENDING → QUEUED 推进（按 ID）。
     *
     * <p>为什么按 ID 抢占需要它：提交事务提交后、后台推进器下一轮扫描之前，
     * {@code run.ready} 消息可能已经到达并开始抢占。此时 Run 还是 PENDING，
     * 条件更新影响 0 行，任务要等一个巡逻窗口才会被重投——首条消息等于白跑。
     * 抢占侧发现"唯一的问题是还没推进"时先推进再抢，把这条竞态消掉，
     * 而不是靠调小巡逻窗口去掩盖。
     */
    @Update("""
            UPDATE evaluation_runs r
              JOIN experiments e ON e.id = r.experiment_id
               SET r.status = 'QUEUED',
                   r.updated_at = #{updatedAt}
             WHERE r.id = #{id}
               AND r.status = 'PENDING'
               AND r.mode = 'ONLINE'
               AND e.status IN ('QUEUED', 'RUNNING')
            """)
    int promotePendingById(@Param("id") String id, @Param("updatedAt") Instant updatedAt);

    /**
     * 成功封口：Run 转 EVALUATING，锁定 accepted Attempt 并清空 active Attempt。
     *
     * <p>条件里带 {@code active_attempt_id = 本次 Attempt}：被回收器接管后旧 Worker 的完成回调
     * 影响行数为 0，不会把别人的结果写成自己的。
     */
    @Update("""
            UPDATE evaluation_runs
               SET status = 'EVALUATING',
                   task_outcome = #{taskOutcome},
                   output_json = #{outputJson},
                   output_artifact_id = #{outputArtifactId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   usage_json = #{usageJson},
                   observation_metadata_json = #{observationMetadataJson},
                   accepted_attempt_id = #{attemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   active_attempt_id = NULL,
                   next_retry_at = NULL,
                   sealed_at = #{now},
                   finished_at = #{now},
                   updated_at = #{now}
             WHERE id = #{id}
               AND status = 'RUNNING'
               AND active_attempt_id = #{attemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler}
            """)
    int sealSuccess(@Param("id") String id,
                    @Param("attemptId") String attemptId,
                    @Param("taskOutcome") TaskOutcome taskOutcome,
                    @Param("outputJson") JsonNode outputJson,
                    @Param("outputArtifactId") String outputArtifactId,
                    @Param("usageJson") JsonNode usageJson,
                    @Param("observationMetadataJson") JsonNode observationMetadataJson,
                    @Param("now") Instant now);

    /** 失败终态。条件同样要求 active Attempt 匹配。 */
    @Update("""
            UPDATE evaluation_runs
               SET status = #{status},
                   active_attempt_id = NULL,
                   next_retry_at = NULL,
                   finished_at = #{now},
                   updated_at = #{now}
             WHERE id = #{id}
               AND status IN ('RUNNING', 'QUEUED')
               AND active_attempt_id = #{attemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler}
            """)
    int markTerminal(@Param("id") String id,
                     @Param("attemptId") String attemptId,
                     @Param("status") RunStatus status,
                     @Param("now") Instant now);

    /** 可重试失败：Run 保持 RUNNING，清空 active Attempt 并写下次可领取时间。 */
    @Update("""
            UPDATE evaluation_runs
               SET active_attempt_id = NULL,
                   next_retry_at = #{nextRetryAt},
                   updated_at = #{now}
             WHERE id = #{id}
               AND status = 'RUNNING'
               AND active_attempt_id = #{attemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler}
            """)
    int releaseForRetry(@Param("id") String id,
                        @Param("attemptId") String attemptId,
                        @Param("nextRetryAt") Instant nextRetryAt,
                        @Param("now") Instant now);

    @Update("""
            UPDATE evaluation_runs
               SET status = 'CANCELLED',
                   active_attempt_id = NULL,
                   next_retry_at = NULL,
                   finished_at = #{now},
                   updated_at = #{now}
             WHERE experiment_id = #{experimentId}
               AND status IN ('PENDING', 'QUEUED', 'RUNNING', 'EVALUATING')
            """)
    int cancelNonTerminalByExperiment(@Param("experimentId") String experimentId,
                                      @Param("now") Instant now);

    @Select("""
            SELECT COUNT(*)
              FROM evaluation_runs
             WHERE experiment_id = #{experimentId}
               AND status IN ('PENDING', 'QUEUED', 'RUNNING', 'EVALUATING')
            """)
    long countNonTerminal(@Param("experimentId") String experimentId);

    @Select("""
            SELECT COUNT(*)
              FROM evaluation_runs
             WHERE experiment_id = #{experimentId}
               AND status = 'COMPLETED'
            """)
    long countCompleted(@Param("experimentId") String experimentId);

    @Select("""
            SELECT COUNT(*)
              FROM evaluation_runs
             WHERE experiment_id = #{experimentId}
            """)
    long countByExperiment(@Param("experimentId") String experimentId);

    @Select("""
            <script>
            SELECT r.id,
                   r.experiment_id,
                   r.experiment_target_id,
                   c.case_key,
                   t.target_key,
                   r.dataset_case_id,
                   r.repeat_index,
                   r.mode,
                   r.status,
                   r.task_outcome,
                   r.attempt_count,
                   r.accepted_attempt_id,
                   r.sealed_at,
                   r.started_at,
                   r.finished_at,
                   r.created_at
              FROM evaluation_runs r
              JOIN dataset_cases c ON c.id = r.dataset_case_id
              JOIN experiment_targets t ON t.id = r.experiment_target_id
             WHERE r.experiment_id = #{experimentId}
            <if test="targetId != null"> AND r.experiment_target_id = #{targetId} </if>
            <if test="caseKey != null"> AND c.case_key = #{caseKey} </if>
            <if test="status != null"> AND r.status = #{status} </if>
            <if test="taskOutcome != null"> AND r.task_outcome = #{taskOutcome} </if>
             ORDER BY r.created_at ASC, r.id ASC
             LIMIT #{limit} OFFSET #{offset}
            </script>
            """)
    List<com.repopilot.modules.trace.dto.RunListRow> search(@Param("experimentId") String experimentId,
                                                            @Param("targetId") String targetId,
                                                            @Param("caseKey") String caseKey,
                                                            @Param("status") RunStatus status,
                                                            @Param("taskOutcome") TaskOutcome taskOutcome,
                                                            @Param("limit") int limit,
                                                            @Param("offset") int offset);

    @Select("""
            <script>
            SELECT COUNT(*)
              FROM evaluation_runs r
              JOIN dataset_cases c ON c.id = r.dataset_case_id
             WHERE r.experiment_id = #{experimentId}
            <if test="targetId != null"> AND r.experiment_target_id = #{targetId} </if>
            <if test="caseKey != null"> AND c.case_key = #{caseKey} </if>
            <if test="status != null"> AND r.status = #{status} </if>
            <if test="taskOutcome != null"> AND r.task_outcome = #{taskOutcome} </if>
            </script>
            """)
    long count(@Param("experimentId") String experimentId,
               @Param("targetId") String targetId,
               @Param("caseKey") String caseKey,
               @Param("status") RunStatus status,
               @Param("taskOutcome") TaskOutcome taskOutcome);

    // ---- TASK-005：离线导入的幂等查找与离线启动 ----

    /**
     * 同一来源身份的历史 Run。
     *
     * <p>身份是 {@code (experiment, target, sourceSystem, sourceRecordId)}，由数据库唯一键兜底。
     * 再导入同一条记录时用它判断"同正文复用"还是"异正文冲突"。
     */
    @Select("""
            SELECT id,
                   experiment_id,
                   experiment_target_id,
                   dataset_case_id,
                   repeat_index,
                   import_batch_id,
                   mode,
                   status,
                   task_outcome,
                   source_system,
                   source_record_id,
                   source_record_hash,
                   trace_id,
                   external_trace_ref,
                   output_json,
                   output_artifact_id,
                   usage_json,
                   observation_metadata_json,
                   attempt_count,
                   active_attempt_id,
                   accepted_attempt_id,
                   next_retry_at,
                   sealed_at,
                   started_at,
                   finished_at,
                   created_at,
                   updated_at
              FROM evaluation_runs
             WHERE experiment_id = #{experimentId}
               AND experiment_target_id = #{targetId}
               AND source_system = #{sourceSystem}
               AND source_record_id = #{sourceRecordId}
            """)
    Optional<EvaluationRun> findBySourceIdentity(@Param("experimentId") String experimentId,
                                                 @Param("targetId") String targetId,
                                                 @Param("sourceSystem") String sourceSystem,
                                                 @Param("sourceRecordId") String sourceRecordId);

    /** 槽位占用者：同一 Target 下 (case, repeat) 只允许一条 Run。 */
    @Select("""
            SELECT id,
                   experiment_id,
                   experiment_target_id,
                   dataset_case_id,
                   repeat_index,
                   import_batch_id,
                   mode,
                   status,
                   task_outcome,
                   source_system,
                   source_record_id,
                   source_record_hash,
                   trace_id,
                   external_trace_ref,
                   output_json,
                   output_artifact_id,
                   usage_json,
                   observation_metadata_json,
                   attempt_count,
                   active_attempt_id,
                   accepted_attempt_id,
                   next_retry_at,
                   sealed_at,
                   started_at,
                   finished_at,
                   created_at,
                   updated_at
              FROM evaluation_runs
             WHERE experiment_target_id = #{targetId}
               AND dataset_case_id = #{caseId}
               AND repeat_index = #{repeatIndex}
            """)
    Optional<EvaluationRun> findBySlot(@Param("targetId") String targetId,
                                       @Param("caseId") String caseId,
                                       @Param("repeatIndex") int repeatIndex);

    /** 实验内全部离线 Run（按创建顺序），启动时冻结批次清单。 */
    @Select("""
            SELECT id,
                   experiment_id,
                   experiment_target_id,
                   dataset_case_id,
                   repeat_index,
                   import_batch_id,
                   mode,
                   status,
                   task_outcome,
                   source_system,
                   source_record_id,
                   source_record_hash,
                   trace_id,
                   external_trace_ref,
                   output_json,
                   output_artifact_id,
                   usage_json,
                   observation_metadata_json,
                   attempt_count,
                   active_attempt_id,
                   accepted_attempt_id,
                   next_retry_at,
                   sealed_at,
                   started_at,
                   finished_at,
                   created_at,
                   updated_at
              FROM evaluation_runs
             WHERE experiment_id = #{experimentId}
             ORDER BY created_at ASC, id ASC
            """)
    List<EvaluationRun> listByExperiment(@Param("experimentId") String experimentId);

    /**
     * 离线 Run 进入评测：PENDING→EVALUATING，并把实验当前方案版本写成它的快照。
     *
     * <p>为什么在同一条 UPDATE 里绑方案版本：离线 Run 在导入时还不知道要用哪版方案
     * （导入的是执行结果，不是评测配置）。如果分开写，中间会存在"已是待评测态但方案为空"
     * 的行，被巡逻投出去后 Worker 拿不到方案项，只能报技术错误。
     *
     * <p>条件更新带旧状态：并发启动或已被取消时影响行数为 0，调用方据此回滚整个事务，
     * 不留下"实验已 QUEUED、Run 仍在 PENDING"的半截状态。
     */
    @Update("""
            UPDATE evaluation_runs
               SET status = 'EVALUATING',
                   evaluation_plan_version_id = #{planVersionId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   updated_at = #{updatedAt}
             WHERE id = #{id}
               AND status = 'PENDING'
               AND mode = 'OFFLINE'
            """)
    int markEvaluating(@Param("id") String id,
                       @Param("planVersionId") String planVersionId,
                       @Param("updatedAt") Instant updatedAt);

    /**
     * 开始一轮重评：{@code COMPLETED → EVALUATING}，轮次 +1。
     *
     * <p><b>为什么状态回到 EVALUATING 而不是新状态</b>：EVALUATING 在 V3 的语义就是
     * "已封口、待（或正在）评测"。离线首次评测用它，重评也用它，抢占侧只需一条条件
     * 就能同时覆盖两种来源；再加一个 REEVALUATING 只会让状态机多一条永远走不到的分支。
     *
     * <p>{@code eval_round + 1} 与状态迁移在同一条 UPDATE 里，因此不存在"轮次加了但状态没变"
     * 或反之的中间态。{@code status='COMPLETED'} 是幂等闸门：重复触发影响 0 行，
     * 不会把同一轮重评排两次。
     *
     * <p>方案版本允许在这里被换掉：重评最常见的用途就是"方案升级后按新口径重算"。
     * 换掉之后，新的结论会落在新轮次上，旧轮次仍指向它当时用的方案，两者互不覆盖。
     */
    @Update("""
            UPDATE evaluation_runs
               SET status = 'EVALUATING',
                   eval_round = eval_round + 1,
                   evaluation_plan_version_id = #{planVersionId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   next_retry_at = NULL,
                   updated_at = #{now}
             WHERE id = #{id}
               AND status = 'COMPLETED'
               AND sealed_at IS NOT NULL
            """)
    int startReevaluation(@Param("id") String id,
                          @Param("planVersionId") String planVersionId,
                          @Param("now") Instant now);

    // ---- TASK-010：报告聚合用的只读投影 ----

    /**
     * 某实验全部 Run 的报告投影（不分页）。
     *
     * <p>报告要按 Target 分组、按 {@code (datasetCaseId, repeatIndex)} 配对，并统计
     * 最终观察成本，因此必须一次拿到全部行——分页聚合会得到"只统计了前 N 页"的
     * 分母，那种数字比没有更糟。
     *
     * <p>范围是「实验下全部 Run」而不是「某批次的 Run」：槽位覆盖率的分母是
     * {@code expectedRunCount}，而批次登记表只登记了被送去评测的那些 Run。
     * 离线导入后未评测的槽位正是要靠这个差异体现出来的。
     */
    @Select("""
            SELECT r.id,
                   r.experiment_id,
                   r.experiment_target_id,
                   c.case_key,
                   t.target_key,
                   r.dataset_case_id,
                   r.repeat_index,
                   r.mode,
                   r.status,
                   r.task_outcome,
                   r.attempt_count,
                   r.accepted_attempt_id,
                   r.usage_json,
                   r.started_at,
                   r.finished_at
              FROM evaluation_runs r
              JOIN dataset_cases c ON c.id = r.dataset_case_id
              JOIN experiment_targets t ON t.id = r.experiment_target_id
             WHERE r.experiment_id = #{experimentId}
             ORDER BY t.target_key ASC, c.case_key ASC, r.repeat_index ASC, r.id ASC
            """)
    List<com.repopilot.modules.trace.dto.ReportRunRow> listReportRows(
            @Param("experimentId") String experimentId);

    /**
     * 评测收口：Run 的 required Job 全部 COMPLETED 时 EVALUATING→COMPLETED。
     *
     * <p>条件里带旧状态，重复收口影响 0 行；已取消的 Run 不会被改成完成。
     * {@code finished_at} 只在为空时写：在线 Run 封口时已经写过执行完成时间，
     * 那是"执行结束"的事实，不被评测收口覆盖。
     */
    @Update("""
            UPDATE evaluation_runs
               SET status = 'COMPLETED',
                   finished_at = COALESCE(finished_at, #{now}),
                   updated_at = #{now}
             WHERE id = #{id}
               AND status = 'EVALUATING'
            """)
    int markEvaluated(@Param("id") String id, @Param("now") Instant now);

    /** 评测收口：required Job 技术失败时 EVALUATING→FAILED。 */
    @Update("""
            UPDATE evaluation_runs
               SET status = 'FAILED',
                   finished_at = COALESCE(finished_at, #{now}),
                   updated_at = #{now}
             WHERE id = #{id}
               AND status = 'EVALUATING'
            """)
    int markEvaluationFailed(@Param("id") String id, @Param("now") Instant now);

    /**
     * 纯评测任务收口：RUNNING → COMPLETED。
     *
     * <p>用于离线首次评测与重评：它们的 Run 在领取时被 {@code claimById} 置成 RUNNING，
     * {@code active_attempt_id} 仍指向本次尝试，所以条件里带上它做 fencing——
     * 被回收器接管后旧 Worker 的迟到提交影响 0 行，不会把别人的结果写成自己的。
     *
     * <p>{@code finished_at} 用 COALESCE 保护：离线导入的 Run 在被评测之前就已经有
     * "数据入库"的时间，那是既成事实，不该被一次重评改写。
     */
    @Update("""
            UPDATE evaluation_runs
               SET status = 'COMPLETED',
                   active_attempt_id = NULL,
                   next_retry_at = NULL,
                   finished_at = COALESCE(finished_at, #{now}),
                   updated_at = #{now}
             WHERE id = #{id}
               AND active_attempt_id = #{attemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler}
               AND status = 'RUNNING'
            """)
    int markEvaluatedFromRunning(@Param("id") String id,
                                 @Param("attemptId") String attemptId,
                                 @Param("now") Instant now);

    /**
     * 重评失败：把 Run 收回 COMPLETED，保留历史轮次。
     *
     * <p>条件允许 RUNNING 与 EVALUATING 两种来源：回收器路径看到的是 RUNNING，
     * 失败回调路径在收口失败时可能已经推进到 EVALUATING。
     */
    @Update("""
            UPDATE evaluation_runs
               SET status = 'COMPLETED',
                   active_attempt_id = NULL,
                   next_retry_at = NULL,
                   updated_at = #{now}
             WHERE id = #{id}
               AND status IN ('RUNNING', 'EVALUATING')
            """)
    int restoreCompleted(@Param("id") String id, @Param("now") Instant now);
}
