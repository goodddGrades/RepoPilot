package com.repopilot.modules.evaluation.mapper;

import com.repopilot.modules.evaluation.entity.EvaluationResult;
import org.apache.ibatis.annotations.Insert;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Param;
import org.apache.ibatis.annotations.Select;

import java.util.List;
import java.util.Optional;

/**
 * {@code evaluation_results} 的基础读写。
 *
 * <p>V3 之后定位键是 {@code (run_id, evaluation_plan_item_id, eval_round)}：
 * 不再有 {@code job_id}。轮次参与定位，是为了让「重评只重新打分、历史轮次不被覆盖」
 * 这件事落在唯一键上，而不是靠应用层记得先删旧行。
 *
 * <p>只开放本模块需要的最小集合，避免长成"什么都能做"的通用 DAO。
 */
@Mapper
public interface EvaluationResultMapper {

    @Insert("""
            INSERT INTO evaluation_results (id, run_id, evaluation_plan_item_id, eval_round, evaluation_plan_version_id, run_attempt_id, verdict, score, reason, evidence_json, result_json, generated_by, created_at)
            VALUES (#{id,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{runId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{evaluationPlanItemId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{evalRound},
                   #{evaluationPlanVersionId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{runAttemptId,typeHandler=com.repopilot.common.id.UlidTypeHandler},
                   #{verdict},
                   #{score},
                   #{reason},
                   #{evidenceJson},
                   #{resultJson},
                   #{generatedBy},
                   #{createdAt})
            """)
    int insert(EvaluationResult entity);

    @Select("""
            SELECT id,
                   run_id,
                   evaluation_plan_item_id,
                   eval_round,
                   evaluation_plan_version_id,
                   run_attempt_id,
                   verdict,
                   score,
                   reason,
                   evidence_json,
                   result_json,
                   generated_by,
                   created_at
              FROM evaluation_results
              WHERE id = #{id}
            """)
    Optional<EvaluationResult> findById(@Param("id") String id);

    /** 一个 Run 在指定轮次下的全部结论（重评后历史轮次仍在，故必须带轮次）。 */
    @Select("""
            SELECT id,
                   run_id,
                   evaluation_plan_item_id,
                   eval_round,
                   evaluation_plan_version_id,
                   run_attempt_id,
                   verdict,
                   score,
                   reason,
                   evidence_json,
                   result_json,
                   generated_by,
                   created_at
              FROM evaluation_results
             WHERE run_id = #{runId}
               AND eval_round = #{evalRound}
            """)
    List<EvaluationResult> findByRunAndRound(@Param("runId") String runId,
                                            @Param("evalRound") int evalRound);

    /**
     * 批量读多个 Run 的某一轮结论，用于报告一次取一屏。
     *
     * <p>不做"每个 Run 查一次"：一屏 200 个 Run 就是 200 次往返，
     * 而按 run_id 的复合索引可以一次取完。
     */
    @Select("""
            <script>
            SELECT id,
                   run_id,
                   evaluation_plan_item_id,
                   eval_round,
                   evaluation_plan_version_id,
                   run_attempt_id,
                   verdict,
                   score,
                   reason,
                   evidence_json,
                   result_json,
                   generated_by,
                   created_at
              FROM evaluation_results
             WHERE run_id IN
               <foreach collection="runIds" item="id" open="(" separator="," close=")">#{id}</foreach>
               AND eval_round = #{evalRound}
            </script>
            """)
    List<EvaluationResult> findByRunIdsAndRound(@Param("runIds") List<String> runIds,
                                                @Param("evalRound") int evalRound);

    /** 某个 Run 的全部轮次结论（报告页"切回旧轮"用）。 */
    @Select("""
            SELECT id,
                   run_id,
                   evaluation_plan_item_id,
                   eval_round,
                   evaluation_plan_version_id,
                   run_attempt_id,
                   verdict,
                   score,
                   reason,
                   evidence_json,
                   result_json,
                   generated_by,
                   created_at
              FROM evaluation_results
             WHERE run_id = #{runId}
             ORDER BY eval_round ASC, evaluation_plan_item_id ASC
            """)
    List<EvaluationResult> findByRun(@Param("runId") String runId);

    /** 该 Run 已经出现过结论的轮次，升序。用于报告轮次选择器。 */
    @Select("""
            SELECT DISTINCT eval_round
              FROM evaluation_results
             WHERE run_id = #{runId}
             ORDER BY eval_round ASC
            """)
    List<Integer> listRoundsOfRun(@Param("runId") String runId);

    /** 该实验里出现过的全部评测轮次，升序。报告按轮次切换的入口。 */
    @Select("""
            SELECT DISTINCT er.eval_round
              FROM evaluation_results er
              JOIN evaluation_runs r ON r.id = er.run_id
             WHERE r.experiment_id = #{experimentId}
             ORDER BY er.eval_round ASC
            """)
    List<Integer> listRoundsOfExperiment(@Param("experimentId") String experimentId);
}
