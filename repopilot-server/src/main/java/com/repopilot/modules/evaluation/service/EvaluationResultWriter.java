package com.repopilot.modules.evaluation.service;

import com.fasterxml.jackson.databind.JsonNode;
import com.repopilot.common.api.ErrorCode;
import com.repopilot.common.exception.BusinessException;
import com.repopilot.common.id.Ulid;
import com.repopilot.common.state.GeneratedBy;
import com.repopilot.common.state.Verdict;
import com.repopilot.modules.evaluation.entity.EvaluationResult;
import com.repopilot.modules.evaluation.mapper.EvaluationResultMapper;
import com.repopilot.modules.experiment.dto.WorkerDtos;
import com.repopilot.modules.trace.entity.EvaluationRun;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Optional;
import java.util.Set;

/**
 * 把 Worker 交回的评测结论写入 {@code evaluation_results}。
 *
 * <p><b>为什么不在后端算分</b>：规则与单测需要被执行样本的输出、以及 Worker 本地
 * 跑出来的中间产物；把这些搬回服务端等于把评测引擎拆成两半，一半在 Java 一半在 Python，
 * 任何一次口径调整都要两边同步。V3 的选择是"评测跟着执行走"——Worker 一条龙跑完，
 * 后端只负责<b>校验</b>与<b>落库</b>。
 *
 * <p>校验在这里做完，而不是留给报告层：一份缺了必需项的结果如果被写入，
 * 报告只能显示"这个 Run 少了一项"，而真正的问题（Worker 少跑了算子）已经无从定位。
 * 因此缺项、重复项、不属于本方案版本的方案项一律 400，调用方事务回滚。
 *
 * <p>写入的定位键是 {@code (run_id, 方案项, 轮次)}。轮次来自 Run 自己冻结的
 * {@code eval_round}，而不是 Worker 上报——否则 Worker 报错轮次就能覆盖别人的历史结论。
 */
@Service
public class EvaluationResultWriter {

    private static final Logger log = LoggerFactory.getLogger(EvaluationResultWriter.class);
    /** {@code evaluation_results.score} 是 DECIMAL(6,5)，多出的位数会被 MySQL 静默舍入。 */
    private static final int SCORE_SCALE = 5;

    private final EvaluationResultMapper resultMapper;
    private final EvaluationInputService inputService;
    private final EvidenceValidator evidenceValidator;

    public EvaluationResultWriter(EvaluationResultMapper resultMapper,
                                  EvaluationInputService inputService,
                                  EvidenceValidator evidenceValidator) {
        this.resultMapper = resultMapper;
        this.inputService = inputService;
        this.evidenceValidator = evidenceValidator;
    }

    /**
     * 写入结论。
     *
     * @param run          已封口的 Run；方案版本与轮次都从它取
     * @param attemptId    产生这些结论的 Run 尝试（审计指针）
     * @param evaluations  Worker 交回的结论
     * @return 实际写入条数
     * @throws BusinessException 缺必需项、重复项、方案项不属于本版本、结论字段非法
     */
    public int write(EvaluationRun run, String attemptId,
                     List<WorkerDtos.EvaluationResultInput> evaluations) {
        List<WorkerDtos.PlanItemPayload> planItems = inputService.planItems(run.getEvaluationPlanVersionId());
        if (planItems.isEmpty()) {
            // 方案版本没有方案项：这个 Run 的评测是空转，写进去只会让报告出现空分组
            throw new BusinessException(ErrorCode.INVALID_STATE_TRANSITION,
                    "Run 冻结的评测方案没有任何方案项: " + run.getEvaluationPlanVersionId());
        }

        Map<String, WorkerDtos.PlanItemPayload> byId = new HashMap<>();
        for (WorkerDtos.PlanItemPayload item : planItems) {
            byId.put(item.planItemId(), item);
        }

        List<WorkerDtos.EvaluationResultInput> inputs =
                evaluations == null ? List.of() : evaluations;
        Set<String> seen = new HashSet<>();
        int round = run.getEvalRound() == null ? 1 : run.getEvalRound();
        Instant now = Instant.now();
        List<EvaluationResult> rows = new ArrayList<>(inputs.size());

        for (int i = 0; i < inputs.size(); i++) {
            WorkerDtos.EvaluationResultInput input = inputs.get(i);
            String prefix = "evaluations[" + i + "]";
            if (input == null) {
                throw BusinessException.field(prefix, "评测结论不能为空");
            }
            String planItemId = blankToNull(input.planItemId());
            if (planItemId == null) {
                throw BusinessException.field(prefix + ".planItemId", "planItemId 不能为空");
            }
            WorkerDtos.PlanItemPayload item = byId.get(planItemId);
            if (item == null) {
                throw BusinessException.field(prefix + ".planItemId",
                        "方案项不属于本 Run 冻结的方案版本: " + planItemId);
            }
            if (!seen.add(planItemId)) {
                throw BusinessException.field(prefix + ".planItemId",
                        "同一方案项在本轮只能有一条结论: " + planItemId);
            }

            Verdict verdict = parseVerdict(prefix, input.verdict());
            GeneratedBy generatedBy = parseGeneratedBy(prefix, input.generatedBy());
            requireGeneratorMatchesEvaluator(prefix, item, generatedBy);
            BigDecimal score = requireScore(prefix, input.score());
            String reason = input.reason() == null ? null : input.reason().trim();
            if (reason != null && reason.length() > 4000) {
                // 库里是 TEXT，这里限制只是因为"两屏都读不完的理由"通常意味着实现写错了
                throw BusinessException.field(prefix + ".reason", "reason 长度不能超过 4000");
            }
            JsonNode evidence = evidenceValidator.validate(input.evidence(), run.getId());

            EvaluationResult row = new EvaluationResult();
            row.setId(Ulid.newId());
            row.setRunId(run.getId());
            row.setEvaluationPlanItemId(planItemId);
            row.setEvalRound(round);
            // 结论自带方案版本：重评换了方案之后，历史轮次仍能回答"这条分是按哪版算的"
            row.setEvaluationPlanVersionId(run.getEvaluationPlanVersionId());
            row.setRunAttemptId(attemptId);
            row.setVerdict(verdict);
            row.setScore(score);
            row.setReason(reason);
            row.setEvidenceJson(evidence);
            // result_json 是 NOT NULL：缺省时写空对象而不是 null，避免"没交结果"被读成"数据异常"
            row.setResultJson(input.result() == null || input.result().isNull()
                    ? com.fasterxml.jackson.databind.node.JsonNodeFactory.instance.objectNode()
                    : input.result());
            row.setGeneratedBy(generatedBy);
            row.setCreatedAt(now);
            rows.add(row);
        }

        List<String> missingRequired = planItems.stream()
                .filter(WorkerDtos.PlanItemPayload::required)
                .map(WorkerDtos.PlanItemPayload::planItemId)
                .filter(id -> !seen.contains(id))
                .toList();
        if (!missingRequired.isEmpty()) {
            throw BusinessException.field("evaluations",
                    "缺少必需方案项的结论: " + String.join(", ", missingRequired));
        }

        for (EvaluationResult row : rows) {
            resultMapper.insert(row);
        }
        log.info("Run {} 第 {} 轮写入 {} 条评测结论（方案 {} 项，必需 {} 项）",
                run.getId(), round, rows.size(), planItems.size(),
                planItems.stream().filter(WorkerDtos.PlanItemPayload::required).count());
        return rows.size();
    }

    /** 已有结论的方案项 id，用于判断"这次是补写还是重写"。 */
    public Set<String> existingItemIds(String runId, int evalRound) {
        return resultMapper.findByRunAndRound(runId, evalRound).stream()
                .map(EvaluationResult::getEvaluationPlanItemId)
                .collect(java.util.stream.Collectors.toSet());
    }

    public Optional<EvaluationResult> findOne(String runId, String planItemId, int evalRound) {
        return resultMapper.findByRunAndRound(runId, evalRound).stream()
                .filter(r -> planItemId.equals(r.getEvaluationPlanItemId()))
                .findFirst();
    }

    private static Verdict parseVerdict(String prefix, String value) {
        if (value == null || value.isBlank()) {
            throw BusinessException.field(prefix + ".verdict", "verdict 不能为空");
        }
        try {
            return Verdict.valueOf(value.trim().toUpperCase(Locale.ROOT));
        } catch (IllegalArgumentException ex) {
            throw BusinessException.field(prefix + ".verdict",
                    "不支持的 verdict: " + value + "，可选值: PASS, FAIL, INDETERMINATE, NOT_APPLICABLE");
        }
    }

    private static GeneratedBy parseGeneratedBy(String prefix, String value) {
        if (value == null || value.isBlank()) {
            throw BusinessException.field(prefix + ".generatedBy", "generatedBy 不能为空");
        }
        try {
            return GeneratedBy.valueOf(value.trim().toUpperCase(Locale.ROOT));
        } catch (IllegalArgumentException ex) {
            throw BusinessException.field(prefix + ".generatedBy",
                    "不支持的 generatedBy: " + value + "，可选值: RULE, TEST, LLM, MOCK");
        }
    }

    /**
     * 结论来源必须与算子类型一致。
     *
     * <p>{@code generatedBy} 不是"Worker 随便填"的字段：报告与前端据此区分
     * "这是代码算出来的"还是"这是模型判的"。一个 RULE 算子把结论标成 LLM，
     * 会让一次确定性的字符串比较看起来像一次模型判断——信任成本比多一次校验高得多。
     *
     * <p>映射是闭集合而不是白名单："RULE / TRACE / COST 都算规则类"这个判断
     * 只能写在服务端，否则每加一个算子都要在两边各改一次。
     */
    private static void requireGeneratorMatchesEvaluator(String prefix, WorkerDtos.PlanItemPayload item,
                                                         GeneratedBy generatedBy) {
        String type = item.evaluator() == null ? null : item.evaluator().type();
        GeneratedBy expected = switch (type == null ? "" : type) {
            case "LLM_JUDGE" -> GeneratedBy.LLM;
            case "TEST" -> GeneratedBy.TEST;
            default -> GeneratedBy.RULE;
        };
        if (generatedBy != expected) {
            throw BusinessException.field(prefix + ".generatedBy",
                    "算子类型 " + type + " 的结论必须由 " + expected + " 生成，收到 " + generatedBy);
        }
    }

    /**
     * 分数必须在 [0,1]。
     *
     * <p>数据库有 CHECK 兜底，但在写库前先拒绝能把错误定位到具体第几条结论，
     * 而不是抛一个"约束冲突"的 500。
     *
     * <p>同时限制小数位不超过列精度（{@code DECIMAL(6,5)}）：超出的位数会被 MySQL
     * 静默四舍五入，于是"我提交了 0.123456"和"库里是 0.12346"之间出现一个
     * 无人知晓的差——拒绝比悄悄改数安全。
     */
    private static BigDecimal requireScore(String prefix, BigDecimal score) {
        if (score == null) {
            return null;
        }
        if (score.compareTo(BigDecimal.ZERO) < 0 || score.compareTo(BigDecimal.ONE) > 0) {
            throw BusinessException.field(prefix + ".score", "score 必须在 0~1 之间");
        }
        if (score.stripTrailingZeros().scale() > SCORE_SCALE) {
            throw BusinessException.field(prefix + ".score",
                    "score 最多保留 " + SCORE_SCALE + " 位小数");
        }
        return score;
    }

    private static String blankToNull(String value) {
        return value == null || value.isBlank() ? null : value.trim();
    }
}
