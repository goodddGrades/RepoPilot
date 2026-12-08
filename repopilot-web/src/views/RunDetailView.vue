<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ArrowLeft, Refresh } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'

import * as annotationApi from '@/api/annotations'
import * as experimentApi from '@/api/experiments'
import TracePanel from '@/components/TracePanel.vue'
import type {
  AttemptStatus,
  EvaluationItemView,
  EvaluationRoundView,
  RunDetail,
  RunMode,
  RunStatus,
  Verdict,
} from '@/types/domain'
import { formatTime, stringifyJson, toastError } from '@/utils/feedback'

const route = useRoute()
const router = useRouter()
const runId = computed(() => String(route.params.id ?? ''))

const detail = ref<RunDetail | null>(null)
const loading = ref(false)

const runStatusText = experimentApi.RUN_STATUS_TEXT
const runStatusTag = experimentApi.RUN_STATUS_TAG

const ATTEMPT_STATUS_TEXT: Record<AttemptStatus, string> = {
  RUNNING: '执行中',
  COMPLETED: '已完成',
  FAILED: '失败',
  TIMED_OUT: '超时',
  CANCELLED: '已取消',
}

/** 判定文案：INDETERMINATE 不是"没评"，是"评了但无法下结论"；页面必须区分这两者。 */
const VERDICT_TEXT: Record<Verdict, string> = {
  PASS: '通过',
  FAIL: '未通过',
  INDETERMINATE: '无法判定',
  NOT_APPLICABLE: '不适用',
}

const VERDICT_TAG: Record<Verdict, 'success' | 'danger' | 'warning' | 'info'> = {
  PASS: 'success',
  FAIL: 'danger',
  INDETERMINATE: 'warning',
  NOT_APPLICABLE: 'info',
}

/**
 * Judge 的审计字段一律从结论自带的 result 里取，缺失就显示"未知"。
 * 绝不因为字段缺失就显示 0 或空字符串——那会把"没拿到"说成"确实是 0"。
 */
function judgeResult(row: EvaluationItemView): Record<string, unknown> {
  return (row.result as Record<string, unknown> | undefined) ?? {}
}

function judgeFact(row: EvaluationItemView, key: string): string {
  const value = judgeResult(row)[key]
  return value == null ? '' : String(value)
}

function judgeQuotes(row: EvaluationItemView): string[] {
  const quotes = judgeResult(row).evidenceQuotes
  return Array.isArray(quotes) ? quotes.map((item) => String(item)) : []
}

function judgeAttempts(row: EvaluationItemView): string {
  const attempts = judgeResult(row).attempts
  if (!Array.isArray(attempts)) {
    return '-'
  }
  return `${attempts.length} 次（含重试）`
}

function judgeCost(row: EvaluationItemView): string {
  const result = judgeResult(row)
  const cost = result.costUsd
  const currency = result.currency
  if (typeof cost !== 'number' || !Number.isFinite(cost)) {
    return ''
  }
  return `${currency ?? 'USD'} ${cost.toFixed(6)}`
}

function judgeElapsed(row: EvaluationItemView): string {
  const elapsed = judgeResult(row).elapsedMs
  if (typeof elapsed !== 'number' || !Number.isFinite(elapsed)) {
    return ''
  }
  return elapsed >= 1000 ? `${(elapsed / 1000).toFixed(2)} 秒` : `${Math.round(elapsed)} 毫秒`
}

async function load(): Promise<void> {
  if (!runId.value) {
    return
  }
  loading.value = true
  try {
    detail.value = await experimentApi.getRun(runId.value)
    // 刷新后回到最新轮：默认展示"现在的结论"，要对比旧轮再手动切
    activeRoundIndex.value = -1
  } catch (error) {
    toastError(error, '加载 Run 详情失败')
  } finally {
    loading.value = false
  }
}

onMounted(load)

const run = computed(() => detail.value?.run ?? null)
const attempts = computed(() => detail.value?.attempts ?? [])

/**
 * 轮次按服务端给的升序排列，默认选中最新一轮。
 *
 * 选 `rounds.length - 1` 而不是按 round 编号找：服务端保证升序，
 * 但编号可能有跳号（例如某轮重评失败），用长度取末位才是"最新"。
 */
const rounds = computed<EvaluationRoundView[]>(() => detail.value?.evaluationRounds ?? [])
const activeRoundIndex = ref(-1)

const effectiveRoundIndex = computed(() => {
  if (!rounds.value.length) {
    return -1
  }
  const index = activeRoundIndex.value
  return index >= 0 && index < rounds.value.length ? index : rounds.value.length - 1
})

const activeRound = computed<EvaluationRoundView | null>(
  () => rounds.value[effectiveRoundIndex.value] ?? null,
)

const activeItems = computed<EvaluationItemView[]>(() => activeRound.value?.items ?? [])

/** 该轮里显式给出 PASS/FAIL 的条数，用来区分"没跑"和"跑了但都没结论"。 */
const decidedCount = computed(
  () => activeItems.value.filter((item) => item.verdict === 'PASS' || item.verdict === 'FAIL').length,
)

/** 评测结果尚未产生：这只是"待评测"，页面必须显式说明，不能让人误读成 0 分或通过。 */
const evaluationPending = computed(
  () => run.value?.status === 'EVALUATING' && rounds.value.length === 0,
)

/**
 * 该 Run 是否需要人来判断。
 *
 * 判定规则与后端派单建议一致：技术状态失败（算不出结论），
 * 或已完成但任一方案项判 FAIL（机器认为质量不达标）。
 * 全部 PASS 的 Run 不提示——那会让"提交人工复核"变成无意义的点击。
 */
const needsHumanReview = computed(() => {
  const current = run.value
  if (!current) {
    return false
  }
  if (current.status === 'FAILED' || current.status === 'TIMED_OUT' || current.status === 'CANCELLED') {
    return true
  }
  return activeItems.value.some((item) => item.verdict === 'FAIL')
})

const creatingTask = ref(false)

async function createReviewTask(): Promise<void> {
  creatingTask.value = true
  try {
    // 不传 evaluationPlanItemId：按 Run 建任务，覆盖"这个 Run 整体需要人看"，
    // 而不是替标注人预设"问题出在某个算子上"。轮次固定为当前正在看的那一轮，
    // 免得复核途中又发生重评，任务被解读成"复核最新分数"。
    await annotationApi.createAnnotationTask(
      runId.value,
      undefined,
      activeRound.value?.round ?? undefined,
    )
    ElMessage.success('已创建人工复核任务，可在「标注与报告」中处理')
    await router.push('/annotations')
  } catch (error) {
    toastError(error, '创建人工复核任务失败')
  } finally {
    creatingTask.value = false
  }
}

/**
 * 代码修复题的"结论"是 diff，不是那段总结文本。
 *
 * 单独拎出来展示，而不是让它混在 output 的 JSON 里被挤成一行：
 * 一行 JSON 里的 `\n` 转义既看不出改了哪个文件，也没法逐行读。
 */
const patchText = computed(() => {
  const output = detail.value?.output
  if (!output || typeof output !== 'object') {
    return ''
  }
  const patch = (output as Record<string, unknown>).patch
  return typeof patch === 'string' ? patch : ''
})

const patchBaseCommit = computed(() => {
  const output = detail.value?.output
  const value = output && typeof output === 'object'
    ? (output as Record<string, unknown>).baseCommit
    : undefined
  return typeof value === 'string' ? value : ''
})

const patchRepo = computed(() => {
  const output = detail.value?.output
  const value = output && typeof output === 'object'
    ? (output as Record<string, unknown>).repoUrl
    : undefined
  return typeof value === 'string' ? value : ''
})

const patchFiles = computed<string[]>(() => {
  const output = detail.value?.output
  const value = output && typeof output === 'object'
    ? (output as Record<string, unknown>).changedFiles
    : undefined
  return Array.isArray(value) ? value.map((item) => String(item)) : []
})

/** 超过这个行数先折叠：一个补丁可能有上千行，全渲染会让页面卡住。 */
const PATCH_PREVIEW_LINES = 400
const patchExpanded = ref(false)

const patchLines = computed(() => patchText.value.split('\n'))

const visiblePatchLines = computed(() => {
  if (patchExpanded.value || patchLines.value.length <= PATCH_PREVIEW_LINES) {
    return patchLines.value
  }
  return patchLines.value.slice(0, PATCH_PREVIEW_LINES)
})

/** diff 行着色：只区分增删与文件头，不做语法高亮（那需要知道语言，猜错比不猜更糟）。 */
function patchLineClass(line: string): string {
  if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff --git')) {
    return 'patch-line--meta'
  }
  if (line.startsWith('@@')) {
    return 'patch-line--hunk'
  }
  if (line.startsWith('+')) {
    return 'patch-line--add'
  }
  if (line.startsWith('-')) {
    return 'patch-line--del'
  }
  return ''
}

/**
 * output 里的 patch 已经在上面的卡片里逐行展示，这里从 JSON 中摘掉，
 * 避免同一份内容在页面上出现两次、而且第二次是转义过的。
 */
const outputText = computed(() => {
  const output = detail.value?.output
  if (output && typeof output === 'object' && patchText.value) {
    const { patch: _patch, ...rest } = output as Record<string, unknown>
    return stringifyJson(rest) || '（无输出正文）'
  }
  return stringifyJson(output) || '（无输出正文）'
})
const observationText = computed(() => stringifyJson(detail.value?.observationMetadata) || '（无）')

const runMode = computed<RunMode>(() => (run.value?.mode as RunMode) ?? 'ONLINE')

/** 轨迹完整度来自服务端派生元数据；缺失就按"未知"展示，不假定完整。 */
const traceCoverage = computed(() => {
  const meta = detail.value?.observationMetadata
  if (meta && typeof meta === 'object' && 'traceCoverage' in meta) {
    return String((meta as Record<string, unknown>).traceCoverage ?? '')
  }
  return ''
})
</script>

<template>
  <div class="page" v-loading="loading">
    <header class="page__header">
      <div>
        <el-button
          link
          :icon="ArrowLeft"
          @click="run ? router.push(`/experiments/${run.experimentId}`) : router.push('/experiments')"
        >
          返回实验
        </el-button>
        <h1 class="page__title" style="margin-top: 8px">Run 执行证据</h1>
        <p class="page__subtitle">
          <span class="mono">{{ runId }}</span>
          <span v-if="run"> · {{ run.caseKey ?? run.datasetCaseId }} · 第 {{ run.repeatIndex }} 次</span>
        </p>
      </div>
      <div class="page__toolbar-group">
        <el-tag v-if="run" :type="runStatusTag[run.status as RunStatus]" effect="dark">
          {{ runStatusText[run.status as RunStatus] }}
        </el-tag>
        <el-button
          v-if="run && needsHumanReview"
          type="warning"
          plain
          :loading="creatingTask"
          @click="createReviewTask"
        >
          提交人工复核
        </el-button>
        <el-button :icon="Refresh" @click="load">刷新</el-button>
      </div>
    </header>

    <el-alert
      v-if="run && needsHumanReview"
      type="warning"
      show-icon
      :closable="false"
      title="该 Run 需要人工判断"
      description="自动评测判未通过或算不出结论。提交人工复核后，标注人给出的结论会单独存放，不会覆盖这里的自动结果。"
    />

    <el-alert
      v-if="evaluationPending"
      type="warning"
      show-icon
      :closable="false"
      title="执行已结束，评测尚未产出结论"
      description="Run 已封口，评测还在跑（或刚被重评推进到下一轮）。评分由同一个 Worker 在交回执行结果时一并写入，本页现在显示的是执行结果，不是评测结论。"
    />

    <el-card v-if="run" class="page__card" shadow="never">
      <el-descriptions :column="3" border>
        <el-descriptions-item label="结果">{{ run.taskOutcome }}</el-descriptions-item>
        <el-descriptions-item label="尝试次数">{{ run.attemptCount }}</el-descriptions-item>
        <el-descriptions-item label="接受 Attempt">
          <span class="mono">{{ run.acceptedAttemptId ?? '-' }}</span>
        </el-descriptions-item>
        <el-descriptions-item label="封口时间">{{ formatTime(run.sealedAt) }}</el-descriptions-item>
        <el-descriptions-item label="开始时间">{{ formatTime(run.startedAt) }}</el-descriptions-item>
        <el-descriptions-item label="结束时间">{{ formatTime(run.finishedAt) }}</el-descriptions-item>
        <el-descriptions-item label="Trace 事件数">{{ detail?.traceEventCount ?? 0 }}</el-descriptions-item>
        <el-descriptions-item label="Target">
          <span class="mono">{{ run.targetKey ?? run.experimentTargetId }}</span>
        </el-descriptions-item>
        <el-descriptions-item label="输出附件">
          <span class="mono">{{ detail?.outputArtifactId ?? '-' }}</span>
        </el-descriptions-item>
        <el-descriptions-item v-if="detail?.sourceSystem" label="来源">
          <span class="mono">{{ detail.sourceSystem }}</span>
          <span v-if="detail.sourceRecordId" class="muted"> · {{ detail.sourceRecordId }}</span>
        </el-descriptions-item>
      </el-descriptions>
    </el-card>

    <el-card class="page__card" shadow="never">
      <template #header>
        <div class="card-header">
          <span>执行尝试</span>
          <span class="muted">每次领取产生一条；超时/失联的 Attempt 也会保留，不做覆盖</span>
        </div>
      </template>
      <el-table :data="attempts" size="small" style="width: 100%">
        <el-table-column prop="attemptNo" label="#" width="60" />
        <el-table-column prop="workerId" label="Worker" min-width="160" />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            {{ ATTEMPT_STATUS_TEXT[row.status as AttemptStatus] }}
          </template>
        </el-table-column>
        <el-table-column label="租约到期" width="180">
          <template #default="{ row }">{{ formatTime(row.leaseUntil) }}</template>
        </el-table-column>
        <el-table-column label="硬截止" width="180">
          <template #default="{ row }">{{ formatTime(row.deadlineAt) }}</template>
        </el-table-column>
        <el-table-column label="错误" min-width="200">
          <template #default="{ row }">
            <span v-if="row.errorCode" class="mono">{{ row.errorCode }}</span>
            <span v-if="row.errorMessage" class="muted"> · {{ row.errorMessage }}</span>
            <span v-if="!row.errorCode && !row.errorMessage" class="muted">-</span>
          </template>
        </el-table-column>
        <template #empty>
          <el-empty description="还没有 Worker 领取过这个 Run" />
        </template>
      </el-table>
    </el-card>

    <TracePanel
      v-if="run"
      :run-id="runId"
      :mode="runMode"
      :attempts="attempts"
      :accepted-attempt-id="run.acceptedAttemptId"
      :trace-coverage="traceCoverage"
    />

    <el-card class="page__card" shadow="never">
      <template #header>
        <div class="card-header">
          <span>评测结论</span>
          <span class="muted">
            一题一任务：Worker 把执行结果与规则/Judge 结论一次性交回。重评只重新打分、不重跑 Agent，
            因此轮次会累积，历史轮次原样保留
          </span>
          <el-radio-group
            v-if="rounds.length > 1"
            :model-value="effectiveRoundIndex"
            size="small"
            style="margin-left: auto"
            @change="activeRoundIndex = Number($event)"
          >
            <el-radio-button v-for="(round, index) in rounds" :key="round.round" :value="index">
              第 {{ round.round }} 轮
            </el-radio-button>
          </el-radio-group>
        </div>
      </template>

      <el-empty
        v-if="!activeRound"
        description="还没有评测结论（Run 可能尚未封口，或评测仍在进行）"
      />

      <template v-else>
        <div class="round-meta">
          <span>第 <b>{{ activeRound.round }}</b> 轮</span>
          <span class="muted">
            方案版本 <span class="mono">{{ activeRound.planVersionId ?? '—' }}</span>
          </span>
          <span class="muted">
            {{ activeRound.items.length }} 个方案项，其中给出明确 PASS/FAIL 的 {{ decidedCount }} 个
          </span>
        </div>

        <el-alert
          v-if="activeRound.items.length > decidedCount"
          type="info"
          show-icon
          :closable="false"
          style="margin-bottom: 12px"
          title="有方案项没有给出 PASS/FAIL"
          description="没有判定不等于未通过，也不等于 0 分：可能是该算子只能给出无法判定/不适用，或这一轮还没跑到它。下表把两端分开标注，缺失项不会补 0。"
        />

        <el-table :data="activeRound.items" size="small" row-key="planItemId" style="width: 100%">
          <el-table-column type="expand">
            <template #default="{ row }">
              <div class="item-expand">
                <template v-if="row.verdict">
                  <template v-if="row.generatedBy === 'LLM'">
                    <div class="judge-banner">
                      本结论由模型 Judge 依据固定 rubric 给出，属于「模型判断」，不是规则计算的客观事实。
                    </div>
                    <el-descriptions :column="2" size="small" border class="judge-facts">
                      <el-descriptions-item label="评分标准 rubric">
                        <span class="mono">{{ judgeFact(row, 'rubricKey') || '-' }}</span>
                      </el-descriptions-item>
                      <el-descriptions-item label="prompt 版本">
                        <span class="mono">{{ judgeFact(row, 'promptVersion') || '-' }}</span>
                      </el-descriptions-item>
                      <el-descriptions-item label="模型">
                        <span class="mono">{{ judgeFact(row, 'model') || '-' }}</span>
                        <el-tag
                          v-if="judgeFact(row, 'provider') === 'stub'"
                          class="source-tag"
                          size="small"
                          type="danger"
                          effect="plain"
                        >测试桩，非真实调用</el-tag>
                      </el-descriptions-item>
                      <el-descriptions-item label="调用次数">
                        {{ judgeAttempts(row) }}
                      </el-descriptions-item>
                      <el-descriptions-item label="Judge 成本">
                        <span v-if="judgeCost(row)">{{ judgeCost(row) }}</span>
                        <span v-else class="muted">未知（供应商未回报）</span>
                      </el-descriptions-item>
                      <el-descriptions-item label="调用耗时">
                        <span v-if="judgeElapsed(row)">{{ judgeElapsed(row) }}</span>
                        <span v-else class="muted">-</span>
                      </el-descriptions-item>
                    </el-descriptions>
                    <div class="muted" style="margin-top: 8px">
                      模型引用的原文片段（引自被测输出，平台不代为扩写）
                    </div>
                    <ul v-if="judgeQuotes(row).length" class="judge-quotes">
                      <li v-for="(quote, index) in judgeQuotes(row)" :key="index" class="mono">
                        {{ quote }}
                      </li>
                    </ul>
                    <div v-else class="muted">模型没有引用具体片段。</div>
                  </template>
                  <div class="muted">评分依据（evidence）——只引用本 Run 的事件、附件或数据集字段</div>
                  <pre class="json-block">{{ stringifyJson(row.evidence) || '（无）' }}</pre>
                  <div class="muted" style="margin-top: 8px">结构化结果（result）</div>
                  <pre class="json-block">{{ stringifyJson(row.result) || '（无）' }}</pre>
                </template>
                <div v-else class="muted">
                  这一轮没有产出该项结论。缺失就是缺失——它既不算通过，也不算 0 分。
                </div>
              </div>
            </template>
          </el-table-column>
          <el-table-column prop="executionOrder" label="顺序" width="70" />
          <el-table-column label="算子" min-width="200">
            <template #default="{ row }">
              <span class="mono">{{ row.evaluatorKey }}</span>
              <span class="muted"> v{{ row.evaluatorVersion }}</span>
            </template>
          </el-table-column>
          <el-table-column label="类型" width="110">
            <template #default="{ row }">
              <span class="mono">{{ row.evaluatorType }}</span>
            </template>
          </el-table-column>
          <el-table-column label="必需" width="70">
            <template #default="{ row }">{{ row.required ? '是' : '否' }}</template>
          </el-table-column>
          <el-table-column label="判定" width="190">
            <template #default="{ row }">
              <el-tag
                v-if="row.verdict"
                :type="VERDICT_TAG[row.verdict as Verdict]"
                size="small"
                effect="plain"
              >
                {{ VERDICT_TEXT[row.verdict as Verdict] }}
              </el-tag>
              <span v-else class="muted">未产出结论</span>
              <el-tooltip
                v-if="row.generatedBy === 'LLM'"
                content="该结论由模型 Judge 给出，不是规则计算的客观事实"
                placement="top"
              >
                <el-tag class="source-tag" size="small" type="warning" effect="plain">模型判断</el-tag>
              </el-tooltip>
              <el-tooltip
                v-else-if="row.generatedBy === 'TEST'"
                content="该结论来自执行可信测试命令的退出码"
                placement="top"
              >
                <el-tag class="source-tag" size="small" type="info" effect="plain">测试执行</el-tag>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column label="分数" width="90">
            <template #default="{ row }">
              <span v-if="row.score != null" class="mono">{{ Number(row.score).toFixed(3) }}</span>
              <span v-else class="muted">-</span>
            </template>
          </el-table-column>
          <el-table-column label="结论" min-width="220" show-overflow-tooltip>
            <template #default="{ row }">
              <span v-if="row.reason">{{ row.reason }}</span>
              <span v-else class="muted">-</span>
            </template>
          </el-table-column>
          <el-table-column label="产出者" width="100">
            <template #default="{ row }">
              <span class="mono">{{ row.generatedBy ?? '-' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="产出时间" width="170">
            <template #default="{ row }">{{ formatTime(row.createdAt) }}</template>
          </el-table-column>
        </el-table>

        <div v-if="!activeRound.items.length" class="muted" style="margin-top: 8px">
          该轮次使用的方案版本里没有方案项，因此没有东西可评——这不是"全部通过"。
        </div>
      </template>
    </el-card>

    <el-card v-if="patchText" class="page__card" shadow="never">
      <template #header>
        <div class="card-header">
          <span>代码补丁（Agent 相对基线提交的改动）</span>
          <span class="muted">
            {{ patchFiles.length }} 个文件 · {{ patchLines.length }} 行
          </span>
        </div>
      </template>

      <div class="patch-meta">
        <span v-if="patchRepo" class="mono">{{ patchRepo }}</span>
        <span v-if="patchBaseCommit" class="mono">@ {{ patchBaseCommit.slice(0, 12) }}</span>
        <el-tag v-for="file in patchFiles" :key="file" size="small" type="info" effect="plain">
          {{ file }}
        </el-tag>
      </div>

      <div class="patch-block">
        <div
          v-for="(line, index) in visiblePatchLines"
          :key="index"
          class="patch-line"
          :class="patchLineClass(line)"
        >{{ line || ' ' }}</div>
      </div>

      <el-button
        v-if="patchLines.length > PATCH_PREVIEW_LINES"
        link
        type="primary"
        style="margin-top: 6px"
        @click="patchExpanded = !patchExpanded"
      >
        {{ patchExpanded ? '收起' : `展开全部 ${patchLines.length} 行` }}
      </el-button>
      <div class="muted" style="margin-top: 6px">
        还原与验收在 Worker 侧完成：应用补丁 → 还原测试目录（防作弊）→ 合入隐藏用例 → 跑 pytest。
      </div>
    </el-card>

    <el-card class="page__card" shadow="never">
      <template #header>
        <div class="card-header">
          <span>输出与观测元数据</span>
          <span class="muted">Mock Runner 的输出固定带 mock=true，不会被当作真实 Agent 结果</span>
        </div>
      </template>
      <div class="json-grid">
        <div>
          <div class="muted">output</div>
          <pre class="json-block">{{ outputText }}</pre>
        </div>
        <div>
          <div class="muted">observationMetadata</div>
          <pre class="json-block">{{ observationText }}</pre>
        </div>
      </div>
    </el-card>
  </div>
</template>

<style scoped>
.card-header {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
}

.item-expand {
  padding: 4px 8px;
}

/* 轮次摘要：轮次、方案版本、结论条数——三个问题一眼答完，不用展开表格数行 */
.round-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 16px;
  margin-bottom: 10px;
  font-size: 13px;
}

/* 模型判断的提示条：与规则结论视觉上必须可区分，不能混为一谈 */
.judge-banner {
  margin-bottom: 8px;
  padding: 6px 10px;
  border-left: 3px solid var(--el-color-warning);
  background: var(--el-color-warning-light-9);
  color: var(--el-text-color-regular);
  font-size: 13px;
}

.judge-facts {
  margin-bottom: 8px;
}

.judge-quotes {
  margin: 4px 0 8px;
  padding-left: 20px;
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.judge-quotes li {
  margin-bottom: 2px;
}

.source-tag {
  margin-left: 4px;
}

.json-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}

/* 补丁元信息：仓库、基线提交、涉及文件——先回答"改的是哪、改了多少" */
.patch-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

/*
 * diff 逐行渲染：白底等宽、行号不加（补丁里的 @@ 已经说明了位置）。
 * 必须保留换行与缩进，否则 diff 的上下文行会失去意义。
 */
.patch-block {
  max-height: 420px;
  overflow: auto;
  padding: 8px 10px;
  background: #f8fafc;
  border: 1px solid var(--rp-border);
  border-radius: 6px;
  font-family: 'JetBrains Mono', 'Fira Code', Consolas, monospace;
  font-size: 12px;
  line-height: 1.55;
}

.patch-line {
  white-space: pre-wrap;
  word-break: break-all;
}

/* 增行绿、删行红：这是代码 diff 的行业惯例，与 A 股涨跌配色无关，不适用那条约定 */
.patch-line--add {
  background: #e7f8ec;
  color: #126b32;
}

.patch-line--del {
  background: #fdecec;
  color: #a01a1a;
}

.patch-line--hunk {
  color: #4a5568;
  background: #eef2f7;
}

.patch-line--meta {
  color: #1f4b99;
  font-weight: 600;
}

@media (max-width: 960px) {
  .json-grid {
    grid-template-columns: 1fr;
  }
}
</style>
