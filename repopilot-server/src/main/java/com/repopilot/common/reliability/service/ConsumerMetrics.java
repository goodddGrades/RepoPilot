package com.repopilot.common.reliability.service;

import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/**
 * 消费侧的观测计数（TASK-013-E）。
 *
 * <p><b>为什么用"回调上报"而不是"消费者轮询数据库"</b>：
 * 消费结果的<b>真相在消费者进程里</b>——它知道一条消息是 ACK 了、
 * 被跳过了还是进了死信。后端数据库看不到这些：
 * 一条被 reject 进 DLQ 的消息在 {@code outbox_events} 里仍然是
 * {@code PUBLISHED}（发布确实成功了），而业务表里可能一条副作用都没有
 * （它压根没走到 {@code claim-one} 那一步）。
 *
 * <p>所以后端只能从"死信队列深度"这类外部信号推断，
 * 而消费者报上来的计数是精确的。两个来源都要有：
 * <ul>
 *   <li>后端侧：队列深度、DLQ 深度（外部可观测，不依赖消费者在线）；</li>
 *   <li>消费者侧：成功/失败/死信的精确计数（依赖消费者上报）。</li>
 * </ul>
 *
 * <p><b>V2 起没有"重试"计数器了</b>：broker 侧的 TTL 退避拓扑被整体删除，
 * 消费失败只剩两个结局——ACK（消息已被消费，退避由数据库
 * {@code next_retry_at} 负责）或 reject 进 DLQ（契约错误，需人工介入）。
 * 因此计数收敛为 {@code consumed / failed / dead_lettered / duplicate / rejected /
 * deferred / held}，与消费者侧的不变量
 * {@code delivered == acked + dead_lettered + reject_failed + held} 对齐。
 *
 * <p><b>为什么计数是无方向的累计值而不是速率</b>：
 * Micrometer 的 {@code Counter} 语义是"单调递增的事件数"，
 * 速率由监控系统（Prometheus 的 {@code rate()}）负责计算。
 * 在应用里自己算速率，等于把采样窗口的语义硬编码进业务代码。
 */
@Component
public class ConsumerMetrics {

    private static final Logger log = LoggerFactory.getLogger(ConsumerMetrics.class);

    private final Counter consumedCounter;
    private final Counter failedCounter;
    private final Counter deadLetteredCounter;
    private final Counter duplicateCounter;
    private final Counter rejectedCounter;
    private final Counter deferredCounter;
    private final Counter heldCounter;

    public ConsumerMetrics(MeterRegistry registry) {
        this.consumedCounter = Counter.builder("repopilot.consumer.consumed")
                .description("消费成功并 ACK 的消息数").register(registry);
        this.failedCounter = Counter.builder("repopilot.consumer.failed")
                .description("消费失败的消息数（不论是否可重试）").register(registry);
        this.deadLetteredCounter = Counter.builder("repopilot.consumer.dead_lettered")
                .description("进入死信队列的消息数：需要人工介入").register(registry);
        this.duplicateCounter = Counter.builder("repopilot.consumer.duplicate")
                .description("重复投递的消息数。V2 起恒为 0：Inbox 删掉后，"
                        + "重复由 claim-one 的条件更新在副作用入口吸收，"
                        + "消费者不再有\"识别出重复\"这个动作")
                .register(registry);
        this.rejectedCounter = Counter.builder("repopilot.consumer.rejected")
                .description("拒绝动作本身失败的消息数：消息将由 broker 重投").register(registry);
        this.deferredCounter = Counter.builder("repopilot.consumer.deferred")
                .description("可重试失败但已 ACK 的消息数：退避由数据库 next_retry_at 负责")
                .register(registry);
        this.heldCounter = Counter.builder("repopilot.consumer.held")
                .description("因本地队列满而故意不确认的消息数（背压）").register(registry);
    }

    /**
     * 上报一次消费结果。
     *
     * <p>参数是<b>本轮的增量</b>而不是累计值：调用方手里通常只有增量
     * （本轮处理了几条），累计值的差分由上报方自己负责。
     *
     * @param consumed    本轮成功处理并 ACK 的条数
     * @param failed      本轮处理失败的条数
     * @param deadLettered 本轮进入死信的条数
     * @param duplicate   本轮被判定为重复投递的条数（V2 起恒为 0，见指标描述）
     * @param rejected    本轮拒绝动作失败的条数
     * @param deferred    本轮"可重试失败但已 ACK"的条数（``consumed`` 的子集）
     * @param held        本轮因本地队列满而故意不确认的条数（背压）
     *
     * <p>{@code deferred} 与 {@code held} 是两个不同的东西，别混：
     * 前者是"消息已经被确认，退避交给数据库"，后者是"消息故意留着不确认"。
     * 两者的告警含义完全相反——{@code deferred} 涨说明后端抖过，
     * {@code held} 涨说明 Worker 消费能力不够。
     */
    public void record(int consumed, int failed, int deadLettered,
                       int duplicate, int rejected, int deferred, int held) {
        add(consumedCounter, consumed);
        add(failedCounter, failed);
        add(deadLetteredCounter, deadLettered);
        add(duplicateCounter, duplicate);
        add(rejectedCounter, rejected);
        add(deferredCounter, deferred);
        add(heldCounter, held);
    }

    private void add(Counter counter, int delta) {
        if (delta > 0) {
            counter.increment(delta);
        }
    }

    /**
     * 注册 DLQ 深度 gauge。
     *
     * <p><b>为什么 DLQ 深度比"死信总数"更该被盯</b>：
     * 死信总数是累计的，只会增长；DLQ 深度是<b>当前存量</b>，
     * 它下降只可能因为有人真的处理掉了死信。
     * 一个只看累计数的告警，在第一次故障之后就永远处于触发状态，
     * 于是真正的新故障反而被淹没。
     */
    public void registerDeadLetterDepthGauge(MeterRegistry registry,
                                             java.util.function.IntSupplier supplier) {
        Gauge.builder("repopilot.consumer.dlq.depth", supplier, s -> s.getAsInt())
                .description("死信队列当前存量：需要人工排查或重放")
                .register(registry);
    }

    /**
     * 注册消费延迟 gauge。
     *
     * <p>延迟来自"发布确认 → 消费者登记"的时间差。
     * 它比"消费者处理耗时"更能反映链路健康：
     * 处理耗时长说明 Worker 慢，延迟高说明<b>消息在链路里排了队</b>。
     */
    public void registerDeliveryLatencyGauge(MeterRegistry registry, String name,
                                             String description,
                                             java.util.function.DoubleSupplier supplier) {
        Gauge.builder(name, supplier, s -> s.getAsDouble())
                .description(description)
                .register(registry);
    }

    /** 供测试与排障查看当前注册的消费指标名，避免"指标名写错了但没人发现"。 */
    public static java.util.List<String> metricNames() {
        return java.util.List.of(
                "repopilot.consumer.consumed",
                "repopilot.consumer.failed",
                "repopilot.consumer.dead_lettered",
                "repopilot.consumer.duplicate",
                "repopilot.consumer.rejected",
                "repopilot.consumer.deferred",
                "repopilot.consumer.held");
    }
}
