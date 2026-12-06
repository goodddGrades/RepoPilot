package com.repopilot.modules.evaluation.service;

import com.repopilot.common.state.RunStatus;
import com.repopilot.common.state.Verdict;
import com.repopilot.modules.evaluation.entity.EvaluationResult;
import com.repopilot.modules.evaluation.mapper.EvaluationResultMapper;
import org.springframework.stereotype.Service;

import java.util.List;

/**
 * 评测模块面向报告的只读门面（V3 重写）。
 *
 * <p>报告模块不建自己的 Mapper，也不跨模块访问本模块的表——它需要
 * "这个实验里每个 Run 的每个方案项判了什么"这一个问题，就收敛成这里的方法。
 *
 * <p>与 V2 的区别只有定位键：不再有批次，改为 {@code (run, 方案项, 轮次)}。
 * 报告的"选哪一批"变成了"选哪一轮"——轮次是 Run 自己的维度，不再需要跨实验的批次对象。
 *
 * <p>全部只读。报告不产生也不修改任何评测数据。
 */
@Service
public class EvaluationReportQueryService {

    private final EvaluationResultMapper resultMapper;

    public EvaluationReportQueryService(EvaluationResultMapper resultMapper) {
        this.resultMapper = resultMapper;
    }

    /** 多个 Run 在指定轮次下的全部结论。 */
    public List<EvaluationResult> resultsOfRuns(List<String> runIds, int evalRound) {
        if (runIds == null || runIds.isEmpty()) {
            return List.of();
        }
        return resultMapper.findByRunIdsAndRound(runIds, evalRound);
    }

    /** 某 Run 的全部轮次结论（"切回旧轮"用）。 */
    public List<EvaluationResult> resultsOfRunAllRounds(String runId) {
        return resultMapper.findByRun(runId);
    }

    /** 该实验出现过的评测轮次，升序；用于报告的轮次选择器。 */
    public List<Integer> roundsOfExperiment(String experimentId) {
        return resultMapper.listRoundsOfExperiment(experimentId);
    }

    /** 该 Run 的轮次清单。 */
    public List<Integer> roundsOfRun(String runId) {
        return resultMapper.listRoundsOfRun(runId);
    }

    /**
     * 供报告判断"这个方案项是不是技术失败"。
     *
     * <p>技术失败（平台没交付结论）与质量失败（交付了结论且结论为否）必须分开计数：
     * 前者是平台没交付证据，后者是交付了证据且证据为否。混在一起会让"算子通过率"
     * 把平台故障算成被测对象的问题。
     *
     * <p>V3 的判据只剩两个输入：Run 的终态与该方案项的结论。Run 走到了
     * FAILED/TIMED_OUT 且这一项没有结论，就是技术失败；Run 正常 COMPLETED
     * 却没有结论，说明是可选方案项被跳过（{@code required=false}），不算技术失败。
     */
    public boolean isTechnicalFailure(RunStatus runStatus, Verdict verdict) {
        if (verdict != null) {
            return false;
        }
        return runStatus == RunStatus.FAILED || runStatus == RunStatus.TIMED_OUT;
    }
}
