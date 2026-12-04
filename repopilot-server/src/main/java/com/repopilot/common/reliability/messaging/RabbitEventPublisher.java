package com.repopilot.common.reliability.messaging;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.repopilot.common.hash.Sha256;
import com.repopilot.common.id.Ulid;
import com.rabbitmq.client.AMQP;
import com.rabbitmq.client.ReturnListener;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.amqp.core.Message;
import org.springframework.amqp.core.MessageProperties;
import org.springframework.amqp.rabbit.connection.Connection;
import org.springframework.amqp.rabbit.connection.ConnectionFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.context.annotation.Primary;
import org.springframework.stereotype.Component;

import java.nio.charset.StandardCharsets;
import java.util.Map;
import java.util.concurrent.atomic.AtomicReference;

/**
 * RabbitMQ 事件发布实现。
 *
 * <p>三件事必须同时成立，"发布成功"才有意义：
 * <ul>
 *   <li><b>持久化消息</b>（{@code deliveryMode=PERSISTENT}）+
 *       <b>durable 队列</b>：broker 重启后消息还在；</li>
 *   <li><b>publisher confirms</b>：等 broker 明确说"收到了"；</li>
 *   <li><b>mandatory + return</b>：路由不到任何队列时 broker 会退回。
 *       没有这一项，{@code publish()} 返回成功但没有任何消费者会收到——
 *       拓扑配错时的经典静默故障。</li>
 * </ul>
 *
 * <p><b>单连接 + 单 confirm 通道</b>（V2 重构 Step 2）：原实现每条消息都
 * {@code createConnection()} + {@code createChannel()}，并且 {@code available()}
 * 每次探测还要再建一次连接——一秒钟一轮发布循环就是每秒一次 TCP 握手 + SASL 认证。
 * 现在复用一条长连接与一个 confirm 通道，逐条 {@code waitForConfirms} 保持
 * "每条消息的确认结果只属于它自己"的语义：串行发布 + 通道级 confirm 队列，
 * 不存在两条消息的 ack/nack 串台。
 *
 * <p><b>代价与边界</b>：发布被 {@code synchronized} 串行化。这是刻意的——
 * 发布循环本来就是单线程批处理，串行换来"confirm 归属明确"。
 * 若将来需要并行发布，正确做法是每条线程一个通道（channel 不是线程安全的），
 * 而不是把 confirm 监听器换成共享回调。
 *
 * <p><b>关于 confirm 丢失</b>：confirm 超时不代表 broker 没收到，这是"不确定"不是"失败"。
 * {@link PublishOutcome#uncertain} 让 Outbox 保留 PENDING 并重试，于是可能出现重复投递
 * ——消费端按事件 ID 去重，本实现不宣称恰好一次。
 * 也<b>不用 publisher confirm 推断 Agent 是否完成</b>。
 *
 * <p><b>exchange 不能传空字符串</b>：{@code ""} 是 default exchange，
 * 它按<b>队列名</b>精确匹配 routing key。路由键是 eventType（如 {@code run.ready}），
 * 于是 broker 会去找叫 "run.ready" 的队列，找不到就报
 * {@code NOT_FOUND - no exchange 'run.ready'}——TASK-011 就是这样让所有事件卡在 PENDING 的。
 * 正确做法是发到 {@link RabbitTopology#EVENTS_EXCHANGE}，由 binding 分发到队列。
 *
 * <p><b>为什么是本bean 而不是共享 RabbitTemplate</b>：
 * {@code matchIfMissing} 让它在没有显式配置时生效；而当配置指向别的实现
 * （如故障注入替身）时 {@code havingValue} 不匹配，本 bean 不注册——
 * 这样两个实现不会同时成为 {@code @Primary}，也不会出现"两个候选"的启动失败。
 */
@Component
@Primary
@ConditionalOnProperty(name = "repopilot.outbox.publisher", havingValue = "rabbit",
        matchIfMissing = true)
public class RabbitEventPublisher implements EventPublisher {

    private static final Logger log = LoggerFactory.getLogger(RabbitEventPublisher.class);

    /** 确认等待上限。超过则判为 unknown（可能已送达），交给重试与去重。 */
    private static final long CONFIRM_TIMEOUT_MS = 5_000L;

    /** 可用性探测的缓存窗口：发布循环每秒问一次，没必要每次都建连接。 */
    private static final long PROBE_TTL_NANOS = 5_000_000_000L;

    private final ConnectionFactory connectionFactory;
    private final ObjectMapper objectMapper;
    private final String publisherId;
    private final String exchange;

    /** 所有通道操作都在这把锁内：channel 不是线程安全的，confirm 归属也依赖串行。 */
    private final Object lock = new Object();
    private Connection sharedConnection;
    private com.rabbitmq.client.Channel sharedChannel;
    /** 最近一次发布被 broker 退回的原因；每次发布前清空。仅在锁内读写。 */
    private String lastReturn;
    private long probeAtNanos;
    private boolean probeResult;

    public RabbitEventPublisher(ConnectionFactory connectionFactory, ObjectMapper objectMapper,
                                @Value("${repopilot.rabbitmq.events-exchange:"
                                        + RabbitTopology.EVENTS_EXCHANGE + "}") String exchange) {
        this.connectionFactory = connectionFactory;
        this.objectMapper = objectMapper;
        this.exchange = exchange;
        this.publisherId = "rabbit-" + Ulid.newId();
    }

    @Override
    public String publisherId() {
        return publisherId;
    }

    /**
     * 可用性探测（带 5 秒缓存）。
     *
     * <p>原实现每次调用都 {@code createConnection()}——发布循环 1 秒一轮，
     * 等于每秒一次完整握手。这里改为复用长连接并缓存结果：
     * 真正的失败会在 {@link #publish} 里以 {@code PublishOutcome} 返回，
     * 探测只负责"要不要跳过这一轮"，不需要精确到毫秒。
     */
    @Override
    public boolean available() {
        long now = System.nanoTime();
        if (now - probeAtNanos < PROBE_TTL_NANOS) {
            return probeResult;
        }
        synchronized (lock) {
            now = System.nanoTime();
            if (now - probeAtNanos < PROBE_TTL_NANOS) {
                return probeResult;
            }
            boolean ok;
            try {
                ok = channelLocked().isOpen();
            } catch (RuntimeException | java.io.IOException ex) {
                log.debug("RabbitMQ 不可用: {}", ex.getMessage());
                ok = false;
                closeQuietly();
            }
            probeResult = ok;
            probeAtNanos = System.nanoTime();
            return ok;
        }
    }

    /**
     * 取（必要时重建）共享通道。
     *
     * <p>断线后必须重建：channel 与 connection 都是"一次故障就永久失效"的对象，
     * 捕获异常后继续用旧 channel 只会让每一轮都失败。
     */
    private com.rabbitmq.client.Channel channelLocked() throws java.io.IOException {
        if (sharedConnection == null || !sharedConnection.isOpen()) {
            closeQuietly();
            sharedConnection = connectionFactory.createConnection();
            sharedChannel = null;
        }
        if (sharedChannel == null || !sharedChannel.isOpen()) {
            sharedChannel = sharedConnection.createChannel(false);
            sharedChannel.addReturnListener((ReturnListener) (message, replyCode, replyText,
                                                              ex, returnedKey, props) ->
                    lastReturn = "replyCode=" + replyCode + " replyText=" + replyText);
            sharedChannel.confirmSelect();
        }
        return sharedChannel;
    }

    private void closeQuietly() {
        try {
            if (sharedChannel != null && sharedChannel.isOpen()) {
                sharedChannel.close();
            }
        } catch (Exception ignored) {
            // 关闭失败无需处理：下面还会丢弃引用
        }
        try {
            if (sharedConnection != null && sharedConnection.isOpen()) {
                sharedConnection.close();
            }
        } catch (Exception ignored) {
            // 同上
        }
        sharedChannel = null;
        sharedConnection = null;
    }

    @Override
    public PublishOutcome publish(String routingKey, JsonNode envelope) {
        byte[] body;
        try {
            body = objectMapper.writeValueAsBytes(envelope);
        } catch (Exception ex) {
            // 序列化失败是**永久错误**：重试多少次结果都一样，必须靠有限重试收敛到 FAILED
            return PublishOutcome.failed("信封序列化失败: " + ex.getMessage());
        }

        String eventId = envelope.path("eventId").asText(Ulid.newId());
        AMQP.BasicProperties properties = buildProperties(envelope, body, eventId);

        synchronized (lock) {
            try {
                com.rabbitmq.client.Channel channel = channelLocked();
                // 逐条清空上一次的退回原因：串行发布保证它只可能属于本条消息
                lastReturn = null;
                // mandatory=true：路由不到队列时 broker 退回而不是默默丢弃。
                //
                // exchange 必须是 repopilot.events，而不是空字符串：
                // 传"" 是发到 default exchange，它按**队列名**精确匹配 routing key，
                // 于是路由键 "run.ready" 被当成队列名去找，找不到就报
                // NOT_FOUND - no exchange 'run.ready'。TASK-011 的实现正是这样，
                // 导致每条事件都被退回、永远卡在 PENDING。
                channel.basicPublish(exchange, routingKey, true, properties, body);
                boolean allAcked;
                try {
                    allAcked = channel.waitForConfirms(CONFIRM_TIMEOUT_MS);
                } catch (Exception ex) {
                    // 超时/中断：不能断言失败，broker 可能已经收下。
                    // **必须丢弃这条通道**：未决的 confirm 会落到下一条消息头上，
                    // 造成"A 的 nack 记到 B"——这正是不能共享通道的经典坑。
                    closeQuietly();
                    return PublishOutcome.uncertain("等待 confirm 失败: " + ex.getMessage());
                }
                if (lastReturn != null) {
                    // ack 与 return 可同时发生：路由不到队列时 broker 照样 ack。
                    // 只看 confirm 会把"发到没有消费者的队列"当成成功
                    return PublishOutcome.returned(lastReturn);
                }
                if (!allAcked) {
                    // **返回值必须检查**：waitForConfirms 返回的是"这一轮里只收到了 ack 吗"，
                    // 出现 NACK 时它返回 false 而不是抛异常。忽略返回值等于把 broker 的
                    // 明确拒绝当成发布成功——Outbox 于是标 PUBLISHED，这条消息永远不再重发，
                    // 事件静默丢失。实测依据见 docs/reviews/task-013-amqp-facts.md。
                    //
                    // 判 failed 而非 uncertain：NACK 是 broker 的明确答复（不是"不知道"），
                    // 消息确实没被接受，重试是正确的处置。
                    return PublishOutcome.failed("broker NACK：消息被拒绝（confirm 返回 false）");
                }
                return PublishOutcome.success();
            } catch (Exception ex) {
                // 连接失败 / channel 关闭 / IO 异常：都是可重试的基础设施问题。
                // 顺手丢弃连接，避免下一轮继续用已经坏掉的通道。
                closeQuietly();
                return PublishOutcome.failed("AMQP 失败: " + ex.getMessage());
            }
        }
    }

    private static AMQP.BasicProperties buildProperties(JsonNode envelope, byte[] body,
                                                         String eventId) {
        return new AMQP.BasicProperties.Builder()
                .contentType(MessageProperties.CONTENT_TYPE_JSON)
                .contentEncoding(StandardCharsets.UTF_8.name())
                // 2 = PERSISTENT：broker 重启后仍在。少了这一行，
                // 队列里的消息会随连接断开消失，而日志里"发布成功"照旧
                .deliveryMode(2)
                .messageId(eventId)
                .headers(Map.of(
                        "eventType", envelope.path("eventType").asText(""),
                        "schemaVersion", envelope.path("schemaVersion").asInt(1),
                        // 内容摘要：消费者用它发现「同 eventId 异 payload」——
                        // 那是数据损坏或上游 bug，必须隔离而不是当正常重复静默 ACK
                        "payloadHash", Sha256.ofBytes(body)))
                .build();
    }
}
