package com.repopilot.modules.experiment.service;

import com.repopilot.common.api.PageQuery;
import com.repopilot.common.api.PageResponse;
import com.repopilot.common.exception.BusinessException;
import com.repopilot.common.state.RunStatus;
import com.repopilot.common.state.TaskOutcome;
import com.repopilot.modules.evaluation.entity.EvaluationResult;
import com.repopilot.modules.evaluation.mapper.EvaluationResultMapper;
import com.repopilot.modules.evaluation.service.EvaluationInputService;
import com.repopilot.modules.experiment.dto.WorkerDtos;
import com.repopilot.modules.trace.dto.RunDtos;
import com.repopilot.modules.trace.dto.RunListRow;
import com.repopilot.modules.trace.entity.EvaluationRun;
import com.repopilot.modules.trace.service.RunStore;
import org.springframework.stereotype.Service;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.TreeSet;

/**
 * Run 的读取视图。
 *
 * <p>只读，不改变任何执行状态。
 *
 * <p>V3 之后详情里不再有"批次 / Job 队列进度"：一个 Run 的评测结果就是
 * "每一轮、每个方案项判了什么"，按 {@code (run, 方案项, 轮次)} 直接读。
 * 这样"这个 Run 到底评完没有"可以回答成"最新一轮的必需项是否都有结论"，
 * 而不是去拼装几张表的状态。
 */
@Service
public class RunQueryService {

    private final RunStore runStore;
    private final ExperimentStatusService experimentStatus;
    private final EvaluationResultMapper resultMapper;
    private final EvaluationInputService evaluationInputService;

    public RunQueryService(RunStore runStore, ExperimentStatusService experimentStatus,
                           EvaluationResultMapper resultMapper,
                           EvaluationInputService evaluationInputService) {
        this.runStore = runStore;
        this.experimentStatus = experimentStatus;
        this.resultMapper = resultMapper;
        this.evaluationInputService = evaluationInputService;
    }

    public PageResponse<RunDtos.RunView> list(String experimentId, String targetId, String caseKey,
                                              String status, String taskOutcome,
                                              Integer page, Integer pageSize) {
        experimentStatus.require(experimentId);
        PageQuery query = PageQuery.of(page, pageSize);
        RunStatus parsedStatus = status == null || status.isBlank() ? null : parseRunStatus(status);
        TaskOutcome parsedOutcome = taskOutcome == null || taskOutcome.isBlank()
                ? null : parseTaskOutcome(taskOutcome);
        List<RunDtos.RunView> items = runStore
                .search(experimentId, targetId, caseKey, parsedStatus, parsedOutcome,
                        query.pageSize(), query.offset())
                .stream().map(RunDtos.RunView::from).toList();
        long total = runStore.count(experimentId, targetId, caseKey, parsedStatus, parsedOutcome);
        return PageResponse.of(items, query, total);
    }

    public RunDtos.RunDetail detail(String runId) {
        EvaluationRun run = runStore.requireRun(runId);
        RunListRow row = new RunListRow();
        row.id = run.getId();
        row.experimentId = run.getExperimentId();
        row.experimentTargetId = run.getExperimentTargetId();
        row.datasetCaseId = run.getDatasetCaseId();
        row.repeatIndex = run.getRepeatIndex();
        row.mode = run.getMode();
        row.status = run.getStatus();
        row.taskOutcome = run.getTaskOutcome();
        row.attemptCount = run.getAttemptCount();
        row.acceptedAttemptId = run.getAcceptedAttemptId();
        row.sealedAt = run.getSealedAt();
        row.startedAt = run.getStartedAt();
        row.finishedAt = run.getFinishedAt();
        row.createdAt = run.getCreatedAt();

        List<RunDtos.AttemptView> attempts = runStore.attempts(runId, 100, 0)
                .stream().map(RunDtos.AttemptView::from).toList();
        // 默认看 accepted Attempt；执行中则看当前 active Attempt（与 TASK-006 的默认读取口径一致）
        String eventAttemptId = run.getAcceptedAttemptId() != null
                ? run.getAcceptedAttemptId() : run.getActiveAttemptId();
        return new RunDtos.RunDetail(RunDtos.RunView.from(row),
                run.getSourceSystem(), run.getSourceRecordId(),
                run.getOutputJson(),
                run.getOutputArtifactId(), run.getUsageJson(), run.getObservationMetadataJson(),
                runStore.countEventsOfRun(runId, eventAttemptId),
                attempts, evaluationRounds(run));
    }

    /**
     * 按轮次组织评测结论。
     *
     * <p>每一轮列出<b>全部</b>方案项，而不是只列出"有结论的项"：缺项本身就是需要被看见的事实。
     * 有结论的项带 verdict，没有的保持 null——前端据此显示"未产出结论"，
     * 而不是把它算成 0 分或"未通过"。
     *
     * <p>若 Run 还在评测中（{@code EVALUATING} / 正在被领取执行的 {@code RUNNING}），
     * 而当前轮次还没有任何结论（例如重评刚触发、正在跑），也补一个空轮次，
     * 这样界面能显示"第 N 轮进行中"，而不是让用户以为重评没生效。
     *
     * <p><b>终态 Run 不补空轮次</b>：FAILED / TIMED_OUT / CANCELLED 的 Run 本来就没有结论，
     * 给它造一个空轮次会让详情页出现"第 1 轮（0 项）"，读起来像"评了但什么都没得出"，
     * 而事实是"根本没有评"。缺失要显示成缺失。
     */
    private List<RunDtos.EvaluationRoundView> evaluationRounds(EvaluationRun run) {
        List<EvaluationResult> results = resultMapper.findByRun(run.getId());
        Map<Integer, List<EvaluationResult>> byRound = new LinkedHashMap<>();
        for (EvaluationResult result : results) {
            int round = result.getEvalRound() == null ? 1 : result.getEvalRound();
            byRound.computeIfAbsent(round, ignored -> new ArrayList<>()).add(result);
        }
        int currentRound = run.getEvalRound() == null ? 1 : run.getEvalRound();
        boolean evaluationInFlight = run.getStatus() == RunStatus.EVALUATING
                || run.getStatus() == RunStatus.RUNNING;
        if (evaluationInFlight && !byRound.containsKey(currentRound)) {
            byRound.put(currentRound, List.of());
        }

        // 方案项元信息按方案版本缓存：同一 Run 的多轮通常共用一个版本，
        // 重评换过方案时才会有第二个。
        Map<String, List<WorkerDtos.PlanItemPayload>> planCache = new LinkedHashMap<>();
        List<RunDtos.EvaluationRoundView> rounds = new ArrayList<>();
        for (Integer round : new TreeSet<>(byRound.keySet())) {
            List<EvaluationResult> rows = byRound.get(round);
            String planVersionId = rows.isEmpty()
                    ? run.getEvaluationPlanVersionId()
                    : rows.get(0).getEvaluationPlanVersionId();
            List<WorkerDtos.PlanItemPayload> planItems = planCache.computeIfAbsent(planVersionId,
                    evaluationInputService::planItems);

            Map<String, EvaluationResult> byItem = new LinkedHashMap<>();
            for (EvaluationResult row : rows) {
                byItem.put(row.getEvaluationPlanItemId(), row);
            }
            List<RunDtos.EvaluationItemView> items = new ArrayList<>(planItems.size());
            for (WorkerDtos.PlanItemPayload item : planItems) {
                EvaluationResult row = byItem.get(item.planItemId());
                items.add(new RunDtos.EvaluationItemView(item.planItemId(),
                        item.evaluator().key(), item.evaluator().version(), item.evaluator().type(),
                        item.executionOrder(), item.required(),
                        row == null ? null : row.getVerdict(),
                        row == null ? null : row.getScore(),
                        row == null ? null : row.getReason(),
                        row == null ? null : row.getEvidenceJson(),
                        row == null ? null : row.getResultJson(),
                        row == null ? null : row.getGeneratedBy(),
                        row == null ? null : row.getCreatedAt()));
            }
            rounds.add(new RunDtos.EvaluationRoundView(round, planVersionId, items));
        }
        return rounds;
    }

    /** 某 Run 出现过的评测轮次，升序；用于报告的轮次选择器。 */
    public List<Integer> rounds(String runId) {
        runStore.requireRun(runId);
        return new LinkedHashSet<>(resultMapper.listRoundsOfRun(runId)).stream().toList();
    }

    public PageResponse<RunDtos.AttemptView> attempts(String runId, Integer page, Integer pageSize) {
        runStore.requireRun(runId);
        PageQuery query = PageQuery.of(page, pageSize);
        List<RunDtos.AttemptView> items = runStore.attempts(runId, query.pageSize(), query.offset())
                .stream().map(RunDtos.AttemptView::from).toList();
        return PageResponse.of(items, query, runStore.countAttempts(runId));
    }

    private static RunStatus parseRunStatus(String value) {
        try {
            return RunStatus.valueOf(value);
        } catch (IllegalArgumentException ex) {
            throw BusinessException.field("status", "不支持的 status: " + value);
        }
    }

    private static TaskOutcome parseTaskOutcome(String value) {
        try {
            return TaskOutcome.valueOf(value);
        } catch (IllegalArgumentException ex) {
            throw BusinessException.field("taskOutcome", "不支持的 taskOutcome: " + value);
        }
    }
}
