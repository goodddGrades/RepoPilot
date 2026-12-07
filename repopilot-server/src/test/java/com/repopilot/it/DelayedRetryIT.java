package com.repopilot.it;

import com.fasterxml.jackson.databind.JsonNode;
import com.rabbitmq.client.Channel;
import com.rabbitmq.client.GetResponse;
import com.repopilot.common.reliability.messaging.RabbitTopology;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.amqp.rabbit.connection.ConnectionFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.http.ResponseEntity;
import org.springframework.test.context.ActiveProfiles;

import java.nio.charset.StandardCharsets;
import java.sql.Timestamp;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;

/**
 * V3 Phase 2：原生 3 档 TTL 延迟重试的边界。
 *
 * <p><b>为什么要连真实 broker</b>：这一段的核心不是"我们的代码写了什么"，
 * 而是"broker 会不会按声明的 TTL 自己把消息吐回主队列、并且保住档位头"。
 * 用替身测这个等于测自己的 mock：{@code x-message-ttl}、
 * {@code x-dead-letter-routing-key}、quorum 队列对 TTL 的支持程度
 * 全都是 broker 的行为，只能在 broker 上验证。
 * （实测依据：2026-12，RabbitMQ 3.13.7 + quorum 队列，TTL 到期回流后
 * {@code x-retry-tier} 头保留，{@code x-death} 记录一跳。）
 *
 * <p><b>本类锚定的三条不变量</b>：
 * <ol>
 *   <li>可重试失败 → Run 回 {@code QUEUED}，写"档位时长 + 余量"的保护时限，
 *       回执带回档位与投递键（Worker 据此重投，不自己数档位）；</li>
 *   <li>保护时限之内，数据库巡逻<b>不</b>补发——同一档里不会出现两条唤醒；</li>
 *   <li>保护时限过后（或 MQ 真丢包），巡逻接管补发，任务不会永久静默。</li>
 * </ol>
 */
@ActiveProfiles("it")
@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
@org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable(
        named = "REPOPILOT_IT_RABBIT_HOST", matches = ".+")
@DisplayName("V3 Phase 2 原生 3 档 TTL 延迟重试")
class DelayedRetryIT extends AbstractExecutionIT {

    @Autowired
    private org.springframework.amqp.rabbit.connection.ConnectionFactory rabbitConnectionFactory;

    @Autowired
    private com.repopilot.common.worker.WorkerProperties workerProps;

    @Autowired
    private com.repopilot.common.reliability.messaging.RabbitTopologyDeclarer declarer;

    @Autowired
    private com.repopilot.modules.experiment.service.WorkService workService;

    /**
     * 每个用例结束都把主队列清空。
     *
     * <p>不清理会让下一条用例的"领取到了什么"取决于上一个用例投进去的消息——
     * 主队列是全局的，没有一个"只查我这个实验"的隔离维度。
     */
    @AfterEach
    void purgeTaskQueue() {
        try (Channel channel = newChannel()) {
            channel.queuePurge(RabbitTopology.RUN_QUEUE);
        } catch (Exception ignored) {
            // broker 不可用时本类整体被跳过，这里的失败不影响结论
        }
    }

    // ================================================================== ① 档位与保护时限

    @Test
    @DisplayName("第 1 次可重试失败：回 QUEUED、进第 1 档、回执带回档位与投递键")
    void retryableFailureEntersTierOneWithGuard() {
        Online online = claimedOnlineRun();

        long before = Instant.now().toEpochMilli();
        ResponseEntity<String> response = fail(online.attemptId(), online.token(),
                "UPSTREAM_UNAVAILABLE", true);
        assertThat(response.getStatusCode().value()).as("%s", response.getBody()).isEqualTo(200);
        JsonNode body = data(response);
        assertThat(body.path("retryScheduled").asBoolean()).isTrue();
        assertThat(body.path("retryTier").asInt())
                .as("第 1 次失败进第 1 档").isEqualTo(1);
        assertThat(body.path("retryRoutingKey").asText())
                .as("投递键必须与档位一一对应，Worker 直接拿它重投")
                .isEqualTo(RabbitTopology.retryTier(1).routingKey());

        // Run 交回可领取态，而不是留在 RUNNING：此刻没有任何 Attempt 在跑
        assertThat(runStatus(online.runId())).isEqualTo("QUEUED");
        assertThat(jdbc.queryForObject("SELECT active_attempt_id FROM evaluation_runs WHERE id = ?",
                String.class, online.runId())).isNull();
        assertThat(attemptStatus(online.attemptId())).isEqualTo("FAILED");

        // 保护时限 = 档位时长 + 余量（配置文件同时给两段，这里按配置算，不写死数字）
        JsonNode nextRetryAt = body.path("nextRetryAt");
        assertThat(nextRetryAt.isNull()).isFalse();
        Instant scheduled = Instant.parse(nextRetryAt.asText());
        long expected = workerProps.retryTierDelay(1).toMillis()
                + workerProps.retryGuardMargin().toMillis();
        assertThat(scheduled.toEpochMilli() - before)
                .as("保护时限应为档位时长 + 余量")
                .isBetween(expected - 2_000, expected + 10_000);
    }

    @Test
    @DisplayName("第 2 次失败进第 2 档；预算耗尽后不再排重试，Run 进终态")
    void secondFailureMovesToNextTierThenTerminal() {
        Online online = claimedOnlineRun();
        assertThat(fail(online.attemptId(), online.token(), "UPSTREAM_UNAVAILABLE", true)
                .getStatusCode().value()).isEqualTo(200);

        forceRetryDue(online.runId());
        JsonNode second = single(claimAs(workerId("runner"), "RUN:MOCK"));
        assertThat(second.path("attemptNo").asInt()).isEqualTo(2);

        ResponseEntity<String> secondFail = fail(second.path("attemptId").asText(),
                second.path("leaseToken").asText(), "UPSTREAM_UNAVAILABLE", true);
        JsonNode body = data(secondFail);
        // IT 配置 max-attempts-per-run=2：第 2 次就是最后一次，因此这里不该再排重试。
        // 用配置推导而不是写死，改预算不会让这条用例变成"测的是一份过期假设"。
        if (attemptBudget() > 2) {
            assertThat(body.path("retryScheduled").asBoolean()).isTrue();
            assertThat(body.path("retryTier").asInt()).isEqualTo(2);
            assertThat(body.path("retryRoutingKey").asText())
                    .isEqualTo(RabbitTopology.retryTier(2).routingKey());
            return;
        }
        assertThat(body.path("retryScheduled").asBoolean())
                .as("预算耗尽必须停止排重试，否则会无限重试").isFalse();
        assertThat(body.path("retryTier").asInt()).isZero();
        // 服务端用 NON_NULL 序列化，null 字段会整个缺省——两种形状都算"没有投递键"
        assertThat(isNullOrMissing(body.path("retryRoutingKey")))
                .as("不排重试时不该给出投递键——给出会让 Worker 投一条没人等着的消息")
                .isTrue();
        assertThat(runStatus(online.runId())).isEqualTo("FAILED");
        assertThat(attemptStatuses(online.runId())).containsExactly("FAILED", "FAILED");
    }

    // ================================================================== ② 窗口边界

    @Test
    @DisplayName("保护时限之内：巡逻不补发、也领不到；时限过后巡逻立即接管")
    void patrolMustNotStepInBeforeGuardExpires() {
        Online online = claimedOnlineRun();
        assertThat(fail(online.attemptId(), online.token(), "UPSTREAM_UNAVAILABLE", true)
                .getStatusCode().value()).isEqualTo(200);

        // 把 updated_at 推到很久以前：证明"不补发"不是因为节流窗口还没过，
        // 而是因为保护时限本身在挡着。少了这一步，用例会在错误的理由下变绿。
        jdbc.update("UPDATE evaluation_runs SET updated_at = ? WHERE id = ?",
                Timestamp.from(Instant.now().minus(Duration.ofMinutes(10))), online.runId());

        jdbc.update("DELETE FROM outbox_events");
        assertThat(workService.maintain().redispatched())
                .as("保护时限之内，巡逻不许补发（否则同一档里会有两条唤醒）").isZero();
        assertThat(count("SELECT COUNT(*) FROM outbox_events")).isZero();
        assertThat(claimAs(workerId("runner"), "RUN:MOCK"))
                .as("保护时限之内也不该被领取").isEmpty();

        // 时限过了：巡逻接管。用"时钟拨到过去"代替真的等 35 秒，
        // 语义与被等的效果一致——判定完全在数据库的那条 WHERE 上。
        jdbc.update("UPDATE evaluation_runs SET next_retry_at = ? WHERE id = ?",
                Timestamp.from(Instant.now().minusSeconds(1)), online.runId());
        assertThat(workService.maintain().redispatched())
                .as("保护时限过后巡逻必须接管，否则 MQ 丢包就永久静默").isEqualTo(1);
        assertThat(count("SELECT COUNT(*) FROM outbox_events"
                + " WHERE aggregate_id = ? AND event_type = 'run.ready'", online.runId()))
                .as("接管的方式是补写一条 run.ready").isEqualTo(1);

        JsonNode again = single(claimAs(workerId("runner"), "RUN:MOCK"));
        assertThat(again.path("attemptNo").asInt()).isEqualTo(2);
        assertThat(jdbc.queryForObject("SELECT next_retry_at FROM evaluation_runs WHERE id = ?",
                Timestamp.class, online.runId()))
                .as("领取成功必须清掉保护时限，否则下一轮又被挡住").isNull();
    }

    // ================================================================== ③ 真实 broker 回流

    @Test
    @DisplayName("真实 broker：投到第 1 档的消息在 TTL 到期后自动回流主队列，档位头保留")
    void ttlExpiryDeadLettersBackToTaskQueue() throws Exception {
        declarer.declare();
        try (Channel channel = newChannel()) {
            channel.queuePurge(RabbitTopology.RUN_QUEUE);

            String eventId = com.repopilot.common.id.Ulid.newId();
            String body = "{\"schemaVersion\":1,\"eventId\":\"" + eventId
                    + "\",\"eventType\":\"run.ready\",\"occurredAt\":\"2026-12-06T00:00:00Z\","
                    + "\"aggregateType\":\"RUN\",\"aggregateId\":\"probe\","
                    + "\"correlationId\":\"probe\",\"payload\":{\"runId\":\"probe\"}}";
            RabbitTopology.RetryTier tier = RabbitTopology.retryTier(1);

            channel.confirmSelect();
            channel.basicPublish(RabbitTopology.EVENTS_EXCHANGE, tier.routingKey(), true,
                    new com.rabbitmq.client.AMQP.BasicProperties.Builder()
                            .deliveryMode(2)
                            .messageId(eventId)
                            .headers(Map.of(RabbitTopology.HEADER_RETRY_TIER, tier.tier()))
                            .build(),
                    body.getBytes(StandardCharsets.UTF_8));
            channel.waitForConfirms(5_000);

            // TTL 到期前：消息停在等待队列里，主队列没有它
            GetResponse immediate = channel.basicGet(RabbitTopology.RUN_QUEUE, false);
            if (immediate != null) {
                channel.basicAck(immediate.getEnvelope().getDeliveryTag(), false);
            }
            assertThat(immediate)
                    .as("TTL 未到期前不该出现在主队列（否则等于没有延迟）").isNull();

            GetResponse delivered = awaitMessage(channel, tier.ttlMillis() + 15_000);
            assertThat(delivered)
                    .as("TTL 到期后消息必须由 broker 自动回流主队列").isNotNull();
            assertThat(delivered.getEnvelope().getRoutingKey())
                    .as("回流后的路由键被改写为 task.ready（死信键）")
                    .isEqualTo(RabbitTopology.RK_TASK_READY);
            assertThat(delivered.getProps().getHeaders())
                    .as("档位头必须保留，下一轮才知道该进哪一档")
                    .containsEntry(RabbitTopology.HEADER_RETRY_TIER, tier.tier());
            channel.basicAck(delivered.getEnvelope().getDeliveryTag(), false);
        }
    }

    // ================================================================== 辅助

    /** 轮询取一条消息，直到超时。轮询而不是阻塞消费：测试没有消费者循环。 */
    private GetResponse awaitMessage(Channel channel, long timeoutMillis) throws Exception {
        long deadline = System.currentTimeMillis() + timeoutMillis;
        while (System.currentTimeMillis() < deadline) {
            GetResponse response = channel.basicGet(RabbitTopology.RUN_QUEUE, false);
            if (response != null) {
                return response;
            }
            Thread.sleep(250);
        }
        return null;
    }

    private Channel newChannel() throws Exception {
        return rabbitConnectionFactory.createConnection().createChannel(false);
    }

    /** 已领取、尚未完成的在线任务（方案里一个必需项）。 */
    private record Online(String experimentId, String runId, JsonNode task, String attemptId,
                          String token) {
    }

    private Online claimedOnlineRun() {
        String planVersionId = publishPlan(List.of(
                item("output.non_empty", 1, "{\"outputPath\":\"answer\"}")));
        Scenario scenario = scenarioWith(planVersionId, 1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, idem("start"));
        JsonNode task = single(claimAs(workerId("runner"), "RUN:MOCK"));
        return new Online(experimentId, task.path("runId").asText(), task,
                task.path("attemptId").asText(), task.path("leaseToken").asText());
    }
}
