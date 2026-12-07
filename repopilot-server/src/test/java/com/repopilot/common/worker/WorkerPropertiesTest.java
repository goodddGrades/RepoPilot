package com.repopilot.common.worker;

import com.repopilot.common.reliability.messaging.RabbitTopology;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;

import java.time.Duration;
import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatCode;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/**
 * 延迟重试档位的配置校验。
 *
 * <p><b>为什么一个小 record 需要单独测</b>：档位时长同时决定两件事——
 * broker 上消息等多久（{@code x-message-ttl}，拓扑常量）与数据库何时允许补发
 * （本配置 + 保护余量）。两者不一致不会报错，只会让巡逻在 TTL 到期前抢先补发，
 * 于是"同一档里只有一条唤醒"这条不变量静默失效。
 * 这类缺陷没有任何外在症状，只能靠这道启动期校验挡住。
 */
class WorkerPropertiesTest {

    private static WorkerProperties withTiers(List<Duration> tiers) {
        return new WorkerProperties(null, null, null, null, 0, 0, tiers, null, null, null, false,
                null, null);
    }

    @Test
    @DisplayName("不配档位时从 broker 拓扑派生：只有一份事实，不会各写一遍")
    void defaultsComeFromTopology() {
        WorkerProperties props = withTiers(null);

        assertThat(props.retryTiers())
                .extracting(Duration::toMillis)
                .containsExactlyElementsOf(RabbitTopology.RETRY_TIERS.stream()
                        .map(RabbitTopology.RetryTier::ttlMillis).toList());
    }

    @Test
    @DisplayName("档位与配置一致时正常构造")
    void matchingTiersAreAccepted() {
        List<Duration> tiers = RabbitTopology.RETRY_TIERS.stream()
                .map(RabbitTopology.RetryTier::ttl).toList();

        assertThatCode(() -> withTiers(tiers)).doesNotThrowAnyException();
    }

    @Test
    @DisplayName("档数不一致必须启动失败：多出来的档没有任何队列接它")
    void tierCountMustMatchTopology() {
        assertThatThrownBy(() -> withTiers(List.of(Duration.ofSeconds(5), Duration.ofSeconds(30))))
                .isInstanceOf(IllegalStateException.class)
                .hasMessageContaining("一一对应");
    }

    @Test
    @DisplayName("档位时长不一致必须启动失败：巡逻会在 TTL 到期前抢跑")
    void tierDurationMustMatchQueueTtl() {
        assertThatThrownBy(() -> withTiers(List.of(Duration.ofSeconds(1),
                Duration.ofSeconds(30), Duration.ofSeconds(120))))
                .isInstanceOf(IllegalStateException.class)
                .hasMessageContaining("x-message-ttl");
    }

    @Test
    @DisplayName("超过档位数的尝试停在最后一档，不会越界")
    void attemptBeyondLastTierClampsToLast() {
        WorkerProperties props = withTiers(null);

        assertThat(props.retryTier(9)).isEqualTo(RabbitTopology.RETRY_TIERS.size());
        assertThat(props.retryTierDelay(9))
                .isEqualTo(RabbitTopology.RETRY_TIERS.get(RabbitTopology.RETRY_TIERS.size() - 1).ttl());
    }
}
