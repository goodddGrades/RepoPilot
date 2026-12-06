import { getJson } from '@/api/http'
import { buildQuery } from '@/api/query'
import type { ExperimentReport, ReportQuery } from '@/types/report'

/**
 * 报告接口（TASK-010）。
 *
 * 纯只读：不带幂等键，也不做任何写操作。参数都有契约默认值
 * （`evalRound=最新轮`、`annotationView=AUTOMATIC`），这里**只把用户显式选过的
 * evalRound 传下去**——默认值由后端决定，前端再抄一份就会漂移。
 */
export function getExperimentReport(
  experimentId: string,
  query: ReportQuery = {},
): Promise<ExperimentReport> {
  return getJson<ExperimentReport>(
    `/v1/experiments/${experimentId}/report${buildQuery({
      evalRound: query.evalRound,
      baselineTargetKey: query.baselineTargetKey,
      candidateTargetKey: query.candidateTargetKey,
      annotationView: query.annotationView ?? 'AUTOMATIC',
    })}`,
  )
}
