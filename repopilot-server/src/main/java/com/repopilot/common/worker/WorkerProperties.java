package com.repopilot.common.worker;

import org.springframework.boot.context.properties.ConfigurationProperties;

import java.time.Duration;
import java.util.List;

/**
 * Worker 协议与租约参数。
 *
 * <p>默认值与 {@code docs/architecture/06-reliability-design.md} 的"默认参数是可配置设计起点"一致：
 * 租约 60 秒、心跳 15 秒、每 Run 最多 2 次尝试、延迟重试 5/30/120 秒三档 + 30 秒保护余量。
 * 硬截止时间独立于续租：续租只能把 {@code lease_until} 推到 {@code deadline_at}，
 * 不能把 {@code deadline_at} 往后挪。
 *
 * <p>这里刻意不使用 {@code @Value} 分散注入：租约、退避、上限是一组相互约束的参数，
 * 集中在一个对象里更容易审查"改了一个忘了另一个"。
 */
@ConfigurationProperties(prefix = "repopilot.worker")
public record WorkerProperties(
        /** Worker Bearer 凭证；为空时内部接口一律拒绝（fail closed）。 */
        String token,
        /** 允许的 workerId 列表（逗号分隔）；为空表示不限制（凭证仍然必须正确）。 */
        String allowedIds,
        /** 租约时长。 */
        Duration lease,
        /** 心跳建议间隔，仅回传给 Worker 用于自检。 */
        Duration heartbeatInterval,
        /** 单次领取上限。 */
        int maxTasksLimit,
        /** 单 Run 最多尝试次数（含首次）。 */
        int maxAttemptsPerRun,
        /**
         * 延迟重试的 3 档时长（对应 broker 上的 3 个 TTL 等待队列）。
         *
         * <p>为什么是"档"而不是"每次算一个退避值"：TTL 是<b>队列级</b>参数，
         * broker 只有三个等待队列，所以要重试的消息必须能落到其中一个。
         * 档位比"精确退避"粗，但它换来的是"无需任何插件、无队头阻塞、
         * 每档积压都能在管理后台直接看到"。
         *
         * <p>顺序即档位：第 1 次重试进第 1 档，第 2 次进第 2 档，
         * 第 3 次及以后停在第 3 档（超出的尝试次数不再需要更长的等待）。
         */
        java.util.List<Duration> retryTiers,
        /**
         * 延迟重试的保护余量：数据库的"不许补发"时间 = 档位时长 + 本余量。
         *
         * <p>为什么需要余量：MQ 的 TTL 倒计时与服务端时钟不可能完全对齐，
         * 再加上消息真正被 Worker 领走还有一次投递往返。若数据库把"可派发时间"
         * 直接设成档位时长，巡逻会在 TTL 即将到期的瞬间抢先补发一条
         * ——同一档里出现两条唤醒，虽不致命（claim 只有一个能赢），
         * 但会让"到底该谁负责"这件事变得没法判断。
         */
        Duration retryGuardMargin,
        /** 单个任务的硬截止时间。 */
        Duration taskDeadline,
        /** 后台扫描（推进 PENDING、回收过期租约）的间隔。 */
        Duration scanInterval,
        /** 是否启用后台扫描；集成测试关闭它，由用例显式调用以消除时序不确定性。 */
        boolean schedulerEnabled,

        /**
         * 巡逻重投的节流窗口：可执行但超过该时长仍无人认领的任务，会被补发一次 MQ 消息。
         *
         * <p>存在的理由：V2 重构后 MQ 只是<b>触发器</b>，数据库才是唯一事实源。
         * 消息丢失、Worker 能力不匹配导致 409、或串行链上一条唤醒没发出去，
         * 都会让任务停在就绪态没有任何人知道。这个巡检把它拉回来。
         *
         * <p>取 30 秒是"最坏延迟"与"重投风暴"的折中：窗口越小收敛越快，
         * 但每次重投都会产生一条 MQ 消息，窗口太小会让不可执行的任务反复空转。
         */
        Duration redispatchStale,
        /** 每轮巡逻最多重投多少个任务（Run 与 Job 各自计）。 */
        Integer redispatchBatch
) {

    public WorkerProperties {
        token = token == null ? "" : token;
        allowedIds = allowedIds == null ? "" : allowedIds;
        lease = lease == null ? Duration.ofSeconds(60) : lease;
        heartbeatInterval = heartbeatInterval == null ? Duration.ofSeconds(15) : heartbeatInterval;
        maxTasksLimit = maxTasksLimit <= 0 ? 10 : maxTasksLimit;
        maxAttemptsPerRun = maxAttemptsPerRun <= 0 ? 2 : maxAttemptsPerRun;
        retryTiers = retryTiers == null || retryTiers.isEmpty()
                ? com.repopilot.common.reliability.messaging.RabbitTopology.RETRY_TIERS.stream()
                        .map(com.repopilot.common.reliability.messaging.RabbitTopology.RetryTier::ttl)
                        .toList()
                : List.copyOf(retryTiers);
        // 档位时长同时出现在两处：broker 的 x-message-ttl（拓扑常量）与数据库的
        // "不许补发"时间（本配置）。两者一旦不一致，"窗口内不补发"这条不变量
        // 就静默失效——巡逻会在 TTL 到期前抢先补发，同一档里出现两条唤醒。
        // 这里选择**启动期硬失败**而不是记一条警告：
        // 配置看起来生效但实际不生效，是这类问题里最难查的一种。
        assertMatchesTopology(retryTiers);
        retryGuardMargin = retryGuardMargin == null ? Duration.ofSeconds(30) : retryGuardMargin;
        taskDeadline = taskDeadline == null ? Duration.ofMinutes(10) : taskDeadline;
        scanInterval = scanInterval == null ? Duration.ofSeconds(2) : scanInterval;
        redispatchStale = redispatchStale == null ? Duration.ofSeconds(30) : redispatchStale;
        redispatchBatch = redispatchBatch == null || redispatchBatch <= 0 ? 100 : redispatchBatch;
    }

    /**
     * 第 {@code attemptNo} 次尝试失败后该等多久（档位时长）。
     *
     * <p>尝试次数超过档位数时停用最后一档：3 次以上的重试等待 120 秒
     * 已经足够，再往后档位没有意义（也没有第 4 个队列）。
     */
    public Duration retryTierDelay(int attemptNo) {
        int index = Math.min(Math.max(attemptNo, 1), retryTiers.size()) - 1;
        return retryTiers.get(index);
    }

    /** 第 {@code attemptNo} 次失败对应的档位序号（1 起），用于消息头 {@code x-retry-tier}。 */
    public int retryTier(int attemptNo) {
        return Math.min(Math.max(attemptNo, 1), retryTiers.size());
    }

    /** 解析白名单；空白项被忽略。 */
    public List<String> allowedWorkerIds() {
        if (allowedIds.isBlank()) {
            return List.of();
        }
        return java.util.Arrays.stream(allowedIds.split(","))
                .map(String::trim)
                .filter(s -> !s.isEmpty())
                .toList();
    }

    /**
     * 配置的档位必须与 broker 上的等待队列一一对应（档数、顺序、时长都相同）。
     *
     * <p><b>为什么是启动期硬失败</b>：{@code x-message-ttl} 是队列级参数，
     * 由 {@code RabbitTopology.RETRY_TIERS} 写死（见声明器类注释：
     * 允许运维改队列参数会让滚动发布期间新旧实例声明出不同实体而启动失败）。
     * 于是"档位时长"只有两个合法来源，且必须相等：
     * <ul>
     *   <li>broker：消息实际等多久；</li>
     *   <li>本配置：数据库的 {@code next_retry_at} 在此基础上加保护余量。</li>
     * </ul>
     * 两者不一致的后果不是报错，而是<b>静默失去那条不变量</b>——
     * 巡逻会在 TTL 到期前抢先补发，同一档里出现两条唤醒，
     * 而日志上一切正常。这类"配置看着生效、实际没生效"最难查，
     * 所以宁可启动失败。要改档位请同时改 {@code RETRY_TIERS} 并迁移队列。
     */
    private static void assertMatchesTopology(List<Duration> configured) {
        var topology = com.repopilot.common.reliability.messaging.RabbitTopology.RETRY_TIERS;
        if (configured.size() != topology.size()) {
            throw new IllegalStateException(String.format(
                    "repopilot.worker.retry-tiers 有 %d 档，但 broker 拓扑只有 %d 个 TTL 等待队列；"
                            + "档位与队列必须一一对应", configured.size(), topology.size()));
        }
        for (int i = 0; i < configured.size(); i++) {
            long configuredMillis = configured.get(i).toMillis();
            long topologyMillis = topology.get(i).ttlMillis();
            if (configuredMillis != topologyMillis) {
                throw new IllegalStateException(String.format(
                        "repopilot.worker.retry-tiers[%d] = %dms，而队列 %s 的 x-message-ttl = %dms；"
                                + "两者不一致会让巡逻在 TTL 到期前抢先补发（同一档出现两条唤醒）。"
                                + "要改档位请同时修改 RabbitTopology.RETRY_TIERS 并迁移队列",
                        i, configuredMillis, topology.get(i).queue(), topologyMillis));
            }
        }
    }
}
