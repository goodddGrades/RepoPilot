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
 * <p><b>两层拓扑（V2）</b>：
 * <pre>
 *   发布者 ──► repopilot.events（业务交换机，topic）
 *                 │  binding: run.ready / run.finished / evaluation.ready / experiment.finished
 *                 ▼
 *             业务队列（quorum, durable, DLX→dlx）
 *                 │  消费成功          → basic_ack
 *                 │  可重试失败        → basic_ack（退避交给数据库 next_retry_at）
 *                 │  不可重试失败      → basic_reject(requeue=false)
 *                 ▼
 *             repopilot.events.dlx ──► repopilot.events.dlq（死信队列，quorum, durable）
 * </pre>
 *
 * <p><b>为什么删掉了 broker 侧的 TTL 退避队列（V1 的 3 个 wait 队列 +
 * 重试交换机 + 再发布交换机 + 再发布队列）</b>：
 * <ol>
 *   <li><b>两套退避时钟会打架</b>：任务的重试权威在数据库
 *       （{@code evaluation_runs.next_retry_at} / {@code evaluation_jobs.next_retry_at}），
 *       broker 里再有一套 TTL 队列，运维想回答"这条任务下次什么时候重试"
 *       得同时看 DLQ 深度和数据库字段，而两边的时间互相独立。</li>
 *   <li><b>退避时长无法按失败原因区分</b>：队列 TTL 是队列级参数，
 *       所有进同一档的消息等一样久；而数据库的 {@code next_retry_at}
 *       可以由失败原因算出来（配置错误少等、依赖不可用多等）。</li>
 *   <li><b>消息本来就不是任务</b>：见 {@code repopilot-worker/app/consumer.py} 的说明——
 *       消息只是"该干活了"的唤醒信号，任务在数据库里。
 *       唤醒丢了只是慢一个扫描周期（{@code WorkService.maintain()} 会重新发
 *       {@code *_ready}），所以<b>不需要</b>在 broker 侧保住它。</li>
 *   <li><b>队列数随档位和事件类型膨胀</b>：V1 为了"队列数不随事件类型增长"
 *       加了一层再发布队列，代价是多一次 broker 转发 + 一次消费者处理 +
 *       一套"必须 confirm 才能 ACK"的脆弱顺序。删掉后这段复杂度直接归零。</li>
 * </ol>
 *
 * <p><b>死信队列必须保留</b>：契约错误（非法 JSON、缺字段、未知版本）
 * 重投一万次结果一样。这类消息要<b>留证据</b>让人来看，
 * 而不是"ACK 掉当没发生"——静默丢坏消息是排障时最贵的一类损失。
 *
 * <p><b>队列语义的关键决定</b>：
 * <ul>
 *   <li><b>durable + 消息 persistent</b>：broker 重启后队列和消息都还在。
 *       少任何一半，"已发布"就意味着"可能已丢"。</li>
 *   <li><b>manual ACK</b>：Worker 处理完才 ack。
 *       auto-ack 会在消息刚投递时就确认，Worker 崩溃即丢消息——
 *       而任务还在 QUEUED 状态，看起来一切正常，实际永远不会执行。</li>
 *   <li><b>不用 {@code basic_nack(requeue=true)} 做退避</b>：
 *       requeue 会把消息立刻放回队首，形成"取出→失败→立刻取回"的<b>热循环</b>，
 *       期间一条消息能占住整个消费者。V2 连"带 TTL 的重试队列"也不要了，
 *       退避直接由数据库的 {@code next_retry_at} 表达。</li>
 *   <li><b>DLQ 与业务交换机物理隔离</b>：死信不可能被当成业务消息消费。
 *       业务交换机上没有任何"死信 routing key"的绑定。</li>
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

    /** 执行类事件队列（{@code run.ready} / {@code run.finished}）。 */
    public static final String RUN_QUEUE = "repopilot.run.ready";

    /** 评测类事件队列（{@code evaluation.ready}）。 */
    public static final String EVALUATION_QUEUE = "repopilot.evaluation.ready";

    /** 实验收口事件队列（{@code experiment.finished}）：无消费者也要留存，供排障与重放。 */
    public static final String EXPERIMENT_QUEUE = "repopilot.experiment.finished";

    /** 死信队列：最终无法处理的消息，保留原始信封供人工排查与受控重放。 */
    public static final String DEAD_LETTER_QUEUE = "repopilot.events.dlq";

    /** routing key 就是 eventType——契约里{@code EventEnvelope} 的 eventType 枚举值。 */
    public static final String RK_RUN_READY = "run.ready";
    public static final String RK_EVALUATION_READY = "evaluation.ready";
    public static final String RK_RUN_FINISHED = "run.finished";
    public static final String RK_EXPERIMENT_FINISHED = "experiment.finished";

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
            RK_RUN_READY, RK_EVALUATION_READY, RK_RUN_FINISHED, RK_EXPERIMENT_FINISHED);

    /**
     * 解析消息头 {@code x-retry-tier}：该消息曾被标记为第几档重试。
     *
     * <p>V2 起本项目的 Worker <b>不再产生</b>这个头。保留读取逻辑只为
     * 两个用途：DLQ 里 V1 旧消息的摘要展示，以及测试与运维工具核对历史消息。
     * 首次投递（或 V2 之后的消息）没有这个头，返回 0。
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
     * <p>{@code run.finished} 与 {@code run.ready} 共用执行队列：
     * Worker 关心的是"有活干了"，两种事件都指向 Run 聚合。
     */
    public static String queueFor(String eventType) {
        return switch (eventType) {
            case EventEnvelopeTypes.RUN_READY, EventEnvelopeTypes.RUN_FINISHED -> RUN_QUEUE;
            case EventEnvelopeTypes.EVALUATION_READY -> EVALUATION_QUEUE;
            case EventEnvelopeTypes.EXPERIMENT_FINISHED -> EXPERIMENT_QUEUE;
            default -> null;
        };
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
        public static final String EVALUATION_READY = "evaluation.ready";
        public static final String RUN_FINISHED = "run.finished";
        public static final String EXPERIMENT_FINISHED = "experiment.finished";
    }
}
