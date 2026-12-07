package com.repopilot.common.reliability.messaging;

/**
 * RabbitMQ 拓扑的<b>单一来源</b>（TASK-013，V2 重构精简为两层）。
 *
 * <p>TASK-011 只定义了事件信封，没声明任何拓扑，于是发布器把消息发到
 * default exchange（{@code exchange=""}）+ 路由键 {@code run.ready}，
 * broker 上没有同名队列，该消息被退回，日志里留下
 * {@code NOT_FOUND - no exchange 'run.ready'}。更糟的是：如果发布器当时没开
 * {@code mandatory}，这次失败会<b>完全静默</b>——日志显示"发布成功"，
 * 而没有任何消费者会收到。契约 {@code docs/architecture/05-event-contract.md}
 * 早就写明了 {@code repopilot.events} topic 交换机，是实现没跟上契约。
 *
 * <p><b>为什么用常量类而不是 Spring AMQP 的声明式配置</b>：
 * {@code @Configuration} + {@code Declarables} 需要 Spring 上下文，
 * 而集成测试要能在"用故障注入替身"和"用真实 broker"两种模式下复用同一份定义。
 * 纯常量让 {@link RabbitTopologyDeclarer} 在两种模式下都能工作，
 * 测试也能直接断言"声明了什么"。
 *
 * <p><b>拓扑（V3：一题一任务 + 原生 3 档延迟重试）</b>：
 * <pre>
 *   发布者 ──► repopilot.events（业务交换机，topic）
 *                 │  binding: task.ready / run.finished / experiment.finished
 *                 ▼
 *              repopilot.tasks（主任务队列，quorum, durable, DLX→dlx）
 *                 │  抢占成功          → basic_ack
 *                 │  可重试失败        → Worker 把持久化消息投到 retry.Ns，再 ACK 原消息
 *                 │  不可重试失败      → basic_reject(requeue=false)
 *                 ▼
 *              repopilot.retry.wait.5s / .30s / .120s（quorum, x-message-ttl）
 *                 │  TTL 到期 → x-dead-letter-exchange=repopilot.events
 *                 │             x-dead-letter-routing-key=task.ready
 *                 ▼（broker 自己吐回主队列，无需 republish 交换机/队列，也无需人工转发）
 *              repopilot.tasks
 *
 *   repopilot.tasks / repopilot.retry.* / 留档队列 ──reject──► repopilot.events.dlx
 *                                                              └─► repopilot.events.dlq
 * </pre>
 *
 * <p><b>V3 为什么把 broker 侧 TTL 退避装回来</b>（V2 曾整段删掉，理由见下）：
 * 关键在于"谁来等"。V2 的退避靠数据库 {@code next_retry_at} + 巡逻补发，
 * 于是"下次什么时候重试"只有一个答案，但那意味着<b>任何一次重试都不少于一个巡逻窗口</b>，
 * 而且巡逻要对每个等待中的任务做一次扫描 + 一次发布。
 * V3 把等待放进 3 个固定档位的 TTL 队列之后：
 * <ol>
 *   <li><b>等待变成 broker 的事</b>：TTL 到期自动回流，零扫描、零额外发布；</li>
 *   <li><b>档位是队列级参数，不存在队头阻塞</b>：同一档里的消息等一样久，
 *       3 个队列就是 3 种时长，不需要按消息算 TTL；</li>
 *   <li><b>仍然只有一个权威答案</b>：数据库的 {@code next_retry_at} 被明确定义为
 *       "延迟窗口的保护时限"（档位时长 + 30 秒余量），巡逻只在它到期之后
 *       才允许补发（见 {@code listRedispatchCandidates}）。两套时钟不再打架，
 *       因为它们的职责被划死了：<b>窗口内归 MQ，窗口外归数据库</b>。</li>
 * </ol>
 *
 * <p><b>V2 当时的删法为什么对、对 V3 为什么不再对</b>：V2 删的是
 * "retry.v2 交换机 + 3 个等待队列 + republish 交换机 + 再发布队列 + 消费者改键转发"
 * 这一整套四层结构，那套的代价是多一次 broker 转发、多一次消费、以及
 * "必须先 confirm 才能 ACK"的脆弱顺序。V3 保留了其中唯一有价值的部分
 * （队列级 TTL + 死信回流），删掉了 republish 二传手：TTL 到期直接按
 * {@code x-dead-letter-routing-key=task.ready} 回到主队列。
 *
 * <p><b>死信队列必须保留</b>：契约错误（非法 JSON、缺字段、未知版本）
 * 重投一万次结果一样。这类消息要<b>留证据</b>让人来看，
 * 而不是"ACK 掉当没发生"——静默丢坏消息是排障时最贵的一类损失。
 *
 * <p><b>队列语义的关键决定</b>：
 * <ul>
 *   <li><b>durable + 消息 persistent</b>：broker 重启后队列和消息都还在。</li>
 *   <li><b>manual ACK</b>：Worker 处理完才 ack。auto-ack 会在消息刚投递时就确认，
 *       Worker 崩溃即丢消息——而任务还在 QUEUED，看起来一切正常，实际永远不会执行。</li>
 *   <li><b>不用 {@code basic_nack(requeue=true)} 做退避</b>：requeue 会把消息
 *       立刻放回队首，形成"取出→失败→立刻取回"的热循环，期间一条消息能占住整个消费者。</li>
 *   <li><b>DLQ 与业务交换机物理隔离</b>：死信不可能被当成业务消息消费。</li>
 * </ul>
 */
public final class RabbitTopology {

    private RabbitTopology() {
    }

    /** 业务事件 topic 交换机：发布者只发到这里，由 binding 分发到各队列。 */
    public static final String EVENTS_EXCHANGE = "repopilot.events";

    /**
     * 死信交换机：与业务交换机<b>分开</b>。
     *
     * <p>分开的理由：如果 DLX 和业务交换机是同一个，运维时"误把 DLQ 绑回业务交换机"
     * 就会立刻造成死信消息回流到业务队列。物理隔离让这种误操作在声明层就不可能。
     */
    public static final String DLX_EXCHANGE = "repopilot.events.dlx";

    // ---------------------------------------------------------------------
    // DLQ 诊断头
    // ---------------------------------------------------------------------

    /**
     * 消息头：历史退避档位（V1 的 {@code retry.tN} 机制留下的标记）。
     *
     * <p><b>V2 起 Worker 不再产生这个头</b>——退避改由数据库
     * {@code next_retry_at} 表达，broker 侧没有"第几档"的概念了。
     * 常量仍然保留，因为：
     * <ol>
     *   <li>DLQ 里可能还躺着 V1 时期的旧消息，死信摘要要能把它们显示出来；</li>
     *   <li>删掉常量就得同时改 {@code DeadLetterSummary} 的字段，
     *       而那是一个已经写进运维手册的响应结构。</li>
     * </ol>
     */
    public static final String HEADER_RETRY_TIER = "x-retry-tier";

    /** 消息头：首次失败的 ISO 时间戳（消费者可选附带，用于 DLQ 摘要）。 */
    public static final String HEADER_FIRST_FAILED_AT = "x-first-failed-at";

    /** 消息头：最近一次失败的原因（截断后，不含载荷）。 */
    public static final String HEADER_LAST_ERROR = "x-last-error";

    /** 主任务队列（{@code run.ready} 投递键为 {@link #RK_TASK_READY}）。 */
    public static final String RUN_QUEUE = "repopilot.tasks";

    /** 实验收口事件队列（{@code experiment.finished}）：无消费者也要留存，供排障与重放。 */
    public static final String EXPERIMENT_QUEUE = "repopilot.experiment.finished";

    /** 死信队列：最终无法处理的消息，保留原始信封供人工排查与受控重放。 */
    public static final String DEAD_LETTER_QUEUE = "repopilot.events.dlq";

    /**
     * 主任务队列的投递键。
     *
     * <p><b>为什么它不叫 {@code run.ready}</b>：事件名与投递键是两件事。
     * 事件名回答"发生了什么"（{@code run.ready}，写进信封、是契约的一部分，改它等于改契约）；
     * 投递键回答"投给谁"（拓扑的一部分）。V3 只剩一个任务队列，投递键统一成
     * {@code task.ready}，见 {@link #routingKeyFor(String)}。
     *
     * <p>更硬的理由来自 AMQP 本身：TTL 等待队列到期时，
     * {@code x-dead-letter-routing-key} 只能是<b>一个写死的字符串</b>，
     * 无法表达"沿用原事件的类型"。若主队列按事件名绑定，
     * 3 个档位的死信回流就得为每种事件类型各绑一次键。
     */
    public static final String RK_TASK_READY = "task.ready";

    public static final String RK_RUN_READY = "run.ready";
    public static final String RK_RUN_FINISHED = "run.finished";
    public static final String RK_EXPERIMENT_FINISHED = "experiment.finished";

    /**
     * 3 档延迟重试等待队列（原生 TTL + 死信回流，不装任何插件）。
     *
     * <p>为什么是"3 个固定档位"而不是"每条消息各自 TTL"：AMQP 只有<b>队列级</b>
     * {@code x-message-ttl}。把不同 TTL 的消息塞进同一个队列，先到期的消息会被
     * 后到期的堵在后面——这就是队头阻塞。3 个档位让同一档里的消息等一样久，
     * 互相之间不会挡住对方。
     *
     * <p>为什么到期的死信<b>直接回流主队列</b>：TTL 队列的
     * {@code x-dead-letter-exchange=repopilot.events} +
     * {@code x-dead-letter-routing-key=task.ready} 让 broker 自己把消息送回
     * {@code repopilot.tasks}，不需要 V1 那个 republish 交换机 + 再发布队列
     * + 消费者改键转发的四层结构（那套还要"必须先 confirm 才能 ACK"的脆弱顺序）。
     *
     * <p>实测事实（2026-12，RabbitMQ 3.13.7 + quorum 队列）：TTL 到期回流后
     * 消息头 {@code x-retry-tier} <b>被保留</b>，因此档位能在多次重试之间递增；
     * {@code x-death} 会记录每一跳，可作排障证据。
     */
    public record RetryTier(int tier, String queue, String routingKey, long ttlMillis) {

        /** 档位时长的可读形式（日志与测试断言用）。 */
        public String ttlText() {
            return (ttlMillis / 1000) + "s";
        }

        /** 档位时长（配置校验用：数据库侧的保护时限必须由它算出来）。 */
        public java.time.Duration ttl() {
            return java.time.Duration.ofMillis(ttlMillis);
        }
    }

    /** 3 档等待队列的定义：档位 → 队列名 → 投递键 → TTL。 */
    public static final java.util.List<RetryTier> RETRY_TIERS = java.util.List.of(
            new RetryTier(1, "repopilot.retry.wait.5s", "retry.5s", 5_000L),
            new RetryTier(2, "repopilot.retry.wait.30s", "retry.30s", 30_000L),
            new RetryTier(3, "repopilot.retry.wait.120s", "retry.120s", 120_000L));

    /** 按档位取定义；越界时夹到最后一档（4 次以上的重试等 120 秒已经足够）。 */
    public static RetryTier retryTier(int tier) {
        int index = Math.min(Math.max(tier, 1), RETRY_TIERS.size()) - 1;
        return RETRY_TIERS.get(index);
    }

    /** 这些键是"延迟重试"专用：主队列<b>不</b>直接绑它们，只由 TTL 队列声明时引用。 */
    public static java.util.List<String> retryRoutingKeys() {
        return RETRY_TIERS.stream().map(RetryTier::routingKey).toList();
    }

    /**
     * DLQ 的 routing key <b>就是原来的 routing key</b>（不加工前缀）。
     *
     * <p><b>为什么不用 {@code dead.} 前缀</b>：AMQP 的
     * {@code basic.reject}/{@code basic.nack} <b>无法指定死信 routing key</b>
     * ——死信消息沿用原消息的 routing key（改写只能靠
     * {@code basic.publish} 的 {@code CC} 头，而 reject 路径没有这个能力）。
     * 所以只要队列设了 {@code x-dead-letter-exchange}，死信就必然以
     * {@code run.ready} 这样的原始 key 到达 DLX。
     *
     * <p>于是 DLQ 只能绑定<b>全部</b>业务 routing key。若用 {@code dead.*} 绑定，
     * 死信会被 DLX 收到但<b>匹配不到任何队列</b>，然后被 broker 直接丢弃——
     * 表现是"日志显示已拒绝、DLQ 里什么都没有"，这是最难排查的一类静默故障。
     * 本实现第一版就是这样写的，实测死信全部消失。
     */
    public static final String DLQ_PREFIX = "";

    /** DLQ 需要绑定的全部 routing key（死信沿用原 key）。 */
    public static final java.util.List<String> DEAD_LETTER_KEYS = java.util.List.of(
            RK_TASK_READY, RK_RUN_FINISHED, RK_EXPERIMENT_FINISHED,
            "retry.5s", "retry.30s", "retry.120s");

    /**
     * 解析消息头 {@code x-retry-tier}：该消息曾被标记为第几档重试。
     *
     * <p>V3 起这个头由 Worker 在重投延迟队列时写入，TTL 到期死信回流后
     * 被 broker 原样保留（实测 3.13.7 行为），于是下一次失败可以据此进下一档。
     * 首次投递没有这个头，返回 0。
     */
    public static int retryTierOf(java.util.Map<String, Object> headers) {
        if (headers == null) {
            return 0;
        }
        Object raw = headers.get(HEADER_RETRY_TIER);
        if (raw == null) {
            return 0;
        }
        if (raw instanceof Number number) {
            return number.intValue();
        }
        try {
            return Integer.parseInt(raw.toString().trim());
        } catch (NumberFormatException ex) {
            return 0;
        }
    }

    public static String deadLetterRoutingKey(String originalRoutingKey) {
        // 原样返回：AMQP 的 reject 路径无法改写死信 routing key。
        return originalRoutingKey;
    }

    /**
     * 该事件类型应该投递到哪个业务队列。
     *
     * <p>只有 {@code run.ready} 会让 Worker 干活，因此它进主任务队列；
     * {@code run.finished} 与 {@code experiment.finished} 属于"记录类事件"，
     * 进留档队列（没有消费者，留在 broker 里给排障与重放用）。
     */
    public static String queueFor(String eventType) {
        return switch (eventType) {
            case EventEnvelopeTypes.RUN_READY -> RUN_QUEUE;
            case EventEnvelopeTypes.RUN_FINISHED, EventEnvelopeTypes.EXPERIMENT_FINISHED ->
                    EXPERIMENT_QUEUE;
            default -> null;
        };
    }

    /**
     * 事件类型 → 投递用的 routing key。
     *
     * <p><b>为什么事件名与投递键要分开</b>：事件名写进信封、是契约的一部分
     * （{@code docs/contracts/event-envelope.schema.json} 的 enum），
     * 改它等于改契约、改历史数据、改监控口径；而"投给哪个队列"纯属拓扑。
     * V3 只剩一个任务队列，投递键统一为 {@link #RK_TASK_READY}，
     * 这样 TTL 等待队列的死信回流（只能写死一个 routing key）才能成立。
     *
     * <p>发布器拿它当 routing key，{@link #queueFor} 与之保持一致：
     * 两张表不一致的表现是"消息被 broker 退回"，而发布器把退回当失败（不会静默丢）。
     */
    public static String routingKeyFor(String eventType) {
        return EventEnvelopeTypes.RUN_READY.equals(eventType) ? RK_TASK_READY : eventType;
    }

    /**
     * 事件类型常量（与 {@code event-envelope.schema.json} 的 enum 逐一对应）。
     *
     * <p>刻意不在这里依赖 {@code EventEnvelope}：那个类属于事件信封语义，
     * 而这里是 AMQP 拓扑命名；两者会有意保持一致但不应互相依赖，
     * 否则改信封结构就会牵动拓扑。
     */
    public static final class EventEnvelopeTypes {
        private EventEnvelopeTypes() {
        }

        public static final String RUN_READY = "run.ready";
        public static final String RUN_FINISHED = "run.finished";
        public static final String EXPERIMENT_FINISHED = "experiment.finished";
    }
}
