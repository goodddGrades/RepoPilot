package com.repopilot.common.reliability.messaging;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.amqp.rabbit.connection.Connection;
import org.springframework.amqp.rabbit.connection.ConnectionFactory;

import java.util.concurrent.TimeoutException;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.anyBoolean;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

/**
 * 发布器的连接与通道复用（V2 重构 Step 2）。
 *
 * <p><b>为什么这条要有单测</b>：连接复用的收益是"从每次握手变成一次握手"，
 * 而这件事<b>没有任何功能表现</b>——不复用照样能发成功，测试照样全绿，
 * 只是每秒多几次 TCP 握手和 SASL 认证。功能测试发现不了它，
 * 因此必须直接数 {@code createConnection()} 的调用次数。
 *
 * <p>用替身而不是真实 broker：本类要断言的是"调了几次"，
 * 那是客户端行为，真实 broker 只会让我们看到"发成功了"。
 * 真实 broker 上的可达性与路由由 {@code RabbitTopologyIT} 覆盖。
 */
@DisplayName("V2 Step 2 发布器单连接单通道")
class RabbitEventPublisherConnectionTest {

    private final ObjectMapper objectMapper = new ObjectMapper();

    private com.rabbitmq.client.Channel newChannelMock(boolean open) throws Exception {
        com.rabbitmq.client.Channel channel = mock(com.rabbitmq.client.Channel.class);
        when(channel.isOpen()).thenReturn(open);
        when(channel.waitForConfirms(anyLong())).thenReturn(true);
        return channel;
    }

    private Connection newConnectionMock(com.rabbitmq.client.Channel channel) throws Exception {
        Connection connection = mock(Connection.class);
        when(connection.isOpen()).thenReturn(true);
        when(connection.createChannel(anyBoolean())).thenReturn(channel);
        return connection;
    }

    @Test
    @DisplayName("连续发布三次只建立一条连接与一个通道")
    void reusesOneConnectionAndOneChannelAcrossPublishes() throws Exception {
        com.rabbitmq.client.Channel channel = newChannelMock(true);
        Connection connection = newConnectionMock(channel);
        ConnectionFactory factory = mock(ConnectionFactory.class);
        when(factory.createConnection()).thenReturn(connection);

        RabbitEventPublisher publisher =
                new RabbitEventPublisher(factory, objectMapper, RabbitTopology.EVENTS_EXCHANGE);

        for (int i = 0; i < 3; i++) {
            assertThat(publisher.publish("run.ready", envelope("evt-" + i)).routed()).isTrue();
        }

        // 这三条消息的全部意义：连接只握手一次
        verify(factory, times(1)).createConnection();
        verify(connection, times(1)).createChannel(anyBoolean());
    }

    @Test
    @DisplayName("可用性探测复用长连接，不会每次探测都握手")
    void availabilityProbeDoesNotHandshakeEveryTime() throws Exception {
        com.rabbitmq.client.Channel channel = newChannelMock(true);
        Connection connection = newConnectionMock(channel);
        ConnectionFactory factory = mock(ConnectionFactory.class);
        when(factory.createConnection()).thenReturn(connection);

        RabbitEventPublisher publisher =
                new RabbitEventPublisher(factory, objectMapper, RabbitTopology.EVENTS_EXCHANGE);

        for (int i = 0; i < 5; i++) {
            assertThat(publisher.available()).isTrue();
        }

        // 探测有 5 秒缓存窗口：5 次调用只应产生一次握手。
        // 原实现是"每次探测 createConnection()"，发布循环 1 秒一轮 = 每秒一次完整握手。
        verify(factory, times(1)).createConnection();
    }

    @Test
    @DisplayName("confirm 超时后丢弃通道，下一条消息重新建连")
    void discardsChannelWhenConfirmTimesOut() throws Exception {
        com.rabbitmq.client.Channel doomed = mock(com.rabbitmq.client.Channel.class);
        when(doomed.isOpen()).thenReturn(true);
        when(doomed.waitForConfirms(anyLong())).thenThrow(new TimeoutException("模拟 confirm 超时"));

        com.rabbitmq.client.Channel healthy = newChannelMock(true);

        Connection first = newConnectionMock(doomed);
        Connection second = newConnectionMock(healthy);
        ConnectionFactory factory = mock(ConnectionFactory.class);
        when(factory.createConnection()).thenReturn(first, second);

        RabbitEventPublisher publisher =
                new RabbitEventPublisher(factory, objectMapper, RabbitTopology.EVENTS_EXCHANGE);

        PublishOutcome firstOutcome = publisher.publish("run.ready", envelope("evt-a"));
        // 超时是"不确定"而不是"失败"：broker 可能已经收下，让人重试、由 inbox 去重兜住
        assertThat(firstOutcome.routed()).isFalse();
        assertThat(firstOutcome.returned()).isFalse();
        assertThat(firstOutcome.detail()).contains("不确定");

        // 第二次必须走全新的连接：未决的 confirm 留在旧通道上，
        // 复用会让"A 的 nack 记到 B 头上"——这是共享通道最典型的坑。
        PublishOutcome secondOutcome = publisher.publish("run.ready", envelope("evt-b"));
        assertThat(secondOutcome.routed()).isTrue();
        verify(factory, times(2)).createConnection();
    }

    @Test
    @DisplayName("broker NACK 判失败而不是成功")
    void nackIsFailureNotSuccess() throws Exception {
        com.rabbitmq.client.Channel channel = mock(com.rabbitmq.client.Channel.class);
        when(channel.isOpen()).thenReturn(true);
        // waitForConfirms 返回 false 表示本轮收到了 NACK，它不抛异常
        when(channel.waitForConfirms(anyLong())).thenReturn(false);

        Connection connection = newConnectionMock(channel);
        ConnectionFactory factory = mock(ConnectionFactory.class);
        when(factory.createConnection()).thenReturn(connection);

        RabbitEventPublisher publisher =
                new RabbitEventPublisher(factory, objectMapper, RabbitTopology.EVENTS_EXCHANGE);

        PublishOutcome outcome = publisher.publish("run.ready", envelope("evt-nack"));

        // 忽略返回值等于把 broker 的明确拒绝当成发布成功，Outbox 会标 PUBLISHED，
        // 这条消息永远不再重发——静默丢消息
        assertThat(outcome.routed()).isFalse();
        assertThat(outcome.detail()).contains("NACK");
    }

    private com.fasterxml.jackson.databind.JsonNode envelope(String eventId) {
        return objectMapper.createObjectNode()
                .put("eventId", eventId)
                .put("eventType", "run.ready")
                .put("schemaVersion", 1)
                .put("occurredAt", "2026-12-04T00:00:00Z")
                .set("payload", objectMapper.createObjectNode().put("runId", "01RUN"));
    }
}
