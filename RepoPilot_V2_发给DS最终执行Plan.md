# RepoPilot V2 重构最终执行 Plan（可直接发给 DS 执行）

> **给执行者（DS）的总体授权与背景说明**：
> 本计划基于你上一版《RepoPilot V2 重构 · 执行版》收敛，补充修正了 4 个代码细节，并额外增加了 **Step 4（去物理外键 + 解除仓库冗余 DDL 门禁，向大厂规范靠齐）**。
> 请在 Windows 本地仓库 `D:\0project\RepoPilot` 按 **Step 1 → Step 2 → Step 3 → Step 4** 严格顺序推进；**每一步独立修改、独立运行真实 MySQL + RabbitMQ 全量测试通过后再进入下一步**，切勿跨步混改。

---

## 0. 目标与边界

- **核心定位**：把项目洗成大厂真实、干净、面试可直接讲透的后端架构，去掉华而不实的复杂度与过度自虐的仓库门禁。
- **明确不改**：
  - 不引入任何 RabbitMQ 社区延迟插件（不改 Dockerfile / `docker-compose.yml`）；
  - 不改前端 `repopilot-web` 代码；
  - 不改评测算子、Judge、人工标注、报告聚合与 Redis+Lua 限流的业务语义。
- **阶段策略（可随时阶段性交付）**：
  - **Step 1~3**：重构并发调度、瘦身 Outbox、精简 RabbitMQ 拓扑（期间**不删表、不碰 `V1~V7`**，保证旧门禁测试稳定）；
  - **Step 4（大厂规范化收官阶段）**：由仓库所有者明确授权解除 `migrations.lock.json` / 47 条外键校验等繁琐门禁，新增 `V8` 去掉物理外键并删除废弃的 `inbox_events`，把引用完整性校验移入 Java 应用层。

---

## 1. Step 1（P0）：按 ID 原子抢占，替换两阶段 `SKIP LOCKED` 扫描

### 1.1 新增两条全条件 `claimById` 更新（完整对齐原 `lockClaimCandidate` 前置条件）
- **`EvaluationRunMapper.claimById(...)`**：
  - 条件必须完整覆盖原有 5 个约束：
    1. `e.status IN ('QUEUED', 'RUNNING')`（实验未取消）
    2. `r.active_attempt_id IS NULL`（当前无活跃租约）
    3. `r.status = 'QUEUED' OR (r.status = 'RUNNING' AND r.next_retry_at IS NOT NULL AND r.next_retry_at <= #{now})`
    4. `r.attempt_count < #{maxAttempts}`
    5. `av.runner_type IN (...)`（Worker 能力匹配）
  - **重点校验（对齐 V7 外键与唯一索引）**：
    因数据库外键要求先插入 `run_attempts` 再挂 `evaluation_runs.active_attempt_id`，并发两个 Worker 同时以相同 `attempt_no` 插入会撞 `uk_run_attempts_run_id_attempt_no` 唯一索引。必须在 Service 层**将 `DuplicateKeyException` 统一捕获并转换为 `409 NOT_CLAIMABLE`**（或先锁单行 `r` 再插 Attempt）。
  - 抢占成功后，必须沿用原逻辑调用 **`experimentMapper.markRunning(experimentId, now)`** 将实验推进至 `RUNNING`。
- **`EvaluationJobMapper.claimById(...)`**：
  - 条件完整覆盖原有全部约束（`b.status`、`e.status`、`j.status/next_retry_at`、`j.active_attempt_id IS NULL`、`j.attempt_count < #{maxAttempts}`、`d.evaluator_key IN (...)`、以及前序 `execution_order` 全终态的 `NOT EXISTS` 串行门控）。
  - 同样处理 `uk_evaluation_job_attempts_job_id_attempt_no` 的 `DuplicateKeyException -> 409 NOT_CLAIMABLE`。

### 1.2 新增抢占接口并保留旧 `/claim` 作回滚开关
- 新增 `POST /internal/v1/work/claim-one`：入参 `{workerId, kind: "RUN"|"EVALUATION", id, capabilities}`。
  - 能力校验复用 `WorkerCapabilities.parse` + `requireSupportedKeys`；
  - 抢占成功返回 `200 WorkItem`；条件不满足 / 已被抢占 / 能力不匹配统一返回 `409 NOT_CLAIMABLE`。
- 保留原 `POST /internal/v1/work/claim` 与 Python 侧 `WORKER_CLAIM_MODE=mq|poll` 切换开关，作为安全回滚通道。

### 1.3 补全链式派发与双维度孤儿重投
- **串行评测链式唤醒**：抽取统一的可执行判定（或复用 `NOT EXISTS` 谓词），在 `JobAttemptService` 推进某评测 Job 至终态（`COMPLETED`/`FAILED`/`SKIPPED`）的同一事务中，查询下一条可运行的 `PENDING` Job 并写入 `outbox.writeEvaluationReady(...)`。
- **孤儿重投巡逻 `RunMaintenanceScheduler.redispatchOrphans()`**：
  - 保留 `promotePending`（`PENDING -> QUEUED`）与 `promoteRetries`；
  - **必须同时扫描两类孤儿任务**（超过 30 秒无 `active_attempt_id` 且处于就绪/可重试状态、`updated_at < now - 30s`、`LIMIT 100`）：
    1. `evaluation_runs`（`QUEUED` 或退避到点的 `RUNNING`）→ 补写 `outbox.writeRunReady`；
    2. 可运行的 `evaluation_jobs`（`PENDING` 或退避到点的 `RUNNING`，且满足前序 `execution_order` 终态门控）→ 补写 `outbox.writeEvaluationReady`（解决能力不匹配 Worker 返回 409 ACK 后评测任务没人重新唤醒的问题）。
  - 补写后将任务 `updated_at` 推到当前时间节流。

### 1.4 Python Worker 消费端改造（防惊群背压）
- `app/consumer.py`：`prefetch_count = 1`，回调 `_handle` 不再调 `/notifications/accept` 写入 `inbox_events`，改为解析 `(kind, id)` 并放进本地有界队列（`maxsize = WORKER_MAX_TASKS`）。
- **先拿本地槽位再 ACK**：只有成功入队才执行 `basic_ack`；队列满时不 ACK，利用 `prefetch=1` 形成自然背压，绝不在本地排队期间持有服务端租约。
- 执行线程真正取到任务后再调 `POST /internal/v1/work/claim-one`；返回 `409` 直接丢弃跳过。
- `mq` 模式下停用 `app/poller.py` 主动轮询。
- *(注意：本步暂不修改 `ConsumerStats` 不变量及 `RabbitTopology` 队列结构，待 Step 3 统一收敛。)*

### 1.5 Step 1 验收
- 并发抢同一 Run/Job：8 线程仅 1 个 `200`、7 个 `409`，Attempt 恰好 +1；
- 重复投递、取消实验、退避未到点、串行门控、`redispatchOrphans`（含 Run 与 Job 两种孤儿）全部验证通过；
- 全量执行 `repopilot-server` 集成测试与 `repopilot-worker` `pytest`，0 skip 全绿后再进入 Step 2。

---

## 2. Step 2（P1）：`Outbox` 瘦身（不改业务语义）

- **`RabbitEventPublisher` 连接与通道复用**：
  - 内部持有一个长连接 + 单个 confirm 通道（懒创建、断线自动重建），`publish()` 方法加 `synchronized` 保证 confirm 状态与 `ReturnListener` 不串台，保持 `PublishOutcome` 三态（`success` / `uncertain` / `failed` & `returned`）不变。
  - `available()` 复用连接状态探测（最多每 5s 探测一次），不再每次轮询建新连接。
  - 交换机名与类型**保持 `repopilot.events` (`topic`) 不变**。
- **`OutboxPublisherService` 批量化改造**：
  - 新增 `claimBatch(n)`（默认 `LIMIT 100`）：1 次短事务内用 `SKIP LOCKED` 批量领出待发事件并统一设置短租约与 `claimToken`；
  - 事务外逐条调用 `publisher.publish(...)`；
  - 结果汇总后 1 次短事务批量回写 `PUBLISHED` 或重试/失败状态。
- 保持 `EventPublisher` 接口不变，`ScriptedEventPublisher` 替身无需修改。
- **Step 2 验收**：`MessagingReliabilityIT` / `MessagingRecoveryIT` 及全量 IT 全绿，Micrometer `repopilot.outbox.*` 指标正常。

---

## 3. Step 3（P2）：精简 RabbitMQ 拓扑，退避统一交给数据库 `next_retry_at`

- **保持主交换机类型为 `topic`（切勿改成 `direct`，避免旧 broker 报 `PRECONDITION_FAILED`）**。
- **修改 `RabbitTopology` 与 `RabbitTopologyDeclarer`**：
  - **删除**：`RETRY_EXCHANGE`、`RETRY_EXCHANGE_LEGACY`、`REPUBLISH_EXCHANGE`、`REPUBLISH_QUEUE`、`retryQueueName(t1..t3)`、`RETRY_BACKOFF_MILLIS` 及其全部声明与绑定。
  - **保留**：`repopilot.events`（`topic`, durable）→ `repopilot.run.ready` / `repopilot.evaluation.ready` / `repopilot.experiment.finished`；死信 `repopilot.events.dlx` → `repopilot.events.dlq`。
- **Worker 消费异常处理收敛**：
  - 业务执行或评测失败的退避重试（`5s / 30s / 120s`）全走 `/fail` 写数据库 `next_retry_at`，到期由 `RunMaintenanceScheduler.promoteRetries` 写新 Outbox 重投；
  - 消费侧遇到畸形信封/不可解析毒丸直接 `basic_reject(requeue=False)` 进 `repopilot.events.dlq`；如遇到后端短暂 503，可做极短本地退避或交由服务端孤儿巡逻重投，彻底删除 `retry.t1/t2/t3` 发布与 `REPUBLISH_QUEUE` 消费代码。
  - 同步收敛 `ConsumerStats` 不变量为 `delivered == acked + dead_lettered + reject_failed`，删除 `republished`。
- 补充 `deploy/` 下旧队列清理命令清单（如 `rabbitmqctl delete_queue` 清理遗留的 `retry.wait.t1~t3` 与 `republish` 队列）。
- **Step 3 验收**：按新拓扑更新 `RabbitTopologyIT`、`MessagingObservabilityIT`、`MessagingReliabilityIT` 与 Worker 测试，全量 IT + `pytest` 0 skip 全绿。

---

## 4. Step 4（P3 · 收官阶段）：向大厂规范靠齐 —— 去物理外键 + 卸掉冗余门禁 + 删 `inbox_events`

> **执行授权声明**：仓库所有者明确同意解除原先过重的仓库门禁（`migrations.lock.json` 哈希冻结、强制 47 条外键校验等），以消除物理外键带来的隐式 S 锁升级死锁风险与维护束缚，向真实大厂“逻辑关联、物理无外键”工程规范靠齐。

### 4.1 解除冗余 DDL 门禁与测试约束
- 清理或更新以下强绑定物理外键和冻结检查的脚手架与测试：
  - 移除或更新 `docs/contracts/migrations.lock.json` 校验限制及 `tools/gen_ddl_from_dict.py` 中对历史脚本冻结的强拦截（若保留字典工具，则同步更新 `docs/contracts/database-schema.json`）；
  - 修改 `SchemaDictionaryIT.java`（不再强制要求 `47 条外键`）；
  - 修改 `ConstraintIT.java`：保留唯一索引（`1062`）与 `CHECK` 约束（`3819`）断言，移除针对 MySQL 外键报错码 `1451` / `1452` 的测试（或改为测试对应 Service 层业务校验异常）。

### 4.2 新增 `V8` 迁移脚本：去掉物理外键并清理 `inbox_events`
- 新增 `V8__drop_foreign_keys_and_inbox_v2.sql`（**同样不手改 `V1~V7` 原文件，保持 Flyway 增量兼容**）：
  1. `DROP TABLE IF EXISTS inbox_events;`（已由 `claim-one` 条件更新替代，同时清理对应的 `InboxService`、`InboxEvent`、`InboxEventMapper`、`NotificationController`、`InboxMetrics` 等冗余类）；
  2. `ALTER TABLE ... DROP FOREIGN KEY ...` 移除业务表与 `V7` 中添加的物理外键约束，**严格保留所有关联字段（如 `run_id`、`batch_id`、`experiment_id` 等）及对应的普通索引与唯一索引**，确保查询性能与防重不变。

### 4.3 应用层补齐引用完整性校验
- 在 `ExperimentService`、`EvaluationBatchService`、`EvaluationJobService`、`WorkService` 等写入/删除入口，确保在插入子记录或删除父记录前有显式的业务存在性校验（如父实体是否存在、状态是否允许操作）。
- **保留并发防御措施**：
  - 保留 `EvaluationJobService`“先更新父表 `evaluation_batches` 再插 `evaluation_jobs`”的统一操作顺序；
  - 保留 `WorkService.appendEvents` 等幂等路径上的 `DeadlockRetry`（防范并发唯一索引碰撞与间隙锁偶发死锁）。

### 4.4 最终收官验证
1. 在干净库与现有库分别执行 Flyway 迁移与全量后端 `./mvnw -q verify`（`REPOPILOT_IT_REQUIRE_ALL_UP=true`，0 skip）；
2. 执行 `cd repopilot-worker && pytest` 全绿；
3. 重跑 `tools/demo-task-003.sh` 端到端回归，确认业务输出与结果完全一致；
4. 同步更新项目 `README.md` 与简历描述（按 ID CAS 抢占 + 轻量批量 Outbox + 精简 MQ+DLQ + 逻辑外键应用层校验）。
