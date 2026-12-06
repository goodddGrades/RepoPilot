package com.repopilot.modules.evaluation.service;

import com.fasterxml.jackson.databind.JsonNode;
import com.repopilot.common.api.ErrorCode;
import com.repopilot.common.exception.BusinessException;
import com.repopilot.common.idempotency.IdempotencyDigest;
import com.repopilot.common.idempotency.IdempotencyService;
import com.repopilot.common.idempotency.IdempotentResult;
import com.repopilot.common.reliability.service.OutboxWriter;
import com.repopilot.common.state.RunStatus;
import com.repopilot.modules.evaluation.dto.ReevaluationDtos;
import com.repopilot.modules.evaluationconfig.service.EvaluationPlanVersionService;
import com.repopilot.modules.experiment.entity.Experiment;
import com.repopilot.modules.experiment.mapper.ExperimentMapper;
import com.repopilot.modules.trace.entity.EvaluationRun;
import com.repopilot.modules.trace.service.RunStore;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Optional;
import java.util.Set;

/**
 * 重评：对已完成的 Run 重新打分，<b>不重跑 Agent</b>。
 *
 * <p><b>为什么保留重评</b>：调了 Judge 提示词、换了单测阈值之后，需要知道
 * "同一批执行结果按新口径算会是什么分数"。重跑 Agent 既慢又不必要——
 * 输出和轨迹都已经封口，重新算分才是要回答的问题。
 *
 * <p><b>为什么用轮次而不是新批次</b>：批次是跨 Run 的容器，需要"冻结范围"、
 * "批次状态机"、"批次内 Job 派生"一整套机制；而重评真正需要的只是
 * "同一 Run 多留一份结论"。改成 {@code eval_round} 之后，一份结论的定位键
 * 变成 {@code (run, 方案项, 轮次)}，历史轮次天然不被覆盖，报告可以按轮切换。
 *
 * <p>三条硬规则在写入前就拒绝，而不是事后靠约定：
 * <ul>
 *   <li>只接受<b>已封口且已完成</b>的 Run，因此不会触发任何新的 Agent 执行；</li>
 *   <li>Run 必须属于该实验——跨实验组合在批量解析时就被挡掉；</li>
 *   <li>轮次递增与状态迁移在同一条 UPDATE 里，不存在"加了轮次却没变成待评测"的中间态。</li>
 * </ul>
 */
@Service
public class ReevaluationService {

    private static final Logger log = LoggerFactory.getLogger(ReevaluationService.class);
    private static final int MAX_RUNS_PER_REQUEST = 10000;

    private final ExperimentMapper experimentMapper;
    private final RunStore runStore;
    private final EvaluationPlanVersionService planVersionService;
    private final OutboxWriter outbox;
    private final IdempotencyService idempotency;
    private final TransactionTemplate tx;

    public ReevaluationService(ExperimentMapper experimentMapper, RunStore runStore,
                               EvaluationPlanVersionService planVersionService,
                               OutboxWriter outbox, IdempotencyService idempotency,
                               PlatformTransactionManager transactionManager) {
        this.experimentMapper = experimentMapper;
        this.runStore = runStore;
        this.planVersionService = planVersionService;
        this.outbox = outbox;
        this.idempotency = idempotency;
        this.tx = new TransactionTemplate(transactionManager);
    }

    /**
     * 触发一轮重评。
     *
     * <p>请求体用 {@link JsonNode} 而不是 record：幂等摘要基于规范化后的原始正文，
     * 先转 record 再序列化会丢掉"请求里到底写了什么"这一事实。
     */
    public IdempotentResult<ReevaluationDtos.ReevaluationView> reevaluate(String experimentId,
                                                                         JsonNode body,
                                                                         String idemKey) {
        String path = "/api/v1/experiments/" + experimentId + "/reevaluations";
        String scope = "POST " + path;
        String hash = IdempotencyDigest.of("POST", path, body);
        Optional<IdempotentResult<ReevaluationDtos.ReevaluationView>> cached =
                idempotency.replay(scope, idemKey, hash, ReevaluationDtos.ReevaluationView.class);
        if (cached.isPresent()) {
            return cached.get();
        }

        Experiment experiment = experimentMapper.findById(experimentId)
                .orElseThrow(() -> new BusinessException(ErrorCode.RESOURCE_NOT_FOUND,
                        "实验不存在: " + experimentId));
        // 方案版本：显式给出则用新的（"按新方案重算"），否则沿用实验当前版本。
        // 抽成方法是为了让它成为 effectively final —— 事务 lambda 里要用它。
        String planVersionId = resolvePlanVersionId(experiment, body);

        List<EvaluationRun> runs = resolveRuns(experimentId, body);
        if (runs.isEmpty()) {
            throw BusinessException.field("runIds", "没有解析到任何可重评的 Run");
        }
        // 目标轮次：这些 Run 里最小的当前轮次 + 1。
        // 不用"最大 +1"：混合选择时（有的 Run 已经重评过两次、有的还没重评过），
        // 用最大值会让没重评过的 Run 直接跳到第 3 轮，中间轮次凭空缺失。
        int targetRound = runs.stream()
                .map(run -> run.getEvalRound() == null ? 1 : run.getEvalRound())
                .min(Integer::compareTo).orElse(1) + 1;
        Instant now = Instant.now();

        Integer changed = tx.execute(status -> {
            int count = 0;
            for (EvaluationRun run : runs) {
                // 影响 0 行说明这个 Run 在解析之后被别的请求抢先重评了（状态已不是 COMPLETED）。
                // 不抛异常：批量重评里个别 Run 被抢先不代表整个请求失败，
                // 但必须计数，否则回执会谎报"全部都开了新一轮"。
                if (runStore.startReevaluation(run.getId(), planVersionId, now) == 1) {
                    outbox.writeRunReady(run.getId(), experimentId);
                    count++;
                }
            }
            if (count > 0) {
                // 实验必须跟着回到 RUNNING：领取侧按实验状态过滤，
                // 停在 COMPLETED 的实验里那一轮重评谁也领不走。
                // 与 Run 的轮次推进同事务，不会出现"开了轮次却没重开实验"的中间态。
                experimentMapper.reopenForReevaluation(experimentId, now);
            }
            return count;
        });

        ReevaluationDtos.ReevaluationView view = new ReevaluationDtos.ReevaluationView(
                experimentId, targetRound, changed == null ? 0 : changed, planVersionId,
                runs.stream().limit(10).map(EvaluationRun::getId).toList(), now);
        idempotency.record(scope, idemKey, hash, "reevaluation", experimentId, 202, view);
        log.info("实验 {} 触发第 {} 轮重评：{} / {} 个 Run 进入待评测（方案 {}）",
                experimentId, targetRound, view.runCount(), runs.size(), planVersionId);
        return new IdempotentResult<>(view, 202, false);
    }

    /**
     * 解析本次重评要用的方案版本。
     *
     * <p>请求里给了就用请求的（并校验必须是已发布版本，防止指向草稿让评测无章可循）；
     * 没给就沿用实验当前绑定的版本。两者都没有说明这个实验还没配过方案，直接 400。
     */
    private String resolvePlanVersionId(Experiment experiment, JsonNode body) {
        String fromBody = text(body, "planVersionId");
        if (fromBody != null) {
            planVersionService.requirePublishedVersion(fromBody);
            return fromBody;
        }
        String current = experiment.getEvaluationPlanVersionId();
        if (current == null) {
            throw BusinessException.field("planVersionId",
                    "实验没有绑定评测方案，重评必须显式指定 planVersionId");
        }
        return current;
    }

    /**
     * 把 runIds 或 filter 解析成具体 Run。
     *
     * <p>只挑"已封口且 COMPLETED"的：
     * 已封口保证不重跑 Agent，COMPLETED 保证它在上一轮是正常结束的
     * （对 FAILED 的 Run 重评，重评的也是"没有结论"这件事，没有意义）。
     */
    private List<EvaluationRun> resolveRuns(String experimentId, JsonNode body) {
        List<String> ids = new ArrayList<>();
        JsonNode runIds = body == null ? null : body.get("runIds");
        if (runIds != null && !runIds.isNull()) {
            if (!runIds.isArray()) {
                throw BusinessException.field("runIds", "runIds 必须是数组");
            }
            for (JsonNode id : runIds) {
                if (id == null || id.asText().isBlank()) {
                    throw BusinessException.field("runIds", "runIds 不能包含空值");
                }
                ids.add(id.asText().trim());
            }
        }
        Set<String> unique = new LinkedHashSet<>(ids);
        if (unique.size() > MAX_RUNS_PER_REQUEST) {
            throw BusinessException.field("runIds",
                    "单次重评的 Run 数不能超过 " + MAX_RUNS_PER_REQUEST);
        }
        if (unique.isEmpty()) {
            throw BusinessException.field("runIds", "必须提供 runIds（本版本不提供按条件批量选择）");
        }

        List<EvaluationRun> runs = new ArrayList<>(unique.size());
        for (String runId : unique) {
            EvaluationRun run = runStore.findRun(runId)
                    .orElseThrow(() -> BusinessException.field("runIds", "Run 不存在: " + runId));
            if (!experimentId.equals(run.getExperimentId())) {
                throw BusinessException.field("runIds", "Run 不属于该实验: " + runId);
            }
            if (run.getSealedAt() == null) {
                throw new BusinessException(ErrorCode.INVALID_STATE_TRANSITION,
                        "只有已封口的 Run 才能重评（当前尚未封口）: " + runId);
            }
            if (run.getStatus() != RunStatus.COMPLETED) {
                throw new BusinessException(ErrorCode.INVALID_STATE_TRANSITION,
                        "只有已完成的 Run 才能重评（当前 " + run.getStatus() + "）: " + runId);
            }
            runs.add(run);
        }
        return runs;
    }

    private static String text(JsonNode node, String field) {
        JsonNode value = node == null ? null : node.get(field);
        if (value == null || value.isNull() || value.asText().isBlank()) {
            return null;
        }
        return value.asText().trim();
    }
}
