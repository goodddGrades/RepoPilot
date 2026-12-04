package com.repopilot.modules.evaluation.service;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.repopilot.common.api.ErrorCode;
import com.repopilot.common.exception.BusinessException;
import com.repopilot.common.id.Ulid;
import com.repopilot.common.persistence.DeadlockRetry;
import com.repopilot.common.state.AttemptStatus;
import com.repopilot.common.worker.LeaseTokens;
import com.repopilot.common.worker.WorkerProperties;
import com.repopilot.modules.evaluation.dto.EvaluationJobRow;
import com.repopilot.modules.evaluation.entity.EvaluationJobAttempt;
import com.repopilot.modules.evaluation.mapper.EvaluationJobAttemptMapper;
import com.repopilot.modules.evaluation.mapper.EvaluationJobMapper;
import com.repopilot.modules.evaluationconfig.mapper.EvaluatorDefinitionMapper;
import com.repopilot.modules.experiment.dto.WorkerDtos;
import com.repopilot.modules.trace.entity.EvaluationRun;
import com.repopilot.modules.trace.service.RunStore;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

import java.time.Instant;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Optional;
import java.util.Set;

/**
 * 评测 Job 的领取（{@code kind=EVALUATION}）。
 *
 * <p>与在线执行共用同一个领取入口，但遵守两条不同规则：
 * <ul>
 *   <li><b>能力</b>：只有声明了 {@code EVAL:<key>} 的 Worker 才能领到对应算子，
 *       能力拼错或算子未发布直接 400，而不是"领不到但不报错"；</li>
 *   <li><b>串行</b>：同一 Run 在同一批次内按 {@code execution_order} 推进，
 *       前一个 Job 必须终态（COMPLETED/FAILED/SKIPPED）才轮到下一个。
 *       技术失败也算终态——后续取证算子照常执行，不自动跳过。</li>
 * </ul>
 *
 * <p>不同 Run 之间没有顺序关系，因此"Run 间并行"是天然的：候选查询按创建时间取，
 * 不会串行化整个批次。
 */
@Service
public class EvaluationClaimService {

    private static final Logger log = LoggerFactory.getLogger(EvaluationClaimService.class);

    /** 候选窗口 = maxTasks × 该系数：并发领取时给"被别人抢先"留出替换空间。 */
    private static final int CLAIM_CANDIDATE_FACTOR = 5;
    private static final int CLAIM_CANDIDATE_LIMIT = 100;

    private final EvaluationJobMapper jobMapper;
    private final EvaluationJobAttemptMapper attemptMapper;
    private final EvaluatorDefinitionMapper evaluatorMapper;
    private final EvaluationInputService inputService;
    private final RunStore runStore;
    private final WorkerProperties props;
    private final ObjectMapper objectMapper;
    private final TransactionTemplate tx;

    public EvaluationClaimService(EvaluationJobMapper jobMapper,
                                  EvaluationJobAttemptMapper attemptMapper,
                                  EvaluatorDefinitionMapper evaluatorMapper,
                                  EvaluationInputService inputService,
                                  RunStore runStore,
                                  WorkerProperties props,
                                  ObjectMapper objectMapper,
                                  PlatformTransactionManager transactionManager) {
        this.jobMapper = jobMapper;
        this.attemptMapper = attemptMapper;
        this.evaluatorMapper = evaluatorMapper;
        this.inputService = inputService;
        this.runStore = runStore;
        this.props = props;
        this.objectMapper = objectMapper;
        this.tx = new TransactionTemplate(transactionManager);
    }

    /**
     * 校验 Worker 声明的算子能力确实是已发布算子。
     *
     * <p>{@code EVAL:output.non_emty} 这种拼写错误如果被当作"暂时没有任务"，
     * 排查会从"Worker 为什么不干活"开始；这里直接拒绝，错误信息里带上能力字符串。
     */
    public List<String> requireSupportedKeys(List<String> evaluatorKeys) {
        if (evaluatorKeys == null || evaluatorKeys.isEmpty()) {
            return List.of();
        }
        Set<String> published = new HashSet<>(evaluatorMapper.listPublishedKeys());
        for (String key : evaluatorKeys) {
            if (!published.contains(key)) {
                throw BusinessException.field("capabilities",
                        "算子未发布或不存在: " + key + "（已发布: " + String.join(", ", published) + "）");
            }
        }
        return List.copyOf(evaluatorKeys);
    }

    /**
     * 领取评测任务。必须在调用方事务内执行，与 Run 领取共享同一次提交。
     */
    public List<WorkerDtos.WorkItem> claim(String workerId, List<String> evaluatorKeys,
                                           int maxTasks, Instant now) {
        if (evaluatorKeys.isEmpty() || maxTasks <= 0) {
            return List.of();
        }
        // 死锁重试：并发评测 Worker 抢同一批 Job 时，插入 job_attempts 与回写
        // evaluation_jobs 的行锁顺序偶发循环等待。重试安全：领取幂等，
        // 重放最多多领一个任务，不会产生重复 Attempt。
        List<WorkerDtos.WorkItem> items = DeadlockRetry.execute(tx, () -> tx.execute(status -> {
            int candidateLimit = Math.min(maxTasks * CLAIM_CANDIDATE_FACTOR, CLAIM_CANDIDATE_LIMIT);
            List<String> candidates = jobMapper.listClaimCandidates(evaluatorKeys, now,
                    props.maxAttemptsPerJob(), candidateLimit);
            List<WorkerDtos.WorkItem> claimed = new ArrayList<>(maxTasks);
            for (String jobId : candidates) {
                if (claimed.size() >= maxTasks) {
                    break;
                }
                Optional<EvaluationJobRow> locked = jobMapper.lockClaimCandidate(jobId,
                        evaluatorKeys, now, props.maxAttemptsPerJob());
                if (locked.isEmpty()) {
                    continue;
                }
                claimed.add(startAttempt(workerId, locked.get(), now));
            }
            return claimed;
        }));
        if (items != null && !items.isEmpty()) {
            log.info("Worker {} 领取 {} 个评测任务", workerId, items.size());
        }
        return items == null ? List.of() : items;
    }

    private WorkerDtos.WorkItem startAttempt(String workerId, EvaluationJobRow row, Instant now) {
        int attemptNo = (row.attemptCount == null ? 0 : row.attemptCount) + 1;
        String token = LeaseTokens.newToken();
        Instant deadline = now.plus(props.taskDeadline());
        Instant leaseUntil = now.plus(props.lease()).isBefore(deadline)
                ? now.plus(props.lease()) : deadline;

        EvaluationJobAttempt attempt = newAttempt(row.jobId, workerId, attemptNo, token, leaseUntil, deadline, now);
        try {
            attemptMapper.insert(attempt);
        } catch (org.springframework.dao.DuplicateKeyException ex) {
            // (job_id, attempt_no) 唯一索引：并发下后手会撞在这里
            throw new BusinessException(ErrorCode.STALE_ATTEMPT,
                    "评测 Job 已被其他执行者占用: " + row.jobId);
        }

        if (jobMapper.markRunning(row.jobId, attempt.getId(), attemptNo, now) != 1) {
            // 抢到了行锁却改不动状态：说明另一个执行者已经把 Job 推走。回滚本次 Attempt。
            throw new BusinessException(ErrorCode.STALE_ATTEMPT,
                    "评测 Job 已被其他执行者占用: " + row.jobId);
        }

        return toWorkItem(row, attempt, token);
    }

    /**
     * 按 ID 抢占评测 Job（V2 重构 Step 1）。
     *
     * <p>与批量领取的区别只有"怎么定位候选"：这里不扫候选表，直接拿消息里的 jobId
     * 做一条全条件 UPDATE。串行门控（前序 {@code execution_order} 未终态则不可领）
     * 写在 UPDATE 的 WHERE 里，是**唯一**的判据，不依赖调用顺序。
     *
     * <p>事务边界由调用方（{@code WorkService.claimOne}）控制：插入 Attempt 与
     * 条件 UPDATE 必须同事务，抢占失败时回滚把 Attempt 抹掉。
     */
    public WorkerDtos.WorkItem claimById(String workerId, String jobId,
                                         List<String> evaluatorKeys, Instant now) {
        if (evaluatorKeys.isEmpty()) {
            throw notClaimable("Worker 未声明任何 EVAL 能力，无法领取评测任务");
        }
        EvaluationJobRow row = jobMapper.findJobDetail(jobId)
                .orElseThrow(() -> new com.repopilot.common.exception.BusinessException(
                        ErrorCode.RESOURCE_NOT_FOUND, "评测 Job 不存在: " + jobId));

        int attemptNo = (row.attemptCount == null ? 0 : row.attemptCount) + 1;
        String token = LeaseTokens.newToken();
        Instant deadline = now.plus(props.taskDeadline());
        Instant leaseUntil = now.plus(props.lease()).isBefore(deadline)
                ? now.plus(props.lease()) : deadline;

        EvaluationJobAttempt attempt = newAttempt(row.jobId, workerId, attemptNo, token,
                leaseUntil, deadline, now);
        try {
            attemptMapper.insert(attempt);
        } catch (org.springframework.dao.DuplicateKeyException ex) {
            throw notClaimable("评测 Job 已被其他执行者占用（attempt_no 冲突）: " + jobId);
        }

        int claimed = jobMapper.claimById(jobId, attempt.getId(), attemptNo,
                evaluatorKeys, now, props.maxAttemptsPerJob());
        if (claimed != 1) {
            // 已被别人领走 / 前序未终态 / 退避未到点 / 能力不匹配 / 重试预算耗尽
            throw notClaimable("评测 Job 当前不可领取: " + jobId);
        }
        return toWorkItem(row, attempt, token);
    }

    private EvaluationJobAttempt newAttempt(String jobId, String workerId, int attemptNo, String token,
                                            Instant leaseUntil, Instant deadline, Instant now) {
        EvaluationJobAttempt attempt = new EvaluationJobAttempt();
        attempt.setId(Ulid.newId());
        attempt.setJobId(jobId);
        attempt.setAttemptNo(attemptNo);
        attempt.setWorkerId(workerId);
        attempt.setStatus(AttemptStatus.RUNNING);
        attempt.setLeaseTokenHash(LeaseTokens.hash(token));
        attempt.setLeaseUntil(leaseUntil);
        attempt.setDeadlineAt(deadline);
        attempt.setStartedAt(now);
        attempt.setCreatedAt(now);
        attempt.setUpdatedAt(now);
        return attempt;
    }

    private WorkerDtos.WorkItem toWorkItem(EvaluationJobRow row, EvaluationJobAttempt attempt,
                                           String token) {
        EvaluationRun run = runStore.requireRun(row.runId);
        return new WorkerDtos.WorkItem("EVALUATION", row.runId, attempt.getId(),
                attempt.getAttemptNo(), token, attempt.getLeaseUntil(), attempt.getDeadlineAt(),
                objectMapper.valueToTree(inputService.build(row, run)), row.jobId);
    }

    private static com.repopilot.common.exception.BusinessException notClaimable(String message) {
        return new com.repopilot.common.exception.BusinessException(ErrorCode.NOT_CLAIMABLE, message);
    }

    /**
     * 某个 Run 在批次内下一个可执行 Job（Job 终态后的链式派发用）。
     *
     * <p>按 {@code execution_order} 取最早的非终态 Job：它的前序必然已全部终态，
     * 所以可以直接派发，不需要再跑一遍 NOT EXISTS。
     */
    public java.util.Optional<String> nextRunnableJob(String runId, String batchId, Instant now) {
        return jobMapper.findNextRunnableJobId(runId, batchId, now, props.maxAttemptsPerJob());
    }

    /** 巡逻重投候选：可执行、无活跃 Attempt、超过节流窗口的 Job。 */
    public List<String> redispatchCandidates(Instant now, Instant staleBefore, int limit) {
        return jobMapper.listRedispatchCandidates(now, staleBefore, props.maxAttemptsPerJob(), limit);
    }

    /** 重投节流：把 updated_at 推到当前，避免同一 Job 被每轮巡逻重复重投。 */
    public int touch(String jobId, Instant now) {
        return jobMapper.touch(jobId, now);
    }
}
