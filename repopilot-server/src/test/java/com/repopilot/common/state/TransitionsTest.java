package com.repopilot.common.state;

import com.repopilot.common.api.ErrorCode;
import com.repopilot.common.exception.BusinessException;
import org.junit.jupiter.api.Test;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/**
 * 状态机纯规则测试：穷举关键路径，并确认终态不可回退。
 */
class TransitionsTest {

    @Test
    void experimentHappyPathShouldBeAllowed() {
        assertThat(Transitions.allows(ExperimentStatus.DRAFT, ExperimentStatus.QUEUED)).isTrue();
        assertThat(Transitions.allows(ExperimentStatus.QUEUED, ExperimentStatus.RUNNING)).isTrue();
        assertThat(Transitions.allows(ExperimentStatus.RUNNING, ExperimentStatus.COMPLETED)).isTrue();
        assertThat(Transitions.allows(ExperimentStatus.RUNNING, ExperimentStatus.PARTIAL_FAILED)).isTrue();
    }

    @Test
    void experimentMustNotSkipQueuedOrRevertFromTerminal() {
        assertThat(Transitions.allows(ExperimentStatus.DRAFT, ExperimentStatus.RUNNING)).isFalse();
        assertThat(Transitions.allows(ExperimentStatus.COMPLETED, ExperimentStatus.QUEUED)).isFalse();
        assertThat(Transitions.allows(ExperimentStatus.CANCELLED, ExperimentStatus.DRAFT)).isFalse();
        // 取消是用户裁决：任何状态都不能从 CANCELLED 复活，重评也不行
        assertThat(Transitions.allows(ExperimentStatus.CANCELLED, ExperimentStatus.RUNNING)).isFalse();
    }

    /**
     * 实验的唯一"离开收口态"的例外：开启新一轮重评。
     *
     * <p>批次存在时，重评是"另一个批次在自己的状态机里跑"，实验可以一直保持 COMPLETED。
     * 批次随 V10 删除之后，一轮重评就活在实验内部：实验若继续自称 COMPLETED，
     * 领取侧按实验状态过滤就会把这一轮整个排除掉（接口 202、Worker 永远领不到）。
     * 因此它必须回到 RUNNING，等到这一轮收口再被聚合写回收口态。
     */
    @Test
    void onlyReevaluationMayLeaveExperimentTerminalAndOnlyToRunning() {
        assertThat(Transitions.allows(ExperimentStatus.COMPLETED, ExperimentStatus.RUNNING))
                .as("重评：已收口 → 运行中").isTrue();
        assertThat(Transitions.allows(ExperimentStatus.PARTIAL_FAILED, ExperimentStatus.RUNNING))
                .as("部分失败的实验同样可以重评其中的成功 Run").isTrue();
        assertThat(Transitions.allows(ExperimentStatus.FAILED, ExperimentStatus.RUNNING))
                .as("全部失败的实验没有可重评的 Run，不开口子").isFalse();
        assertThat(Transitions.allows(ExperimentStatus.COMPLETED, ExperimentStatus.DRAFT)).isFalse();
    }

    @Test
    void onlineRunShouldPassThroughQueuedWhileOfflineMustNot() {
        assertThat(Transitions.allows(RunStatus.PENDING, RunStatus.QUEUED, RunMode.ONLINE)).isTrue();
        assertThat(Transitions.allows(RunStatus.PENDING, RunStatus.QUEUED, RunMode.OFFLINE)).isFalse();

        assertThat(Transitions.allows(RunStatus.PENDING, RunStatus.EVALUATING, RunMode.OFFLINE)).isTrue();
        assertThat(Transitions.allows(RunStatus.PENDING, RunStatus.EVALUATING, RunMode.ONLINE)).isFalse();
    }

    @Test
    void anyNonTerminalRunShouldBeCancellable() {
        assertThat(Transitions.allows(RunStatus.QUEUED, RunStatus.CANCELLED, RunMode.ONLINE)).isTrue();
        assertThat(Transitions.allows(RunStatus.RUNNING, RunStatus.CANCELLED, RunMode.ONLINE)).isTrue();
        assertThat(Transitions.allows(RunStatus.EVALUATING, RunStatus.CANCELLED, RunMode.OFFLINE)).isTrue();
        assertThat(Transitions.allows(RunStatus.COMPLETED, RunStatus.CANCELLED, RunMode.ONLINE)).isFalse();
    }

    /**
     * 终态不可回退：重试靠**新增 Attempt**，不是把同一个任务掰回运行态。
     *
     * <p>V3 之前这条不变量写在 {@code JobStatus} 上（{@code evaluation_jobs} 已随 V10 删除）。
     * 任务合并之后，同一件事落到了 {@code AttemptStatus} 上——Attempt 是唯一记录
     * "第几次尝试"的东西，它不可回退，Run 才不会出现"FAILED 却又在跑"的鬼状态。
     */
    @Test
    void attemptShouldNotReturnFromTerminalBecauseRetryAddsAnotherAttempt() {
        assertThat(Transitions.allows(AttemptStatus.RUNNING, AttemptStatus.COMPLETED)).isTrue();
        assertThat(Transitions.allows(AttemptStatus.RUNNING, AttemptStatus.FAILED)).isTrue();
        assertThat(Transitions.allows(AttemptStatus.RUNNING, AttemptStatus.TIMED_OUT)).isTrue();
        assertThat(Transitions.allows(AttemptStatus.FAILED, AttemptStatus.RUNNING)).isFalse();
        assertThat(Transitions.allows(AttemptStatus.COMPLETED, AttemptStatus.RUNNING)).isFalse();
        assertThat(Transitions.allows(AttemptStatus.TIMED_OUT, AttemptStatus.RUNNING)).isFalse();
    }

    /**
     * Run 的终态只有一个例外可以离开：{@code COMPLETED → EVALUATING}，因为重评要重开一轮。
     *
     * <p>V3 之前"批次能不能从头再跑"由 {@code BatchStatus} 守（已随 V10 删除）；
     * 批次没了，唯一还允许"从终态再往前走"的场景就是重评，而它只走到 EVALUATING，
     * 不能直接跳回 RUNNING——跳回 RUNNING 意味着重跑 Agent，那正是重评刻意不做的事。
     */
    @Test
    void onlyReevaluationMayLeaveRunTerminalAndOnlyToEvaluating() {
        assertThat(Transitions.allows(RunStatus.COMPLETED, RunStatus.EVALUATING, RunMode.ONLINE))
                .as("重评：已完成 → 待评测").isTrue();
        assertThat(Transitions.allows(RunStatus.COMPLETED, RunStatus.RUNNING, RunMode.ONLINE))
                .as("重评不重跑 Agent，不能直接回到运行态").isFalse();
        assertThat(Transitions.allows(RunStatus.FAILED, RunStatus.EVALUATING, RunMode.ONLINE))
                .as("执行失败的 Run 没有可评的输出").isFalse();
        assertThat(Transitions.allows(RunStatus.EVALUATING, RunStatus.RUNNING, RunMode.OFFLINE))
                .as("已封口的 Run 被领取评测时置成 RUNNING").isTrue();
    }

    @Test
    void annotationReturnShouldGoBackToClaimed() {
        assertThat(Transitions.allows(AnnotationTaskStatus.SUBMITTED, AnnotationTaskStatus.RETURNED)).isTrue();
        assertThat(Transitions.allows(AnnotationTaskStatus.RETURNED, AnnotationTaskStatus.CLAIMED)).isTrue();
        assertThat(Transitions.allows(AnnotationTaskStatus.REVIEWED, AnnotationTaskStatus.CLAIMED)).isFalse();
    }

    @Test
    void publishedVersionMustNotGoBackToDraft() {
        assertThat(Transitions.allows(VersionStatus.DRAFT, VersionStatus.PUBLISHED)).isTrue();
        assertThat(Transitions.allows(VersionStatus.PUBLISHED, VersionStatus.ARCHIVED)).isTrue();
        assertThat(Transitions.allows(VersionStatus.PUBLISHED, VersionStatus.DRAFT)).isFalse();
        assertThat(Transitions.allows(VersionStatus.ARCHIVED, VersionStatus.PUBLISHED)).isFalse();
    }

    @Test
    void draftShouldBeArchivableButArchivedStaysTerminal() {
        // 2026-10-18 裁决：草稿可以丢弃（归档），归档后不可回到任何可写状态
        assertThat(Transitions.allows(VersionStatus.DRAFT, VersionStatus.ARCHIVED)).isTrue();
        assertThat(Transitions.allows(VersionStatus.ARCHIVED, VersionStatus.DRAFT)).isFalse();
        assertThat(Transitions.allows(VersionStatus.ARCHIVED, VersionStatus.PUBLISHED)).isFalse();
        assertThat(Transitions.allows(VersionStatus.ARCHIVED, VersionStatus.ARCHIVED)).isFalse();
    }

    @Test
    void requireShouldThrowConflictWithSpecificErrorCode() {
        assertThatThrownBy(() -> Transitions.require(ExperimentStatus.DRAFT, ExperimentStatus.RUNNING))
                .isInstanceOf(BusinessException.class)
                .extracting(ex -> ((BusinessException) ex).getErrorCode())
                .isEqualTo(ErrorCode.INVALID_STATE_TRANSITION);
    }
}
