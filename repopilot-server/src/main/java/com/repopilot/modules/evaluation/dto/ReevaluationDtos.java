package com.repopilot.modules.evaluation.dto;

import java.time.Instant;
import java.util.List;

/**
 * 重评请求/响应的对外形状。
 *
 * <p>重评的语义（与 V2 的"新批次"等价，但载体从批次换成轮次）：
 * <b>只重新打分，不重跑 Agent</b>。因此它只接受已封口的 Run，
 * 并且会在这些 Run 上把 {@code eval_round} 加一，历史轮次的结论原样保留。
 */
public final class ReevaluationDtos {

    private ReevaluationDtos() {
    }

    /** 返回给调用方的结果：这次开了第几轮、影响了多少个 Run。 */
    public record ReevaluationView(String experimentId,
                                   int evalRound,
                                   int runCount,
                                   String planVersionId,
                                   List<String> sampleRunIds,
                                   Instant createdAt) {
    }
}
