# RepoPilot V2 精简重构方案（方案 A）

> **一句话总结**：把原来“为了堆设计模式而叠在一起的两套复杂调度系统”砍掉，改成大厂真实、干净、好讲的链路：**Java 记库后直接发 RabbitMQ（+ 业务状态低频巡逻补发兜底）→ Python Worker 拿到任务 ID 用一条 SQL 原子抢占（天然防重）→ 失败走 RabbitMQ 延迟插件退避重试 / 死信 → 超时靠租约回收 + 执行代次防旧结果覆盖 + Redis/Lua 令牌桶限流。**

---

## 1. 哪些保留？哪些砍掉？

### 保留的真正亮点（大厂高频考点）
1. **Redis + Lua 令牌桶限流**：Java 网关入口与 Python 模型调用前限流，逻辑干净且标准。
2. **任务租约 + 心跳续期 + 过期回收**：Worker 跑一半卡死时，租约过期自动回收重跑，不让任务永久卡死。
3. **执行代次校验（`active_attempt_id`）**：老 Worker 卡顿复活后回传旧结果，因为代次对不上会被拒绝，防止覆盖新结果。
4. **核心评测闭环**：在线执行 / 离线日志导入、Trace 回放、规则算子 + Judge 评分、人工标注与报告聚合全部保留，不破坏现有 `repopilot-web` 前端功能。

### 砍掉的过度设计（面试最容易绕晕的地方）
1. **砍掉本地消息表（`outbox_events`）及每秒扫描发布器**：删掉 `OutboxWriter`、`OutboxScheduler`、`OutboxPublisherService`，不再每发一条消息建一个 Channel 等确认；改用“事务提交后顺手直发 MQ + 业务表状态低频巡逻补发”。
2. **砍掉收件箱去重表（`inbox_events`）与唤醒接口 `/internal/v1/notifications/accept`**：靠任务表自己的状态机条件更新实现消费幂等。
3. **砍掉 4 层 8 队列 RabbitMQ 重试与再发布拓扑**：删掉 `retry.t1/t2/t3` 等待队列、`republish` 再发布队列与中间转发消费者，换成 **RabbitMQ 官方延迟插件（`rabbitmq_delayed_message_exchange`）**。
4. **砍掉两阶段 `SKIP LOCKED` 候选扫描**：删掉 `5 倍候选集无锁扫表 + 循环行锁 + 外层死锁重试嵌套事务`，改用 MQ 直接下发 `runId` / `jobId`，Worker 拿到 ID 后直接一条 SQL 原子抢占。

---

## 2. 改前 vs 改后全链路对比

- **V1（现状，太绕）**：
  `写入业务表 + 本地消息表` → `每秒扫表发仅含 runId 的消息` → `4 层 8 队列拓扑` → `Python 调 accept 写入去重表并 ACK` → `唤醒本地线程` → `Python 再调 claim` → `Java 5 倍候选扫表 + 循环 SKIP LOCKED 抢单`
- **V2（方案 A，目标）**：
  1. **Java 提交任务后直接发 MQ**：创建实验/评测任务事务提交后（`afterCommit`），用 Spring `RabbitTemplate`（开启 Publisher Confirm + Mandatory Return）把带有 `runId` / `jobId` 的消息直接发往 `repopilot.events`。
  2. **极简低频巡逻补发（替代 Outbox）**：复用现有的 `RunMaintenanceScheduler`，顺手扫一眼“创建超过 30 秒仍停在【待执行】且无人认领”的孤儿任务，补发一次 MQ 消息兜底防丢。
  3. **Worker 拿到 ID 一条 SQL 抢占（替代 Inbox + SKIP LOCKED）**：
     Python Worker 收到消息后，直接携带 `runId` 或 `jobId` 调 Java 按 ID 抢占接口，Java 执行一条条件更新：
     - Run：`UPDATE evaluation_runs SET status = 'RUNNING', active_attempt_id = #{attemptId}, updated_at = #{now} WHERE id = #{runId} AND status = 'QUEUED'`
     - Job：`UPDATE evaluation_jobs SET status = 'RUNNING', active_attempt_id = #{attemptId}, updated_at = #{now} WHERE id = #{jobId} AND status = 'PENDING'`
     - **影响行数 = 1**：抢占成功，同事务插入 Attempt 记录租约信息并返给 Worker，Worker **立刻 ACK 释放 MQ 配额**后安心执行任务并定期发心跳；
     - **影响行数 = 0**：已被其他 Worker 抢走或属于重复投递，**天然消费幂等**，直接跳过并 ACK。
  4. **RabbitMQ 延迟插件做失败重试（替代 4 层 8 队列）**：
     - 启用 `rabbitmq_delayed_message_exchange` 插件，拓扑缩减为 **3 个交换机 + 3 个核心队列**：
       - `repopilot.events`（直派交换机）→ `repopilot.run.ready`、`repopilot.evaluation.ready`
       - `repopilot.events.delayed`（`x-delayed-message` 延迟交换机）→ 遇到临时失败按 `5s / 30s / 120s` 带 `x-delay` 投递回来，到期自动回到原队列重跑
       - `repopilot.events.dlx` → `repopilot.events.dlq`（死信队列，接收格式错误的毒丸消息或超过最大重试次数的失败消息）
     - 任务运行中 Worker 突然崩溃无心跳时，由 `RunMaintenanceScheduler` 在租约过期后回收，有重试额度则重设状态并重新发往延迟/直派交换机。

---

## 3. 分阶段改造清单

### Phase 1：RabbitMQ 插件配置与数据库整理
1. **开启 RabbitMQ 延迟插件**：在 `deploy/` 下新增轻量 Dockerfile（基于 `rabbitmq:3.13.7-management` 安装并启用 `rabbitmq_delayed_message_exchange`），更新 `deploy/docker-compose.yml`。
2. **精简拓扑常量与声明**：修改 `RabbitTopology.java` 与 `RabbitTopologyDeclarer.java`，删除 `retry.t1/t2/t3`、`republish` 相关交换机与队列，新增 `repopilot.events.delayed`。
3. **数据库迁移清理**：
   - 因项目 DDL 由 `docs/contracts/database-schema.json` + `tools/gen_ddl_from_dict.py` 生成且有 `SchemaDictionaryIT` 校验，建议直接从字典和 `V6__reliability_helpers.sql` 中移除 `outbox_events` 与 `inbox_events`（保留 `api_idempotency_keys`），本地重建一次干净数据库（如需要兼容旧库，则改为新增 `V8` 执行 `DROP TABLE`）。
   - `V2~V5` 与 `V7` 核心业务表全部保留不动。

### Phase 2：Java 服务端派发、抢占与维护重构
1. **替换 Outbox 发消息组件**：
   - 新增基于 `RabbitTemplate` 的 `TaskDispatchPublisher`（开启 Confirm 与 Return）；
   - 修改 `ExperimentService` 与 `EvaluationJobService`，事务提交后直接派发任务消息；对于同一 Run 下按 `execution_order` 串行执行的评测 Job，仅派发当前轮到的那一个，前一个完成后再派发下一个；
   - 删除 `OutboxWriter`、`OutboxScheduler`、`OutboxPublisherService`、`RabbitEventPublisher`、`InboxService`、`NotificationController` 等冗余类。
2. **简化抢占入口**：
   - 修改 `WorkerController`、`WorkService`、`EvaluationClaimService`，提供按指定 `runId` / `jobId` 条件更新抢占的逻辑，删除 5 倍候选无锁扫表与 `SKIP LOCKED` 循环、删除外层 `DeadlockRetry` 嵌套重试；
   - 保留 `heartbeat`、`events`、`complete`、`fail`、`artifacts`、`jobHeartbeat`、`jobComplete`、`jobFail` 及其中的租约与代次校验。
3. **完善 `RunMaintenanceScheduler` 兜底职责**：
   - 租约过期回收（回收僵尸 Attempt，有额度则通过延迟交换机重派，无额度则标终态并聚合结果）；
   - 孤儿任务补发（创建超过 30 秒仍停在初始就绪态且没有活跃 Attempt 的任务，补发 MQ）。

### Phase 3：Python Worker 消费端精简
1. 修改 `repopilot-worker/app/client.py`、`consumer.py`、`runtime.py`：
   - 删掉调 `/internal/v1/notifications/accept` 的代码；
   - 删掉 `republish` 队列消费与手动 `retry.t1/t2/t3` 转发逻辑；
   - 收到 `run.ready` / `evaluation.ready` 后直接提取任务 ID 调抢占接口：已抢占则返回跳过并 ACK，抢占成功立刻 ACK 并交由执行线程运行+心跳，畸形毒丸消息直接 `nack(requeue=false)` 进死信队列。
2. 精简 `poller.py`，避免独立轮询路径与 MQ 主路径互相干扰。

### Phase 4：测试更新与简历对齐
1. 更新/精简 `repopilot-server/src/test` 与 `repopilot-worker/tests` 中与旧拓扑/Outbox/Inbox 强绑定的测试，补充验证：并发抢同任务仅 1 台成功、重复投递幂等跳过、延迟插件退避重试、毒丸进 DLQ、租约过期回收与防旧结果覆盖。
2. 同步更新 `README.md` 与简历中关于并发调度和异步消息的描述。

---

## 4. 本地环境注意事项（开改前确认）

1. 当前 [RepoPilot](file:///Users/mac/Documents/简历与面试/RepoPilot) 目录还没有 `.git`，建议修改代码前先初始化 Git 并提交一版基线（方便查看 diff 与回滚）。
2. 当前这台 Mac 暂未检测到 `java` / `mvn` / `python3` / `docker` 环境，本地可直接完成全部代码与文档改造，测试需要在装好 JDK 21 + Maven + Docker + Python 的环境里执行。
