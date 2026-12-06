# RepoPilot V2 重构 · 执行版

> 本文替代 `RepoPilot_V2_重构方案.md`（初版）。**初版仍保留，仅供追溯，不再作为实施依据**：
> 其中第 4 节环境说明与事实相反（仓库已有完整 Git 历史，非 Mac，本机 JDK 21 / MySQL / RabbitMQ 均可跑），
> Phase 1.3 直接改 `V6` 删表违反 `migrations.lock.json` 冻结规则，均已作废。

**定位**：面试可讲 + 控制改动成本。不引入中间件插件、不碰已冻结迁移、不改前端。
**核心取舍**：把复杂度从"能跑但要解释半天"换成"链路短且每一处都能说清为什么"。

---

## 0. 决策记录（与初版的分歧）

| # | 初版主张 | 本版决定 | 理由 |
|---|---|---|---|
| 1 | 删 `outbox_events`，改 afterCommit 直发 + 30s 巡逻 | **保留 outbox，只瘦身** | 删掉等于把 at-least-once 降级为"最多 30s 补发"，复杂度只是从显式设计挪成隐式依赖；且 outbox 本身就是标准答案，删了反而更难讲 |
| 2 | 引入 `rabbitmq_delayed_message_exchange` | **不引入** | 社区插件：延迟消息存 exchange 的 Mnesia、不复制、不计 queue depth、节点重启会丢、生产常被禁用；还要自建镜像 + 补监控 |
| 3 | 改 `V6` 删表 / 本地重建库 | **本版零 DDL** | `V6` 已冻结（sha256 + `--check` + `SchemaDictionaryIT`）。而且保留 outbox 后**根本没有表要删**，`V8` 不需要 |
| 4 | 删除整个 4 层拓扑 | **只删重试层，保留 DLX/DLQ** | 删掉 3 个 `retry.wait.tN`、`republish`、2 个重试交换机；退避统一由数据库 `next_retry_at` 驱动 |

---

## 1. 目标形态

```
提交事务 ──写 outbox_events(PENDING)──┐         （不变，仍在业务事务内）
                                      │
OutboxScheduler（保留，瘦身后）        │  单连接 + 单 confirm 通道 + 批量领取
  每轮 1 次事务领 N 条 → 逐条 publish → 1 次事务批量回写
                                      ▼
                       repopilot.events (direct)
                        ├─ run.ready        → repopilot.run.ready
                        └─ evaluation.ready → repopilot.evaluation.ready
                                      │
                              Worker 消费（手动 ack, prefetch=1）
                                      │  消息只带 ID，不再"唤醒后自己扫表"
                                      ▼
                 POST /internal/v1/work/claim-one  {kind, id}
                                      │
                 一条 UPDATE：全部前置条件写在 WHERE 里，影响行数 0/1 即胜负
                                      │
                    200 WorkItem  → 执行、心跳、complete/fail
                    409 NOT_CLAIMABLE → ACK（任务仍在库里，由巡逻重投）

失败：Worker 回传 /fail 写 next_retry_at（唯一重试权威 = 数据库）
      巡逻 promoteRetries → 写 outbox 事件 → 重新投递
      毒丸消息 → reject(requeue=false) → repopilot.events.dlx → repopilot.events.dlq
```

**保留**：Outbox（表 + 调度 + 租约 + fencing）、DLX/DLQ、Attempt 租约与代次校验、
心跳续租、过期回收、Redis+Lua 限流、全部业务状态机。
**删除**：`SKIP LOCKED` 两阶段候选扫描、3 个 `retry.wait.tN` 队列、`republish` 队列、
2 个重试交换机、Worker 侧 `retry.tN` 转发逻辑、`/notifications/accept` 的写入调用。
**新增**：按 ID 抢占接口与全条件 UPDATE、下一 Job 的链式派发、孤儿任务重投巡逻。

---

## 2. 明确不做（防止范围蔓延）

- 不删 `outbox_events` / `inbox_events` 表，不改 `V1`–`V7` 任何字节，不新增 `V8`。
- 不引入任何 RabbitMQ 插件，不新建 Dockerfile，`deploy/docker-compose.yml` 不动。
- 不改前端 `repopilot-web` 任何代码。
- 不改评测引擎、Judge、标注、报告聚合的业务语义。
- 不在本重构里顺手"优化"无关模块。
- 简历/README 文案**放到最后一步统一改**，避免中途数字失效。

---

## 3. Step 1（P0）：按 ID 抢占，替换两阶段扫描

收益最大、风险最集中的一步。目标是把下面这段删掉：

```
候选扫描（maxTasks × 5，上限 100）→ 逐条 FOR UPDATE SKIP LOCKED 重新校验
→ 插 Attempt → 回写状态 → 外层 DeadlockRetry 包住整个事务
```

### 3.1 新增两条"全条件"UPDATE

`EvaluationRunMapper.claimById(...)`——条件是 `lockClaimCandidate` 的全部 5 条，
写入部分沿用现有 `markRunning` 的 fencing 语义：

```sql
UPDATE evaluation_runs r
  JOIN experiments e         ON e.id = r.experiment_id
  JOIN experiment_targets t  ON t.id = r.experiment_target_id
  JOIN agent_versions av     ON av.id = t.agent_version_id
   SET r.status = 'RUNNING',
       r.active_attempt_id = #{attemptId,typeHandler=...UlidTypeHandler},
       r.attempt_count = #{attemptCount},
       r.next_retry_at = NULL,
       r.started_at = COALESCE(r.started_at, #{now}),
       r.updated_at = #{now}
 WHERE r.id = #{runId}
   AND e.status IN ('QUEUED','RUNNING')                       -- 实验被取消就不再发
   AND r.active_attempt_id IS NULL                            -- 已有活跃租约不能抢
   AND (r.status = 'QUEUED'
        OR (r.status = 'RUNNING' AND r.next_retry_at IS NOT NULL
            AND r.next_retry_at <= #{now}))                    -- 退避到点才可重试
   AND av.runner_type IN (...)                                 -- Worker 能力匹配
```

`EvaluationJobMapper.claimById(...)` 同理，条件是 `lockClaimCandidate` 的全集：

```
b.status IN ('PENDING','RUNNING')
AND e.status IN ('QUEUED','RUNNING','COMPLETED')
AND (j.status='PENDING' OR (j.status='RUNNING' AND j.active_attempt_id IS NULL
     AND j.next_retry_at IS NOT NULL AND j.next_retry_at <= #{now}))
AND j.attempt_count < #{maxAttempts}
AND d.evaluator_key IN (...)
AND NOT EXISTS (前序 execution_order 未终态的 Job)              ← 串行门控，不能丢
```

> **为什么不是字面意义上"一条语句搞定一切"**：Attempt 行必须先在 `run_attempts` /
> `evaluation_job_attempts` 里存在，`active_attempt_id` 才有值可挂。所以是
> **一条 UPDATE 承担全部抢占判定 + 同一事务内插 Attempt**。抢失败时抛
> `BusinessException(NOT_CLAIMABLE)` 让事务回滚，Attempt 一并消失，不留孤儿——
> 这与现有 `startAttempt` 里 `markRunning != 1` 的处理是同一套语义，不新增机制。
> `FOR UPDATE` 也不需要了：并发两方更新同一行，后者等锁后重读到已变更的
> `active_attempt_id`，影响 0 行。

### 3.2 新增内部接口

```
POST /internal/v1/work/claim-one
{ "workerId": "...", "kind": "RUN" | "EVALUATION", "id": "<runId|jobId>",
  "capabilities": "RUN:CLI,EVAL:output.non_empty" }
→ 200  WorkItem（结构复用现有 ClaimResult 的元素，不新造 DTO）
→ 409  { "code": "NOT_CLAIMABLE", "reason": "ALREADY_CLAIMED|NOT_READY|CAPABILITY_MISMATCH" }
```

- 能力校验复用 `WorkerCapabilities.parse` + `requireSupportedKeys`，行为与 `/claim` 一致。
- `WorkService.claim`（批量）**保留不删**：作为回滚通道与 HTTP 轮询降级路径，
  Worker 用 `WORKER_CLAIM_MODE=mq|poll` 切换。删掉它会让回滚变成改代码。

### 3.3 Worker 侧

`app/consumer.py`：

- 回调里不再调 `/notifications/accept`，改为解析 `aggregateType` → `kind`、
  `aggregateId` → `id`，投进**有界本地队列**（`maxsize = WORKER_MAX_TASKS`）。
- 入队成功才 `basic_ack`；队列满时**不 ACK**，靠 `prefetch=1` 自然形成背压
  （broker 不再投递，也不存在热循环）。这是"先拿本地槽位再 ACK"的落地点：
  **绝不在排队期间持有租约**。
- 执行线程从本地队列取任务时才发 `claim-one`；409 直接丢弃（任务仍在库里）。
- 畸形信封 → `reject(requeue=False)` 进 DLQ，`ConsumerStats` 不变量同步收敛。

`app/poller.py`：`mq` 模式下不启动，避免两条领取路径互相抢。

### 3.4 两个必须补的洞（初版没写，不补会静默停摆）

**(a) 串行链断点**：`evaluation.ready` 在建 Job 时是**整批全发**，串行只靠 SQL 谓词挡。
改成按 ID 抢占后，Job #1 完成时没有任何消息唤醒 Job #2。
→ `EvaluationJobService` 在 Job 转终态的事务里，追加一次
`pickNextRunnableJob(runId, batchId)`（复用同一条 `NOT EXISTS` 谓词），
命中则 `outbox.writeEvaluationReady(...)`。约 15 行。

**(b) 消息丢失/能力不匹配后的收敛**：`RunMaintenanceScheduler` 增加
`redispatchOrphans()`：`status IN ('QUEUED') OR (status='RUNNING' AND next_retry_at 已到)`
且 `active_attempt_id IS NULL` 且 `updated_at < now - 30s`，`LIMIT 100`，
写对应 outbox 事件并**把 `updated_at` 推到当前**（用时间戳节流，不加列、不改表）。

> 代价要讲清：同一条消息可能被无关 Worker 领到并 409，任务靠下一轮巡逻重新投出，
> 最坏延迟一个 30s 窗口。生产级做法是**按能力拆队列**，但那是为多租户设计的，
> 本项目不引入。这条写进文档，面试时是加分项而不是漏洞。

### 3.5 验收

| 项 | 判定 |
|---|---|
| 并发抢同一 Run | 8 线程并发，恰好 1 个 200、7 个 409，`run_attempts` 恰好 +1 |
| 重复投递 | 同 ID 连投 5 次，只执行 1 次，无新增 Attempt |
| 串行门控 | 建 3 项方案，Job#1 未终态时 Job#2/#3 claim 一律 409 |
| 退避未到点 | `next_retry_at` 在未来，claim 409；到点后 200 |
| 实验取消 | 取消后 claim 409 |
| 孤儿重投 | 手动删消息后，≤30s 内被巡逻重新投出并执行 |
| 回归 | `ExecutionConcurrencyIT` / `ConcurrencyIT` / `RetryIT` 全绿 |

预估 **6~8 小时**（含改 3 个 IT）。

---

## 4. Step 2（P1）：Outbox 瘦身（不改语义）

现状两个真实开销：

1. `RabbitEventPublisher.publish()` 里 `connectionFactory.createConnection()` +
   `createChannel()` **每条消息一次**；`available()` 又单独建一次连接——每秒一轮扫描就是每秒一次建连。
2. 每条消息 2 个短事务（claim + applyOutcome），N 条消息 = 2N 次事务。

改法：

- `RabbitEventPublisher` 内部持有**一个长连接 + 一个 confirm 通道**，懒建、断线重建、
  `publish` 方法 `synchronized`（调度线程单线程，读路径只有 `available`）。
  逐条 `waitForConfirms(5s)` 保持现有 `PublishOutcome` 三态语义不变。
- `available()` 改为读缓存的 `connection.isOpen()`，最多每 5s 探一次。
- `OutboxPublisherService` 新增 `claimBatch(n)`：一条
  `SELECT ... FOR UPDATE SKIP LOCKED LIMIT #{n}` + 一条批量写租约（**批次共用一个
  claimToken**，fencing 语义不变）；发布在事务外；结果攒起来**一次事务批量回写**。
- `EventPublisher` 接口不动 → 所有调用方与 `ScriptedEventPublisher` 测试替身不受影响。

> 崩溃窗口：发布成功但批量回写前被 kill，事件仍持租约，租约到期后重发一次。
> 这是"重复投递"，不是"丢失"，与现有语义一致，写进注释。

验收：`MessagingReliabilityIT` / `MessagingRecoveryIT` 全绿；
断 broker 后 `repopilot.outbox.pending` 增长、恢复后回落到 0；
`repopilot.outbox.oldest.pending.age.seconds` 不持续增长。预估 **4~6 小时**。

---

## 5. Step 3（P2）：拓扑精简，退避统一交给数据库

**建议放到面试之后再决定要不要做**：Step 1+2 已经提供了完整的叙事
（"我把两阶段扫描换成条件更新、把 N 条连接换成 1 条"），Step 3 属于清理，
风险与收益比不划算。

若做，改动边界：

- `RabbitTopology`：删 `RETRY_EXCHANGE` / `RETRY_EXCHANGE_LEGACY` / `REPUBLISH_EXCHANGE` /
  `retryQueueName(tN)` / `REPUBLISH_QUEUE` / `RETRY_BACKOFF_MILLIS`。
  保留 `repopilot.events`(direct) + 2 个业务队列 + `repopilot.events.dlx` + `repopilot.events.dlq`。
- Worker 失败路径：可重试 → 调 `/fail` 写 `next_retry_at` 后 **ACK**（不再发布到 retry 交换机）；
  不可重试 → `reject(requeue=False)` → DLQ。
- `ConsumerStats` 不变量从 `delivered == acked + retried + dead_lettered + reject_failed`
  收敛为 `delivered == acked + dead_lettered + reject_failed`，`republished` 删除。
- `RabbitTopologyIT` / `MessagingObservabilityIT` / `MessagingReliabilityIT` 需按新拓扑重写。
- 回滚 runbook：拓扑声明幂等，回滚要 `rabbitmqctl delete_queue` 清掉遗留队列，写进 `deploy/`。

预估 **6~10 小时**，其中一半在改 IT。

---

## 6. 验证方式（每步都要跑，不允许"只跑了单测"）

```bash
./tools/it-mysql.sh start                       # 真实 MySQL 8.0.22 @13306
docker start repopilot-rabbitmq                 # 真实 RabbitMQ 3.13.7
cd repopilot-server
./mvnw -q verify -DargLine="-Xmx1280m -XX:MaxMetaspaceSize=512m -Xss512k"
# 不要并行跑 npm run build（16G 机器会 malloc 失败，报成 Crashed tests）
cd ../repopilot-worker && pytest
```

- 交付必须写：实际执行命令、退出码、通过/失败/跳过数。**Skip 必须为 0**
  （`REPOPILOT_IT_REQUIRE_ALL_UP=true`）。
- 端到端回归：重跑 `tools/demo-task-003.sh` + 2026-11-02 的实跑脚本，
  确认对照实验仍是 18 条结论、case-2 的 `answer.exact_match` 仍判 FAIL。

---

## 7. 风险与回滚

| 风险 | 缓解 |
|---|---|
| 按 ID 抢占漏掉某个前置条件 | Step 1 保留旧 `/claim` + `WORKER_CLAIM_MODE` 开关，改回即回滚；两条路径的 WHERE 条件逐条对照 `lockClaimCandidate` 做 code review |
| 单通道 confirm 串台 | 逐条 `waitForConfirms` + 方法级 `synchronized`；失败退回到"每消息一通道"（实现细节，接口不变） |
| 巡逻重投造成重复执行 | 代次（`active_attempt_id`）校验已在，旧 Worker 回传必被拒；重复执行只浪费算力，不会覆盖结果 |
| 删拓扑后遗留队列 | `deploy/` 下补 runbook，列出需 `delete_queue` 的队列名 |

---

## 8. 工期与优先级

| 步骤 | 工时 | 面试价值 | 建议 |
|---|---|---|---|
| Step 1 按 ID 抢占 | 6~8h | 高（最绕的部分变最清晰） | **必做** |
| Step 2 Outbox 瘦身 | 4~6h | 中（"我知道 outbox 的代价并优化了它"） | **建议做** |
| Step 3 拓扑精简 | 6~10h | 低（删队列，讲不出新东西） | 面试后再做 |

只做 Step 1+2 约 10~14 小时，不影响刷算法节奏，且已能完整讲清
"消息只是触发器、数据库是唯一事实源、抢占用条件更新而不是锁扫描"。
