package com.repopilot.common.reliability.service;

import com.repopilot.common.hash.Sha256;
import com.repopilot.common.id.Ulid;
import com.repopilot.common.reliability.entity.OutboxEvent;
import com.repopilot.common.reliability.mapper.OutboxEventMapper;
import com.repopilot.common.reliability.messaging.EventPublisher;
import com.repopilot.common.reliability.messaging.PublishOutcome;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Random;

/**
 * Outbox 发布器（TASK-011，V2 重构 Step 2 改为批量）。
 *
 * <p><b>三条不可违反的规则</b>（与改造前一致，只是从"一条一事务"变成"一批两事务"）：
 * <ol>
 *   <li><b>不持锁跨网络</b>：领取在短事务里完成（加锁→改租约→提交），
 *       网络往返在事务外做。否则一条慢消息会把整批行锁住数秒。</li>
 *   <li><b>确认回写必须 fencing</b>：只有 claimToken 匹配**且租约未过期**的发布器
 *       才能标 PUBLISHED。租约过期的失效发布器回来写确认必须拿到 0 行——
 *       否则它会把新领取者正在处理的事件误标成已发布，该事件就永远不会再被投递。</li>
 *   <li><b>不确定不等于失败</b>：confirm 超时按可重试处理而不是直接判死。
 *       代价是可能重复投递，由消费端的事件 ID 去重兜住。</li>
 * </ol>
 *
 * <p><b>改造前后的差别只有一个：事务次数。</b>
 * 旧实现每条事件 2 个短事务（领取 + 回写）并且每条消息新建连接与通道；
 * 新实现一批事件 2 个短事务（批量领取 + 批量回写），连接与通道由发布器复用。
 * 批内共用同一个 claimToken：它不是"消息身份"，只是"这批租约是谁领的"，
 * 重新领取会写入新 token，fencing 语义不变。
 *
 * <p><b>崩溃窗口</b>：发布成功但批量回写前被 kill，事件仍持租约，
 * 租约到期后重新发布一次。这是"重复投递"而不是"丢失"，与改造前一致。
 *
 * <p><b>MQ 只是加速</b>：{@link #scanOnce()} 在 MQ 不可用时照常工作——它扫的是数据库。
 * 因此"消息丢了"不会变成"任务永远不做"，最坏只是慢一个轮询周期。
 */
@Service
public class OutboxPublisherService {

    private static final Logger log = LoggerFactory.getLogger(OutboxPublisherService.class);

    private final OutboxEventMapper outbox;
    private final EventPublisher publisher;
    private final TransactionTemplate tx;
    private final int leaseSeconds;
    private final int maxAttempts;
    private final int batchLimit;
    private final Random jitter = new Random();
    /** 本轮结果观察者：只用于指标计数，不参与发布决策（TASK-013）。 */
    private volatile PublishObserver observer = PublishObserver.NOOP;

    /** 发布结果观察者接口。由 OutboxScheduler 实现为 Micrometer 计数。 */
    public interface PublishObserver {
        PublishObserver NOOP = (success, exhausted) -> { };

        void onResult(boolean success, boolean exhausted);
    }

    /** 注入指标观察者。由 OutboxScheduler 在构造后调用。 */
    public void setObserver(PublishObserver observer) {
        this.observer = observer == null ? PublishObserver.NOOP : observer;
    }

    public OutboxPublisherService(OutboxEventMapper outbox, EventPublisher publisher,
                                  PlatformTransactionManager transactionManager,
                                  @Value("${app.repopilot.outbox.lease-seconds:30}") int leaseSeconds,
                                  @Value("${app.repopilot.outbox.max-attempts:8}") int maxAttempts,
                                  @Value("${app.repopilot.outbox.batch-limit:100}") int batchLimit) {
        this.outbox = outbox;
        this.publisher = publisher;
        this.tx = new TransactionTemplate(transactionManager);
        this.leaseSeconds = leaseSeconds;
        this.maxAttempts = maxAttempts;
        this.batchLimit = batchLimit;
    }

    /**
     * 一轮扫描：领取一批、逐条发布、批量回写。
     *
     * <p>返回本轮成功发布的条数，供指标采集。<b>不抛异常</b>——
     * 发布器是后台任务，单条消息的问题不该让整个循环停下来。
     */
    public int scanOnce() {
        if (!publisher.available()) {
            // MQ 不可用不是故障：数据库扫描通道本身就是恢复路径。
            // 这里直接返回，事件留在 PENDING，等 broker 恢复后自然补发。
            log.debug("RabbitMQ 不可用，本轮跳过发布（数据库事件已保留，恢复后自动补发）");
            return 0;
        }
        Instant now = Instant.now();
        List<String> candidates = outbox.listPublishableIds(now, maxAttempts, batchLimit);
        if (candidates.isEmpty()) {
            return 0;
        }
        Map<String, Claim> claims = claimBatch(candidates);
        if (claims.isEmpty()) {
            // 全被别的发布器抢走，或候选查询之后状态已变
            return 0;
        }

        List<Result> results = new ArrayList<>(claims.size());
        for (Claim claim : claims.values()) {
            results.add(new Result(claim, publish(claim)));
        }
        return applyBatch(results);
    }

    /** 发布一条（事务外，纯网络 IO）。异常一律收敛成可重试结果。 */
    private PublishOutcome publish(Claim claim) {
        try {
            // 路由键 ≠ 事件名：事件名是契约（{@code run.ready}），
            // 路由键是拓扑（V3 统一为 {@code task.ready}，让 TTL 队列的死信能回流主队列）。
            // 直接拿 eventType 当路由键会让消息被 broker 退回——发布器把退回当失败，
            // 不会静默丢，但那一整类事件会永远停在 PENDING。
            return publisher.publish(
                    com.repopilot.common.reliability.messaging.RabbitTopology
                            .routingKeyFor(claim.eventType()),
                    claim.envelope());
        } catch (RuntimeException ex) {
            log.warn("发布事件 {} 异常，安排重试: {}", claim.eventId(), ex.getMessage());
            return PublishOutcome.failed("发布异常: " + ex.getMessage());
        }
    }

    /**
     * 批量领取：**一个短事务**里加锁全部候选并写入租约。
     *
     * <p>{@code SKIP LOCKED} 保证同一事件只会被一个发布器抢到；
     * 条件里重新校验租约，避免"候选查询之后被别人抢走"导致两个发布器同时发布。
     * 批内共用同一个 claimToken（见类注释）。
     */
    private Map<String, Claim> claimBatch(List<String> candidates) {
        Instant now = Instant.now();
        String claimToken = Ulid.newId();
        String claimTokenHash = Sha256.ofUtf8(claimToken);
        Instant leaseUntil = now.plusSeconds(leaseSeconds);

        Map<String, Claim> claims = new LinkedHashMap<>();
        Boolean claimed = tx.execute(status -> {
            List<OutboxEvent> locked = outbox.lockPublishableBatch(candidates, now, maxAttempts);
            if (locked.isEmpty()) {
                return false;
            }
            List<String> ids = locked.stream().map(OutboxEvent::getId).toList();
            outbox.claimForPublishBatch(ids, publisher.publisherId(), leaseUntil,
                    claimTokenHash, now);
            for (OutboxEvent event : locked) {
                // 投递的是**原始信封 JSON**：发布器不解释内容，只搬运。
                // 在这里反序列化成对象再序列化一次没有任何收益，却多一次字段丢失的机会
                claims.put(event.getId(), new Claim(event.getId(), event.getEventType(),
                        event.getPayloadJson(), claimTokenHash,
                        event.getRetryCount() == null ? 0 : event.getRetryCount()));
            }
            return true;
        });
        return Boolean.TRUE.equals(claimed) ? claims : Map.of();
    }

    /**
     * 批量回写：**一个事务**里处理整批结果，三种结果对应三种数据库动作。
     *
     * <ul>
     *   <li>确认路由成功 → PUBLISHED（终态）；</li>
     *   <li>失败/退回 → 退避重试，仍是 PENDING；</li>
     *   <li>重试次数已超上限 → FAILED，等待人工重新投递。</li>
     * </ul>
     *
     * <p>指标在事务外记：观测行为不该影响事务语义，也避免观测异常回滚发布结果。
     */
    private int applyBatch(List<Result> results) {
        Instant now = Instant.now();
        List<boolean[]> flags = new ArrayList<>(results.size());
        Integer published = tx.execute(status -> {
            int ok = 0;
            for (Result result : results) {
                Claim claim = result.claim();
                PublishOutcome outcome = result.outcome();
                if (outcome.routed()) {
                    if (outbox.markPublished(claim.eventId(), claim.claimTokenHash(), now) == 1) {
                        ok++;
                    } else {
                        // fencing 挡住了：这条事件的租约已过期并被别人领走。
                        // 不做任何写入——新领取者会重新发布它
                        log.warn("事件 {} 的发布确认被 fencing 拒绝（租约已失效），不标记已发布",
                                claim.eventId());
                    }
                    flags.add(new boolean[]{true, false});
                    continue;
                }

                int attempt = claim.retryCount() + 1;
                if (attempt >= maxAttempts) {
                    if (outbox.markFailedPermanently(claim.eventId(), claim.claimTokenHash(), now) == 1) {
                        log.error("事件 {} 发布重试 {} 次仍失败，置 FAILED 等待人工重新投递。原因: {}",
                                claim.eventId(), attempt, outcome.detail());
                        flags.add(new boolean[]{false, true});
                    } else {
                        flags.add(new boolean[]{false, false});
                    }
                } else {
                    outbox.scheduleRetry(claim.eventId(), claim.claimTokenHash(),
                            now.plus(backoff(attempt - 1)), now);
                    log.warn("事件 {} 发布未成功（{}），稍后重试（第 {}/{} 次）",
                            claim.eventId(), outcome.detail(), attempt, maxAttempts);
                    flags.add(new boolean[]{false, false});
                }
            }
            return ok;
        });
        for (boolean[] flag : flags) {
            observer.onResult(flag[0], flag[1]);
        }
        return published == null ? 0 : published;
    }

    /**
     * 指数退避 + 抖动。
     *
     * <p>抖动是必需的：没有它，一批同时失败的事件会在同一毫秒集体重试，
     * 把刚恢复的 broker 再打垮一次（惊群）。
     */
    private Duration backoff(int attemptNo) {
        long base = Math.min(5L << Math.min(attemptNo, 6), 300L);
        return Duration.ofSeconds(base + jitter.nextInt(5));
    }

    /** 人工重新投递运维入口：FAILED → PENDING，保留同 event_id。 */
    public boolean requeue(String eventId) {
        return outbox.requeueFailed(eventId, Instant.now()) == 1;
    }

    /** PENDING 积压数量：MQ 不可用或发布器停摆时的告警依据。 */
    public long pendingCount() {
        return outbox.countStalePending(Instant.now());
    }

    private record Claim(String eventId, String eventType,
                         com.fasterxml.jackson.databind.JsonNode envelope,
                         String claimTokenHash, int retryCount) {
    }

    private record Result(Claim claim, PublishOutcome outcome) {
    }
}
