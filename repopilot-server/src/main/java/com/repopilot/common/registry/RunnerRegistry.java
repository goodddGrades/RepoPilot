package com.repopilot.common.registry;

import com.repopilot.common.state.RunnerType;
import org.springframework.stereotype.Component;

import java.util.EnumSet;
import java.util.List;
import java.util.Set;

/**
 * 已注册的 Runner 与能力声明。
 *
 * <p>注册表回答的是"**有没有适配器**"，不是"本机装没装 CLI"：后者由 Worker 启动时
 * 通过 {@code RUN:<type>} 声明，服务端只按声明的能力派活。两者缺一不可——
 * 只注册不声明，实验会排队到超时；只声明不注册，Worker 上线就被 400 拒掉。
 *
 * <ul>
 *   <li>{@link RunnerType#MOCK}：内置模拟执行，用于流程自检，不产生真实调用。</li>
 *   <li>{@link RunnerType#CUSTOM}：Worker 侧 {@code CliCodingAgentRunner}，
 *       驱动本机已认证的 CLI（claude / codebuddy 等，具体由
 *       {@code WORKER_RUNNER_CLI} + {@code WORKER_RUNNER_CLI_FLAVOR} 决定）。</li>
 *   <li>{@link RunnerType#CODEX}：枚举与数据库里存在，但**没有专用适配器**。
 *       需要跑 Codex CLI 时请用 CUSTOM 并把 flavor 设为 {@code codex}——
 *       为同一个进程再开一个"专用 Runner"只会让配置文件出现两套等价写法。</li>
 * </ul>
 *
 * <p>能力字符串格式遵循 API 契约：{@code RUN:MOCK}、{@code EVAL:<evaluatorKey>}。
 * V3 之后 {@code RUN:*} 是唯一影响任务领取的能力——评测与执行合成一个任务，
 * 评测能力不再筛选队列。{@code EVAL:*} 仍被解析并记录（旧 Worker 仍会声明），
 * 但不再决定"领不领得到任务"。
 */
@Component
public class RunnerRegistry {

    private static final Set<RunnerType> REGISTERED =
            EnumSet.of(RunnerType.MOCK, RunnerType.CUSTOM);
    private static final Set<TaskType> MOCK_TASKS =
            EnumSet.of(TaskType.AGENT_TASK, TaskType.LLM_CALL);
    /**
     * CLI Runner 只声明 AGENT_TASK。
     *
     * <p>它是"给一个工作目录、跑多步、交回改动"的执行器，没有"单次大模型调用"这种
     * 形态；把 {@code LLM_CALL} 也标成支持，等于让 {@code LLM_CALL} 样本被派给它，
     * 然后在提示词里假装自己调了一次模型——失败原因会非常难查。
     */
    private static final Set<TaskType> CLI_TASKS = EnumSet.of(TaskType.AGENT_TASK);

    /** 无状态判断：供 {@link WorkerCapabilities} 这类静态解析器复用，避免为了校验格式去建 Bean。 */
    public static boolean isRegisteredType(RunnerType type) {
        return type != null && REGISTERED.contains(type);
    }

    /** 已注册类型，用于错误提示。写死一句话容易和 {@link #REGISTERED} 漂移。 */
    public static String registeredNames() {
        return REGISTERED.stream().map(Enum::name).sorted().toList().toString();
    }

    /**
     * 未注册时的完整提示。
     *
     * <p>CODEX 需要单独解释：它不是"忘了注册"，而是"有等价写法"。
     * 只说"未注册"，运维会去翻注册表；说清楚该用 CUSTOM + flavor，才真的能自愈。
     */
    public static String unregisteredHint(RunnerType type) {
        String base = "Runner 未注册: " + type + "（已注册: " + registeredNames() + "）";
        if (type == RunnerType.CODEX) {
            return base + "；需要跑 Codex CLI 请改用 CUSTOM 并把 "
                    + "WORKER_RUNNER_CLI_FLAVOR 设为 codex";
        }
        return base;
    }

    public boolean isRegistered(RunnerType type) {
        return isRegisteredType(type);
    }

    public Set<TaskType> supportedTasks(RunnerType type) {
        if (type == RunnerType.MOCK) {
            return Set.copyOf(MOCK_TASKS);
        }
        if (type == RunnerType.CUSTOM) {
            return Set.copyOf(CLI_TASKS);
        }
        return Set.of();
    }

    public boolean supports(RunnerType type, TaskType taskType) {
        return isRegistered(type) && supportedTasks(type).contains(taskType);
    }

    public String capability(RunnerType type) {
        return "RUN:" + type.name();
    }

    /**
     * 从 Worker 声明的能力里解析出可领取的 Runner 类型。
     *
     * <p>未知格式直接 400：把拼错的能力静默忽略，会让 Worker 一直"领取成功但什么也拿不到"，
     * 排查成本远高于启动时失败。
     *
     * <p>TASK-007 起完整解析（含 {@code EVAL:*}）由 {@link WorkerCapabilities} 负责；
     * 本方法保留给只关心执行能力的调用方。
     */
    public List<RunnerType> parseCapabilities(List<String> capabilities) {
        return WorkerCapabilities.parse(capabilities).runners();
    }
}
