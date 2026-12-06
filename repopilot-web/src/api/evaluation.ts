import { getJson, postJson } from '@/api/http'
import type { ReevaluationView } from '@/types/domain'

/**
 * 评测接口（V3）。
 *
 * V3 把「执行」和「评测」合成一次 Worker 调用，因此这里**没有**「创建评测任务/批次」
 * 这类接口：一题一任务，Worker 领走 Run 之后一条龙跑完并把结论一次交回。
 *
 * 剩下的只有两件事：
 * 1. 重评——对已完成的 Run 重新打分（**不重跑 Agent**），载体从"新批次"换成"下一轮"；
 * 2. 查某个 Run 出现过哪些轮次，供前端做"切回旧轮对比"的选择器。
 *
 * 轮次明细本身在 `GET /v1/runs/{id}` 的 `evaluationRounds` 里，不需要额外请求。
 */

export interface ReevaluationPayload {
  /**
   * 评测方案版本。不传则沿用实验当前绑定的版本；
   * 传新版本即可对比"同一批 Run、两套算法"的结论。
   */
  planVersionId?: string
  /** 必填：本版本不支持按条件批量选择，必须点名具体 Run */
  runIds: string[]
}

/**
 * 触发一轮重评。
 *
 * 只接受已封口且 COMPLETED 的 Run（否则 409 INVALID_STATE_TRANSITION）；
 * 幂等键沿用 `Idempotency-Key` 约定——同一个 key 重发返回原回执，不会重复加分。
 */
export function createReevaluation(
  experimentId: string,
  payload: ReevaluationPayload,
  idempotencyKey?: string,
): Promise<ReevaluationView> {
  return postJson<ReevaluationView>(
    `/v1/experiments/${experimentId}/reevaluations`,
    payload,
    idempotencyKey,
  )
}

/** 该 Run 出现过的评测轮次（升序）。空数组表示还没有任何结论。 */
export function listEvaluationRounds(runId: string): Promise<number[]> {
  return getJson<number[]>(`/v1/runs/${runId}/evaluation-rounds`)
}
