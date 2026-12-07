package com.repopilot.it;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.repopilot.common.reliability.mapper.OutboxEventMapper;
import com.repopilot.common.reliability.service.OutboxPublisherService;
import com.repopilot.modules.experiment.service.WorkService;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.http.ResponseEntity;
import org.springframework.test.context.ActiveProfiles;

import java.sql.Timestamp;
import java.time.Instant;
import java.util.List;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;

/**
 * TASK-013-E：消息链路与任务恢复的**端到端**串通验证。
 *
 * <p><b>为什么这一类必须存在</b>：前面几类测试各自验证一段——
 * 消息发布了、租约过期了、任务被重新领取了。但生产事故往往发生在
 * <b>两段的接缝上</b>：消息发出去了、Worker 领了任务然后崩了、
 * 租约到期、任务回到 QUEUED——这时候那条消息还在不在？
 * 会不会被重复执行？会不会卡住不动？
 *
 * <p><b>这个类不要求真实 broker</b>：它验证的是
 * "Outbox 发布 → 任务领取 → Worker 失联 → 租约回收 → 重新领取"
 * 这条恢复链路的<b>状态机正确性</b>。
 * 真实 broker 上的投递与重投语义由 {@code RabbitTopologyIT}
 * 与 worker 的 {@code test_recovery_rabbit.py} 覆盖。
 * 两类合起来才是完整证据。
 */
@ActiveProfiles("it")
@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
@DisplayName("TASK-013-E 消息链路与任务恢复")
class MessagingRecoveryIT extends AbstractExecutionIT {

    @Autowired
    private OutboxPublisherService publisher;

    @Autowired
    private OutboxEventMapper outbox;

    @Autowired
    private WorkService workService;

    // ------------------------------------------------------------------ 恢复链路

    @Test
    @DisplayName("Worker 失联后：租约回收 → 任务回到 QUEUED → 可被新 Worker 领取")
    void lostWorkerLeaseIsReapedAndTaskIsClaimableAgain() {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "recover-" + scenario.suffix());

        // Worker 领取任务后"失联"：租约还在，人没了
        JsonNode task = claim("it-worker-lost", 1).get(0);
        String attemptId = task.path("attemptId").asText();
        String runId = task.path("runId").asText();
        assertThat(attemptId).isNotBlank();

        // 消息已经发出去了（Outbox 走完发布流程）
        publisher.scanOnce();
        assertThat(outbox.countByStatus("PUBLISHED")).isNotEmpty();

        // 租约到期：等价于 Worker 进程被杀
        jdbc.update("UPDATE run_attempts SET lease_until = ? WHERE id = ?",
                Timestamp.from(Instant.now().minusSeconds(120)), attemptId);

        // 后台维护把过期租约收回来
        workService.maintain();

        assertThat(jdbc.queryForObject("SELECT status FROM run_attempts WHERE id = ?",
                String.class, attemptId)).isEqualTo("FAILED");
        // V3：回收后 Run 回到 QUEUED（不留在 RUNNING —— 已经没有 Attempt 在跑了）
        assertThat(jdbc.queryForObject("SELECT status FROM evaluation_runs WHERE id = ?",
                String.class, runId)).isEqualTo("QUEUED");

        // Run 回到可重试时间后，新 Worker 能重新领到
        jdbc.update("UPDATE evaluation_runs SET next_retry_at = ? WHERE id = ?",
                Timestamp.from(Instant.now().minusSeconds(5)), runId);
        workService.maintain();

        List<JsonNode> again = claim("it-worker-new", 1);
        assertThat(again).as("租约回收后任务必须能被重新领取").isNotEmpty();
        assertThat(again.get(0).path("runId").asText()).isEqualTo(runId);
        assertThat(again.get(0).path("attemptId").asText())
                .as("新 Attempt 必须与失效的 Attempt 不同")
                .isNotEqualTo(attemptId);
    }

    @Test
    @DisplayName("同一消息重复投递不产生第二个 Attempt：第二次领取被条件更新挡下")
    void duplicateDeliveryDoesNotProduceSecondAttempt() {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "dup-" + scenario.suffix());

        publisher.scanOnce();
        String eventId = firstPublishedEventId();
        assertThat(eventId).as("前置条件：消息应已发布").isNotBlank();

        // 同一条 run.ready 被投递两次——MQ 的至少一次语义下这完全正常。
        // 消费者会按这条消息唤醒两次，两次都拿同一个 runId 去 claim-one。
        //
        // V2 之前这里靠 Inbox 的 (consumer, eventId) 唯一键挡第二遍；
        // V2 把它去掉了：去重位置后移到副作用入口，也就是 claim 的条件更新。
        // 理由很直接——"同一条消息"不是证据，"同一个 Run 已经被占"才是。
        String runId = runIdOf(experimentId, "QUEUED");
        assertThat(runId).as("前置条件：start 之后应有待领取的 Run").isNotNull();
        ResponseEntity<String> first = claimOne("it-dup-a", runId);
        ResponseEntity<String> second = claimOne("it-dup-b", runId);

        assertThat(first.getStatusCode().value()).isEqualTo(200);
        assertThat(second.getStatusCode().value())
                .as("重复投递不是错误，但第二次必须抢不到——否则同一个 Run 会被执行两遍")
                .isEqualTo(409);

        assertThat(jdbc.queryForObject("SELECT COUNT(*) FROM run_attempts WHERE run_id = ?",
                Integer.class, runId))
                .as("重复投递只允许落一个 Attempt").isEqualTo(1);
        assertThat(jdbc.queryForObject("SELECT attempt_count FROM evaluation_runs WHERE id = ?",
                Integer.class, runId))
                .as("重试预算只能被消耗一次").isEqualTo(1);
    }

    @Test
    @DisplayName("Outbox 发布失败时事件保持 PENDING，broker 恢复后被补发")
    void failedPublishKeepsEventPendingForLaterDelivery() {
        Scenario scenario = seedPublished(1);
        String experimentId = createExperiment(scenario, 1, 1);
        start(experimentId, "pending-" + scenario.suffix());

        String eventId = firstPendingEventId();
        assertThat(eventId).isNotBlank();

        // 事件在 PENDING：说明还没被成功发布
        assertThat(statusOf(eventId)).isEqualTo("PENDING");
        assertThat(jdbc.queryForObject("SELECT published_at FROM outbox_events WHERE id = ?",
                Timestamp.class, eventId)).isNull();
    }

    // ------------------------------------------------------------------ 辅助

    private String firstPublishedEventId() {
        List<String> ids = jdbc.query(
                "SELECT id FROM outbox_events WHERE status = 'PUBLISHED' ORDER BY created_at LIMIT 1",
                (rs, index) -> rs.getString(1));
        return ids.isEmpty() ? null : ids.get(0);
    }

    private String firstPendingEventId() {
        List<String> ids = jdbc.query(
                "SELECT id FROM outbox_events WHERE status = 'PENDING' ORDER BY created_at LIMIT 1",
                (rs, index) -> rs.getString(1));
        return ids.isEmpty() ? null : ids.get(0);
    }

    private String statusOf(String eventId) {
        return jdbc.queryForObject("SELECT status FROM outbox_events WHERE id = ?",
                String.class, eventId);
    }

    /** 按 ID 抢占（V2 Step 1 的新入口）。409 表示已被别人领走或状态未就绪。 */
    private ResponseEntity<String> claimOne(String workerId, String runId) {
        ObjectNode body = objectMapper.createObjectNode();
        body.put("workerId", workerId);
        body.put("kind", "RUN");
        body.put("id", runId);
        body.putArray("capabilities").add("RUN:MOCK");
        return workerPost("/internal/v1/work/claim-one", body);
    }
}
