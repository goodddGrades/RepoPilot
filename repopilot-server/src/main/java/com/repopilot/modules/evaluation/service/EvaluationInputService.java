package com.repopilot.modules.evaluation.service;

import com.repopilot.common.state.RunMode;
import com.repopilot.common.state.TaskOutcome;
import com.repopilot.modules.dataset.entity.DatasetCase;
import com.repopilot.modules.dataset.service.DatasetVersionService;
import com.repopilot.modules.evaluationconfig.entity.EvaluationPlanItem;
import com.repopilot.modules.evaluationconfig.entity.EvaluatorDefinition;
import com.repopilot.modules.evaluationconfig.mapper.EvaluatorDefinitionMapper;
import com.repopilot.modules.evaluationconfig.service.EvaluationPlanVersionService;
import com.repopilot.modules.experiment.dto.WorkerDtos;
import com.repopilot.modules.trace.entity.EvaluationRun;
import com.repopilot.modules.trace.service.RunStore;
import org.springframework.stereotype.Service;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * 评测输入快照。
 *
 * <p>V3 之后不再有"评测 Job"，所以这里也不再按 Job 构造单条输入，而是回答两件事：
 * <ol>
 *   <li>这个 Run 冻结的方案版本里有哪些方案项（含算子定义与配置）；</li>
 *   <li>已封口的执行结果长什么样（输出、轨迹清单摘要、事件数）。</li>
 * </ol>
 *
 * <p>契约里的三条硬约束仍然写在代码里而不是注释里：
 * <ul>
 *   <li>在线读 {@code accepted_attempt_id} 的事件，不合并失败重试的 Trace；</li>
 *   <li>离线 Run 没有 Attempt，事件按 {@code run_id} 读，{@code acceptedAttemptId} 保持 null；</li>
 *   <li>轨迹清单摘要与事件数一起下发，Worker 读到不一致时必须报技术错误，
 *       不允许"少几条也能算"。</li>
 * </ul>
 */
@Service
public class EvaluationInputService {

    /** Worker 单次读取的事件上限来自 TASK-006 的公开游标接口（最大 500）。 */
    private static final int EVENT_PAGE_LIMIT = 200;

    private final RunStore runStore;
    private final DatasetVersionService datasetVersionService;
    private final EvaluationPlanVersionService planVersionService;
    private final EvaluatorDefinitionMapper evaluatorMapper;

    public EvaluationInputService(RunStore runStore, DatasetVersionService datasetVersionService,
                                  EvaluationPlanVersionService planVersionService,
                                  EvaluatorDefinitionMapper evaluatorMapper) {
        this.runStore = runStore;
        this.datasetVersionService = datasetVersionService;
        this.planVersionService = planVersionService;
        this.evaluatorMapper = evaluatorMapper;
    }

    /**
     * 方案项清单，按 {@code execution_order} 升序。
     *
     * <p>顺序有意义：规则/单测有依赖关系时（先算"格式合法"再算"字段正确"），
     * Worker 按同一顺序执行才能保证"前面的失败能被后面的算子看到"。
     * 因此这里排序后下发，而不是让 Worker 自己按 JSON 数组顺序猜。
     */
    public List<WorkerDtos.PlanItemPayload> planItems(String planVersionId) {
        List<EvaluationPlanItem> items = new ArrayList<>(planVersionService.listItems(planVersionId));
        items.sort(Comparator.comparingInt(item -> item.getExecutionOrder() == null
                ? 0 : item.getExecutionOrder()));
        if (items.isEmpty()) {
            return List.of();
        }
        Map<String, EvaluatorDefinition> evaluators = new LinkedHashMap<>();
        List<String> definitionIds = items.stream()
                .map(EvaluationPlanItem::getEvaluatorDefinitionId).distinct().toList();
        for (EvaluatorDefinition definition : evaluatorMapper.findByIds(definitionIds)) {
            evaluators.put(definition.getId(), definition);
        }
        List<WorkerDtos.PlanItemPayload> payloads = new ArrayList<>(items.size());
        for (EvaluationPlanItem item : items) {
            EvaluatorDefinition definition = evaluators.get(item.getEvaluatorDefinitionId());
            if (definition == null) {
                // 方案发布时已校验算子存在；走到这里说明数据被外力改坏，
                // 宁可让这次领取失败（可重试），也不下发一份 Worker 无法执行的输入。
                throw new IllegalStateException(
                        "方案项引用的算子定义不存在: " + item.getEvaluatorDefinitionId());
            }
            payloads.add(new WorkerDtos.PlanItemPayload(
                    item.getId(),
                    item.getExecutionOrder() == null ? 0 : item.getExecutionOrder(),
                    Boolean.TRUE.equals(item.getRequired()),
                    new WorkerDtos.EvaluatorPayload(definition.getEvaluatorKey(),
                            definition.getVersion() == null ? 0 : definition.getVersion(),
                            definition.getEvaluatorType() == null ? null : definition.getEvaluatorType().name(),
                            definition.getImplementationRef()),
                    item.getConfigJson()));
        }
        return payloads;
    }

    /** 已封口的执行结果。只读 Run 自己的冻结数据，不触碰任何 Job。 */
    public WorkerDtos.RunSnapshot snapshot(EvaluationRun run) {
        DatasetCase datasetCase = datasetVersionService.requireCase(run.getDatasetCaseId());
        WorkerDtos.CasePayload casePayload = new WorkerDtos.CasePayload(datasetCase.getId(),
                datasetCase.getCaseKey(), datasetCase.getTaskType(), datasetCase.getInputJson(),
                datasetCase.getExpectedJson(), datasetCase.getMetadataJson());

        String acceptedAttemptId = run.getAcceptedAttemptId();
        List<String> eventIds = new ArrayList<>(runStore.eventIdsOfRun(run.getId(), acceptedAttemptId));

        String eventsUrl = "/api/v1/runs/" + run.getId() + "/events?limit=" + EVENT_PAGE_LIMIT
                + (acceptedAttemptId == null ? "" : "&attemptId=" + acceptedAttemptId);
        WorkerDtos.TraceSnapshot trace = new WorkerDtos.TraceSnapshot(run.getSealedAt() != null,
                eventsUrl, eventIds.size(), manifestSha(eventIds));

        return new WorkerDtos.RunSnapshot(
                run.getId(),
                run.getMode() == null ? RunMode.ONLINE.name() : run.getMode().name(),
                (run.getTaskOutcome() == null ? TaskOutcome.UNKNOWN : run.getTaskOutcome()).name(),
                acceptedAttemptId,
                run.getOutputJson(),
                run.getOutputArtifactId(),
                run.getUsageJson(),
                casePayload,
                trace);
    }

    /** 与 TASK-004 完成回调同一算法：eventId 按 ASCII 升序，LF 连接，末尾无 LF。 */
    public static String manifestSha(List<String> eventIds) {
        List<String> sorted = new ArrayList<>(eventIds);
        sorted.sort(String::compareTo);
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            return HexFormat.of().formatHex(
                    digest.digest(String.join("\n", sorted).getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException ex) {
            throw new IllegalStateException("JVM 缺少 SHA-256", ex);
        }
    }
}
