package com.repopilot.modules.experiment.dto;

import com.fasterxml.jackson.databind.JsonNode;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;

/**
 * Worker 协议 DTO（{@code /internal/v1}）。
 *
 * <p>所有请求都用 record 承载"已经过字段级校验"的值；原始 {@link JsonNode} 只在
 * 事件与配置这类自由结构上保留。响应里绝不回传 {@code leaseTokenHash}。
 *
 * <p><b>V3：一题一任务。</b>协议里只有一种任务——一个 Run。Worker 领到它之后，
 * 在执行阶段跑 Agent、在评测阶段跑规则/单测/Judge；两个阶段都在本地一次做完，
 * 最终用一次 {@code /complete} 把输出、轨迹清单、每个方案项的结论一起交回。
 * 因此这里不再有"评测 Job"的请求/响应形状：{@code jobId}、{@code JobCompleteRequest}
 * 之类的字段随 {@code evaluation_jobs} 一起消失。
 *
 * <p>评测结果仍然要能被"只重评、不重跑 Agent"地复算，所以 {@link RunInput#phase()}
 * 区分两种领到的任务：{@code EXECUTE_AND_EVALUATE}（首次）与 {@code EVALUATE_ONLY}
 * （离线导入与重评）。后者带 {@link RunInput#runSnapshot()}，Worker 直接拿已封口的
 * 输出评测，不再调 Agent。
 */
public final class WorkerDtos {

    private WorkerDtos() {
    }

    public record ClaimRequest(String workerId, List<String> capabilities, Integer maxTasks) {
    }

    /**
     * 按 ID 抢占。
     *
     * <p>{@code id} 就是消息信封里的 {@code aggregateId}（{@code run.ready} → runId），
     * Worker 不需要自己拼。{@code kind} 只为向后兼容保留：V3 只有 {@code RUN} 一种任务，
     * 传别的值会被拒绝，而不是被静默忽略。
     *
     * <p>有意不带 {@code maxTasks}：一条消息只对应一个任务，
     * 并发度由 Worker 本地执行槽决定，而不是由一次请求领几个决定。
     */
    public record ClaimOneRequest(String workerId, String kind, String id, List<String> capabilities) {
    }

    public record ClaimResult(List<WorkItem> tasks) {
    }

    /**
     * 一个可执行任务：一个 Run。
     *
     * <p>{@code leaseToken} 明文只在这里出现一次；它不写入日志、不写数据库。
     *
     * <p>{@code input} 是自由结构而不是固定 record：它要能同时表达"跑 Agent 再评测"
     * 与"只评测"两种形态（见 {@link RunInput}）。用一个字段承载、按 {@code phase} 解释，
     * 比在一个 record 里堆十几个只对一种形态有意义的字段更不容易误用。
     */
    public record WorkItem(String kind,
                           String runId,
                           String attemptId,
                           int attemptNo,
                           String leaseToken,
                           Instant leaseUntil,
                           Instant deadlineAt,
                           JsonNode input) {
    }

    /** 任务阶段。{@code EXECUTE_AND_EVALUATE} 首次执行；{@code EVALUATE_ONLY} 离线导入与重评。 */
    public static final String PHASE_EXECUTE_AND_EVALUATE = "EXECUTE_AND_EVALUATE";
    public static final String PHASE_EVALUATE_ONLY = "EVALUATE_ONLY";

    /**
     * 一个 Run 的完整输入。
     *
     * @param phase          {@link #PHASE_EXECUTE_AND_EVALUATE} 或 {@link #PHASE_EVALUATE_ONLY}
     * @param evalRound      本次评测轮次：首次为 1，每次重评递增
     * @param planVersionId  本 Run 冻结的评测方案版本；Worker 按它给出的方案项逐个产出结论
     * @param planItems      方案项清单（含算子定义与配置），顺序即执行顺序
     * @param runSnapshot    仅 {@code phase=EVALUATE_ONLY} 时非空：已封口的输出与轨迹清单
     */
    public record RunInput(String experimentId,
                           String targetKey,
                           String agentVersionId,
                           String runnerType,
                           JsonNode agentConfig,
                           JsonNode budget,
                           CasePayload datasetCase,
                           String phase,
                           int evalRound,
                           String planVersionId,
                           List<PlanItemPayload> planItems,
                           RunSnapshot runSnapshot) {
    }

    public record CasePayload(String caseId,
                              String caseKey,
                              String taskType,
                              JsonNode input,
                              JsonNode expected,
                              JsonNode metadata) {
    }

    /** 一个待评测方案项：Worker 必须为每个 {@code required=true} 的项交回且只交回一条结论。 */
    public record PlanItemPayload(String planItemId,
                                  int executionOrder,
                                  boolean required,
                                  EvaluatorPayload evaluator,
                                  JsonNode config) {
    }

    public record EvaluatorPayload(String key, int version, String type, String implementationRef) {
    }

    /**
     * 已封口的执行结果（{@code phase=EVALUATE_ONLY}）。
     *
     * <p>只描述<b>已封口</b>的执行结果：被拒绝或失败的 Attempt 不会出现在这里，
     * 失败重试的 Trace 也不会被合并进一次成功调用。离线 Run 没有 Attempt，
     * {@code acceptedAttemptId} 为 null，{@code trace.eventsUrl} 不带 attemptId 过滤。
     */
    public record RunSnapshot(String runId,
                              String mode,
                              String taskOutcome,
                              String acceptedAttemptId,
                              JsonNode output,
                              String outputArtifactId,
                              JsonNode usage,
                              CasePayload datasetCase,
                              TraceSnapshot trace) {
    }

    /**
     * 封口轨迹的读取凭据。
     *
     * <p>{@code eventsUrl} 是后端相对路径，Worker 只能读这一个 Run 的已封口事件；
     * {@code manifestSha256} 与 {@code eventCount} 用于校验"读到的就是封口时的清单"，
     * 数量或摘要不符时按技术错误处理，不拿残缺轨迹去判分。
     */
    public record TraceSnapshot(boolean sealed, String eventsUrl, int eventCount, String manifestSha256) {
    }

    public record HeartbeatRequest(String leaseToken) {
    }

    public record HeartbeatResult(Instant leaseUntil, Instant deadlineAt, boolean cancelled) {
    }

    public record EventItem(String eventId,
                            String eventType,
                            Instant occurredAt,
                            Long sequenceNo,
                            String traceId,
                            String spanId,
                            String parentSpanId,
                            String sourceEventId,
                            String artifactId,
                            JsonNode payload) {
    }

    public record EventsRequest(String leaseToken, List<EventItem> events) {
    }

    public record EventAckItem(String eventId, String status) {
    }

    public record EventsResult(List<EventAckItem> items) {
    }

    /**
     * 完成回调：执行结果与评测结论一次交回。
     *
     * <p>{@code evaluations} 必须覆盖该 Run 方案里全部 {@code required} 方案项，且
     * 每项最多一条。缺项由后端拒绝（400）而不是默默记成"没评测"——方案是执行前
     * 就冻结的，漏跑一个必需算子属于协议错误，不是可以留在报告里慢慢发现的瑕疵。
     *
     * <p>可选方案项（{@code required=false}）允许不交，用于"这个样本不适用该算子"。
     */
    public record CompleteRequest(String leaseToken,
                                  String taskOutcome,
                                  JsonNode output,
                                  String outputArtifactId,
                                  JsonNode usage,
                                  JsonNode observationMetadata,
                                  Integer expectedEventCount,
                                  String eventManifestSha256,
                                  List<EvaluationResultInput> evaluations) {
    }

    /**
     * 一条评测结论。
     *
     * <p>语义与旧的 {@code JobCompleteRequest} 一致：{@code verdict=FAIL} 是<b>质量</b>失败，
     * 任务仍然算完成；只有 Worker 自己跑挂了（Judge 调不通、样本读不到）才走 {@code /fail}，
     * 由它决定整个 Run 是否重试。
     */
    public record EvaluationResultInput(String planItemId,
                                        String verdict,
                                        BigDecimal score,
                                        String reason,
                                        JsonNode evidence,
                                        JsonNode result,
                                        String generatedBy) {
    }

    public record CompleteResult(String attemptId, String status, int evaluationCount) {
    }

    public record FailRequest(String leaseToken,
                              String errorCode,
                              String errorMessage,
                              Boolean retryableHint,
                              JsonNode usage) {
    }

    /**
     * 失败回执。
     *
     * <p>{@code retryTier} 与 {@code retryRoutingKey} 只在 {@code retryScheduled=true}
     * 时有意义：Worker 拿这个键把唤醒重投到对应的 TTL 等待队列
     * （{@code retry.5s / retry.30s / retry.120s}），到期由 broker 自动吐回主队列。
     *
     * <p>为什么档位由服务端给：档位与"还剩几次重试预算"是同一份配置
     * （{@code repopilot.worker.retry-tiers}）。让 Worker 自己数，就会出现
     * Java 改配置、Python 仍按旧表投递的第二份真相。
     */
    public record FailResult(String attemptId,
                             String status,
                             String runId,
                             boolean retryScheduled,
                             Instant nextRetryAt,
                             int retryTier,
                             String retryRoutingKey) {
    }

    public record ArtifactView(String id,
                               String runId,
                               String artifactType,
                               String contentType,
                               long sizeBytes,
                               String sha256,
                               String status,
                               Instant createdAt) {
    }
}
