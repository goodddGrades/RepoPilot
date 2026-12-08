package com.repopilot.common.registry;

import com.repopilot.common.api.ErrorCode;
import com.repopilot.common.exception.BusinessException;
import com.repopilot.common.state.RunnerType;
import org.junit.jupiter.api.Test;

import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/**
 * 注册表决定"能不能开一个在线实验"。
 *
 * <p>这里曾经只放行 MOCK，结果前端能选 CUSTOM、能建版本、能发布，
 * 一到开始实验就被 400 拒掉——错误信息还是"V1 仅支持 MOCK"，
 * 而适配器其实早就有了。所以这两条用例是**回归闸门**：
 * 适配器存在而注册表没跟上，必须在这里失败，而不是在用户点"开始"的时候失败。
 */
class RunnerRegistryTest {

    private final RunnerRegistry registry = new RunnerRegistry();

    @Test
    void mockAndCustomShouldBeRegistered() {
        assertThat(RunnerRegistry.isRegisteredType(RunnerType.MOCK)).isTrue();
        assertThat(RunnerRegistry.isRegisteredType(RunnerType.CUSTOM)).isTrue();
        assertThat(registry.isRegistered(RunnerType.CUSTOM)).isTrue();
    }

    @Test
    void customShouldOnlyAcceptAgentTasks() {
        // CLI Runner 是"给目录、跑多步、交回改动"，没有单次大模型调用这种形态。
        assertThat(registry.supports(RunnerType.CUSTOM, TaskType.AGENT_TASK)).isTrue();
        assertThat(registry.supports(RunnerType.CUSTOM, TaskType.LLM_CALL)).isFalse();
        assertThat(registry.supportedTasks(RunnerType.CUSTOM))
                .containsExactly(TaskType.AGENT_TASK);
    }

    @Test
    void mockKeepsBothTaskTypes() {
        // 既有语义不能因为放开 CUSTOM 被顺手改掉：MOCK 仍支持 LLM_CALL。
        assertThat(registry.supports(RunnerType.MOCK, TaskType.AGENT_TASK)).isTrue();
        assertThat(registry.supports(RunnerType.MOCK, TaskType.LLM_CALL)).isTrue();
    }

    @Test
    void codexShouldStayUnregisteredAndSayWhatToUseInstead() {
        assertThat(RunnerRegistry.isRegisteredType(RunnerType.CODEX)).isFalse();
        // 只说"未注册"会让人去翻注册表；说清楚等价写法才真的能自愈。
        assertThat(RunnerRegistry.unregisteredHint(RunnerType.CODEX))
                .contains("CUSTOM")
                .contains("codex");
        assertThatThrownBy(() -> WorkerCapabilities.parse(List.of("RUN:CODEX")))
                .isInstanceOf(BusinessException.class)
                .satisfies(ex -> assertThat(((BusinessException) ex).getErrorCode())
                        .isEqualTo(ErrorCode.VALIDATION_ERROR))
                .hasMessageContaining("CUSTOM");
    }

    @Test
    void workerMayDeclareCustom() {
        WorkerCapabilities capabilities =
                WorkerCapabilities.parse(List.of("RUN:CUSTOM", "EVAL:test.command"));

        assertThat(capabilities.runners()).containsExactly(RunnerType.CUSTOM);
        assertThat(capabilities.evaluatorKeys()).containsExactly("test.command");
    }

    @Test
    void capabilityStringShouldFollowRunnerTypeName() {
        assertThat(registry.capability(RunnerType.CUSTOM)).isEqualTo("RUN:CUSTOM");
        // 声明用的字符串必须能被自己的解析器读回来，否则 Worker 一上线就被拒。
        assertThat(WorkerCapabilities.parse(
                List.of(registry.capability(RunnerType.CUSTOM))).runners())
                .containsExactly(RunnerType.CUSTOM);
    }
}
