package com.repopilot.modules.evaluation.service;

import com.repopilot.common.state.Verdict;
import com.repopilot.modules.evaluation.entity.EvaluationResult;
import com.repopilot.modules.evaluation.mapper.EvaluationResultMapper;
import org.springframework.stereotype.Service;

import java.util.List;

/**
 * 评测模块对外的只读门面（TASK-009 新增，V3 调整定位键）。
 *
 * <p>为什么不让标注模块直接用 {@code EvaluationResultMapper}：模块之间只能通过
 * 应用层服务协作，禁止跨模块访问他人 Mapper。这层门面把"某个 Run 的某个方案项
 * 自动判了什么"收敛成方法，避免下游把 SQL 与表结构一起复制出去。
 *
 * <p>全部只读：人工标注<b>永不</b>回写评测结果，因此这里没有任何 update。
 */
@Service
public class EvaluationVerdictQueryService {

    private final EvaluationResultMapper resultMapper;

    public EvaluationVerdictQueryService(EvaluationResultMapper resultMapper) {
        this.resultMapper = resultMapper;
    }

    /**
     * 指定方案项在指定轮次的自动结论；未产出结论时返回 {@code null}
     * （不是 FAIL，也不是空字符串）。
     */
    public Verdict verdictOf(String runId, String planItemId, int evalRound) {
        if (runId == null || runId.isBlank() || planItemId == null || planItemId.isBlank()) {
            return null;
        }
        return resultMapper.findByRunAndRound(runId, evalRound).stream()
                .filter(r -> planItemId.equals(r.getEvaluationPlanItemId()))
                .map(EvaluationResult::getVerdict)
                .findFirst()
                .orElse(null);
    }

    /**
     * 某个 Run 在指定轮次的汇总自动结论，取最严重的一个。
     *
     * <p>多个算子时任一 FAIL 即 FAIL；否则有 INDETERMINATE 即 INDETERMINATE；
     * 再否则取第一个结论。之所以要"最严重"：派单与人工复核关心的是有没有问题，
     * 用最后一个或第一个都可能把 FAIL 盖掉。
     */
    public Verdict dominantVerdictOfRun(String runId, int evalRound) {
        List<EvaluationResult> results = resultMapper.findByRunAndRound(runId, evalRound);
        if (results.isEmpty()) {
            return null;
        }
        boolean hasFail = results.stream().anyMatch(r -> r.getVerdict() == Verdict.FAIL);
        if (hasFail) {
            return Verdict.FAIL;
        }
        boolean hasIndeterminate =
                results.stream().anyMatch(r -> r.getVerdict() == Verdict.INDETERMINATE);
        if (hasIndeterminate) {
            return Verdict.INDETERMINATE;
        }
        return results.get(0).getVerdict();
    }

    /**
     * 该 Run 的"最新有结论的轮次"。
     *
     * <p>标注任务在创建时就把轮次固定下来：复核的是当时看到的那一轮。
     * 若之后又发生重评，任务仍指向旧轮，不会出现"复核结论突然对应到另一批数据"。
     */
    public int latestRoundOfRun(String runId, int fallback) {
        List<Integer> rounds = resultMapper.listRoundsOfRun(runId);
        return rounds.isEmpty() ? fallback : rounds.get(rounds.size() - 1);
    }
}
