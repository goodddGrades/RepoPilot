# V2 可靠性重构交付报告：按 ID 抢占 / 单通道批量发布 / 退避拓扑退役

日期：2026-12-04　分支：`develop`　范围：Step 1 + Step 2 + Step 3 一次做完

---

## 1. 结论先行

| 项 | 结果 |
| --- | --- |
| 服务端单元测试 | **118 passed / 0 failed / 0 skipped** |
| 服务端集成测试（真实 MySQL + 真实 RabbitMQ + 真实 Redis） | **275 passed / 0 failed / 0 skipped** |
| 服务端合计 | **393 passed / 0 failed / 0 skipped** |
| Worker 测试 | **276 passed / 4 skipped**（4 条为"真实 CLI 冒烟需显式开启，会产生真实费用"的成本门控，非环境缺失） |
| 构建 | `./mvnw verify` → **BUILD SUCCESS，EXIT=0** |
| 推送 | **未 Push**（仅本地 commit） |

三处目标全部落地：**两阶段 SKIP LOCKED 扫描 → 按 ID 单条全条件原子 UPDATE**、
**每条消息新建 Channel → 单长连接单 confirm 通道 + 批量领取**、
**4 层 8 队列拓扑 → 两层（业务队列 + DLX/DLQ）**，退避唯一时钟收敛到数据库 `next_retry_at`。

---

## 2. 验证环境（全部真实依赖，无替身）

| 组件 | 实际形态 |
| --- | --- |
| OS / Shell | Windows 10，Git Bash（`MSYS_NO_PATHCONV=1`，避免 `/` 被转成 Windows 路径） |
| JDK | 21.0.10（`/c/Users/15334/.jdks/ms-21.0.10`） |
| MySQL | 本机隔离实例 `127.0.0.1:13306`，库 `repopilot_it`（`tools/it-mysql.sh` 起） |
| RabbitMQ | 容器 `repopilot-rabbitmq` 3.13.7-management，`127.0.0.1:5672` |
| Redis | 容器 `repopilot-redis` 7.2.5，`127.0.0.1:16379`（**本轮首次真正接入集成测试，见 §5 第 2 条**） |
| Worker 解释器 | `~/.workbuddy/binaries/python/envs/default/Scripts/python.exe`（仓库内 `.venv` 缺 `pika`） |

### 2.1 实际执行的命令

```bash
cd repopilot-server
export JAVA_HOME=/c/Users/15334/.jdks/ms-21.0.10 \
  REPOPILOT_IT_DB_HOST=127.0.0.1 REPOPILOT_IT_DB_PORT=13306 \
  REPOPILOT_IT_DB_NAME=repopilot_it REPOPILOT_IT_DB_USER=repopilot \
  REPOPILOT_IT_DB_PASSWORD=repopilot_it_only \
  REPOPILOT_IT_RABBIT_HOST=127.0.0.1 REPOPILOT_IT_RABBIT_PORT=5672 \
  REPOPILOT_IT_RABBIT_USER=repopilot REPOPILOT_IT_RABBIT_PASSWORD=repopilot_dev_pwd \
  REPOPILOT_IT_REDIS_HOST=127.0.0.1 REPOPILOT_IT_REDIS_PORT=16379 \
  REPOPILOT_IT_REDIS_PASSWORD=repopilot_dev_pwd \
  REPOPILOT_IT_REQUIRE_ALL_UP=true
./mvnw -o -B verify -DargLine="-Xmx1280m -XX:MaxMetaspaceSize=512m -Xss512k"
# → BUILD SUCCESS，EXIT=0，耗时 2m26s（单元 118 + 集成 275）
```

```bash
cd repopilot-worker
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' \
  WORKER_TEST_RABBIT_HOST=127.0.0.1 WORKER_TEST_RABBIT_PORT=5672 \
  WORKER_TEST_RABBIT_USER=repopilot WORKER_TEST_RABBIT_PASSWORD=repopilot_dev_pwd \
  WORKER_TEST_REDIS_HOST=127.0.0.1 WORKER_TEST_REDIS_PORT=16379 \
  WORKER_TEST_REDIS_PASSWORD=repopilot_dev_pwd \
  RABBIT_HOST=127.0.0.1 RABBIT_PORT=5672 RABBIT_USER=repopilot \
  RABBIT_PASSWORD=repopilot_dev_pwd RABBIT_VHOST=/
~/.workbuddy/binaries/python/envs/default/Scripts/python.exe -m pytest -q
# → 276 passed, 4 skipped，EXIT=0，耗时 2m31s
```

`-DargLine` 限内存不是可选项：16 GB 机器上并行跑 `npm run build` 时，测试 JVM 默认堆会让
fork 进程 malloc 失败，报成 "Crashed tests"，看起来像用例崩了其实是 OOM。

---

## 3. 三个 Step 的实际改动与证据

### 3.1 Step 1：两阶段 SKIP LOCKED → 按 ID 单条原子 UPDATE

**问题**：V1 的 `claimOne` 先 `SELECT ... FOR UPDATE SKIP LOCKED` 扫一批候选、加锁，
再回写 `active_attempt_id`。两个阶段之间锁必须跨语句持有，长事务；
且"谁抢到了"由 `UPDATE` 的影响行数决定，扫描结果只是**建议**——
扫描与更新之间候选状态变了就只能空转重扫。

**改法**：消息里本来就带着 ID（`run.ready` → `runId`，`evaluation.ready` → `jobId`），
所以不需要扫表。新增 `POST /internal/v1/work/claim-one`，直接对给定 ID 做
**一条全条件 UPDATE**，把全部前置条件写进 `WHERE`：

`EvaluationRunMapper.claimById` 的 5 个条件：
`status = 'QUEUED'`、`active_attempt_id IS NULL`、`next_retry_at IS NULL OR <= now`、
Runner 能力匹配、实验状态允许执行。

`EvaluationJobMapper.claimById` 额外加**串行门控**：前序 `execution_order` 必须全部终态。
这里踩到 **MySQL 错误 1093**——`UPDATE t ... WHERE NOT EXISTS (SELECT ... FROM t ...)`
在 MySQL 里不合法。解法是把它物化成派生表（用 `GROUP BY` 阻止 `derived_merge` 优化器
把派生表合并回原表），再用 `MIN(execution_order)` 表达"有没有更早的未完成项"。

**判据只有一个**：影响行数。`= 1` 抢到，`= 0` 没抢到。没有"再查一次确认"。

**并发冲突的收敛**（用户提前对齐的第 3 点）：
V7 外键要求先插 `run_attempts` / `job_attempts` 再挂 `active_attempt_id`，
而 `(run_id, attempt_no)` / `(job_id, attempt_no)` 有唯一索引。
无锁并发 `claim-one` 时，后手方在**插 Attempt**这一步就会 `DuplicateKeyException`。
统一收敛为 **409 `NOT_CLAIMABLE`**（新增错误码，区别于 `STALE_ATTEMPT`）：

1. `EvaluationClaimService.claimById`：插 Attempt → 捕获 `DuplicateKeyException` → `NOT_CLAIMABLE`；
   插成功但条件 UPDATE 影响行数 ≠ 1 → 也回 `NOT_CLAIMABLE`；
2. `WorkService.claimOne` / `claimRunById` 用 `DeadlockRetry.execute(tx, supplier)` 包住整个事务
   （含抖动退避），外层 `catch (isRetryableLockFailure)` → 409；
3. 进入 `DeadlockRetry` 前加**廉价预检**：`active_attempt_id != null` 直接 409，
   不进事务、不参与死锁竞争。

Run 抢占成功后继续触发 `experimentMapper.markRunning`，与 V1 行为一致。

**PENDING → QUEUED 的推进不能只靠扫表**：`promotePendingById` 在抢占侧就地消竞态，
避免"调度器还没扫到、消息已经到了"导致 409 空转。

**孤儿重投补全评测 Job**（用户提前对齐的第 4 点）：
`WorkService.redispatchOrphans(now)` 两条循环，Run 与评测 Job 各一条。
评测候选的 4 个条件与用户要求逐条对应：

| 要求 | 实际 SQL |
| --- | --- |
| PENDING 或退避到点 | `j.status = 'PENDING' OR (j.status='RUNNING' AND j.next_retry_at IS NOT NULL AND j.next_retry_at <= :now)` |
| 无 active_attempt_id | `j.active_attempt_id IS NULL` |
| `updated_at < now - 30s` | `j.updated_at < :staleBefore`（`redispatchStale=30s`） |
| 前序 execution_order 终态 | `NOT EXISTS (... pi.execution_order < i.execution_order AND prev.status NOT IN ('COMPLETED','FAILED','SKIPPED'))` |

命中后补写 `evaluation.ready`（`outbox.writeEvaluationReady`），
并在同一事务内先 `touch`（把 `updated_at` 推到当前）——
于是同一任务在一个节流窗口内最多被重投一次，不会形成"投递 → 抢不到 → 立刻再投"的空转。
代价是**恢复延迟上界 = 一个节流窗口（30s）**，这一点写进设计文档，不靠猜。

**证据**：新增 `ClaimByIdIT`（290 行，6 个用例）：并发 8 线程抢同一 Run 只允许 1 个成功、
能力不匹配 409、串行门控拦住前序未完成的 Job、`promotePendingById` 消竞态、
`redispatchOrphans` 对 Run 与 Job 都补出 `*_ready` 事件。

### 3.2 Step 2：每条消息新建 Channel → 单长连接 + 单 confirm 通道 + 批量领取

**问题**：`RabbitEventPublisher` 每发一条消息建一次连接 + 一次通道 + 一次 `waitForConfirms`。
一次扫描 50 条 = 50 次 TCP 握手 + 50 次 AMQP 协商，且每次 `publisher confirm` 都要串行等。

**改法**：
- `RabbitEventPublisher`：单长连接 + 单 confirm 通道，`synchronized(lock)` 串行化发送；
  `waitForConfirms` 抛异常时**丢弃通道**（confirm 通道出错后状态不可信，
  复用会导致后续消息全部走错状态）；`available()` 带 5 秒 `PROBE_TTL_NANOS` 缓存，
  探测失败不阻塞发布线程。
- `OutboxPublisherService` 重写为三段：`claimBatch(candidates)` → 逐条 `publish()`（**事务外**）
  → `applyBatch(results)`。发布不在事务里是刻意的：broker 往返失败/超时不该把数据库事务拖死。
- `OutboxEventMapper`：`lockPublishableBatch(ids, now, maxAttempts)` +
  `claimForPublishBatch(ids, publisherId, leaseUntil, claimTokenHash, now)`，
  领取仍走 claim-token fencing + 租约，多实例并发发布不会双发。

**证据**：新增 `RabbitEventPublisherConnectionTest`（4 个用例），用替身直接**数调用次数**——
因为连接复用的收益没有任何功能表现（不复用照样发得成功），功能测试发现不了它：

| 用例 | 断言 |
| --- | --- |
| 连续发布三次 | `createConnection()` 只调用 **1** 次、`createChannel()` 只调用 **1** 次 |
| 可用性探测五次 | 只握手 **1** 次（5 秒缓存窗口生效，原实现是每次探测都建连接） |
| confirm 超时 | 判 `uncertain` 而不是失败，且**丢弃通道**——下一个 publish 必须重新建连（`createConnection()` → 2 次） |
| `waitForConfirms` 返回 false（NACK） | 判 `failed` 而不是成功——忽略返回值等于把 broker 的明确拒绝当成功，Outbox 标 PUBLISHED 后这条消息永远不再重发 |

真实 broker 上的拓扑与发布闭环由 `RabbitTopologyIT`（27 条）、`MessagingReliabilityIT`（13 条）、
`MessagingRecoveryIT`（3 条）覆盖。

### 3.3 Step 3：退避拓扑退役 + 消费结局收敛 + claim-one 契约

#### (a) 拓扑从四层 8 队列砍到两层

`RabbitTopology` 整体重写，删除：`RETRY_EXCHANGE`、`RETRY_EXCHANGE_LEGACY`、
`REPUBLISH_EXCHANGE`、`REPUBLISH_QUEUE`、`RK_REPUBLISH`、`RETRY_KEY_PREFIX`、
`RETRY_BACKOFF_MILLIS`、`RETRY_TIER_COUNT`、`retryQueueName`、`retryRoutingKey`、
`isValidRetryTier`、`retryTierOfRoutingKey`、`HEADER_ORIGINAL_ROUTING_KEY`。

保留：`EVENTS_EXCHANGE`（**仍是 topic**，按用户要求）、`DLX_EXCHANGE`、DLQ，
以及 `HEADER_RETRY_TIER`（仅用于给 DLQ 里的旧消息生成摘要，不再参与路由）。

删退避队列的 4 条理由（写进了类注释，不只写在报告里）：

1. **两套退避时钟会打架**：任务重试权威在数据库 `next_retry_at`，
   broker TTL 队列里再有一套，运维回答"下次什么时候重试"得同时看 DLQ 深度和数据库字段；
2. **退避时长无法按失败原因区分**：TTL 是队列级参数，同档消息等一样久；
   数据库字段可以由失败原因算（配置错误少等、依赖不可用多等）；
3. **消息本来就不是任务**：消息只是唤醒信号，丢了只是慢一个扫描周期
   （`WorkService.maintain()` 会重新发 `*_ready`），不需要在 broker 侧保住它；
4. **队列数随档位和事件类型膨胀**：V1 为此加了再发布队列，代价是多一次 broker 转发 +
   一次消费者处理 + 一套"必须 confirm 才能 ACK"的脆弱顺序，删掉后复杂度归零。

**交换机类型保持 `topic`**（用户提前对齐的第 2 点）：broker 里 `repopilot.events`
已存在且是 topic，改 `direct` 会 `PRECONDITION_FAILED` 让声明直接失败。
精确 key 路由行为与 direct 等价，且平滑兼容存量绑定。

#### (b) 消费结局从"重试/再发布"收敛为四种

`ConsumerMetrics` 删 `retried`/`republished`，新增 `deferred`（可重试失败但已 ACK，
退避交给数据库）与 `held`（本地队列满，背压故意不确认）。
**两者告警含义相反**：`deferred` 涨说明后端抖过，`held` 涨说明 Worker 消费能力不够，
必须分别可见，不能合成一个"重试"。

`ConsumerStatsController` 的 `failed` 推导改为：有 `failed` 字段就用它，否则**用 `deadLettered`**。
V2 起不再用 `retried` 参与推导——那会让失败数依赖一个 Worker 永远不发、恒为 0 的字段，
看板上表现为"没有失败"而真实原因是"没有接线"。

Worker 侧 `consumer.py` 整体重写（-548/+? 行）：
- 删 `handle_republish` / `_publish_to_retry` / `republish_once` / `channel.confirm_delivery()`；
- 新增 `resolve_target(envelope)`：从信封里解出"要点名执行哪个任务"，
  `run.ready`/`run.finished` → `("RUN", payload.runId)`、`evaluation.ready` → `("EVALUATION", payload.jobId)`；
- `ConsumeSummary` 不变量改为 `delivered == acked + dead_lettered + reject_failed + held`；
  `deferred` 是 `acked` 的子集，**不参与**不变量（否则同一条消息会被数两次）；
- `on_wakeup(kind, task_id)` 返回 `False` → `held += 1` 且**不 ACK**，
  让 broker 侧停止投递直到本地腾出槽位（先拿本地槽位再 ACK 的背压）。

> **这里补掉了一个静默退化**：Step 1 做完了 `claim-one` 端点，但消费者回调还是
> `on_wakeup()` 不带参数——功能上"还能跑"（退回扫表），V2 全部收益（少扫一遍表）静默丢失。
> 补 `resolve_target` + `schedule_task_or_wakeup` 之后，消息里的 ID 才真正被用上。

#### (c) `claim-one` 写进契约

`docs/contracts/openapi-execution.yaml` 新增 `/internal/v1/work/claim-one`
（`operationId: claimWorkById`，200 / 400 / 401 / 404 / 409 + `ClaimOneRequest` schema），
把"单条全条件原子 UPDATE、影响行数是唯一判据、409 `NOT_CLAIMABLE` 语义"写进契约而不是只写在代码注释里。

#### (d) 迁移工具改造成退役工具

`tools/migrate_retry_topology.py`（471 行）删除，替换为
`tools/retire_retry_topology.py`（502 行）+ `deploy/RUNBOOK-retire-retry-topology.md`（184 行）。

工具改造的关键点：目标拓扑**已经不存在了**，所以它不再是"迁移"而是"退役"——
三阶段 `drain → verify → purge`，从信封的 `eventType` 恢复 routing key
（**不信** `x-original-routing-key`：更早的信封版本里没有这个 header，信它会静默丢消息），
`MAX_DRAIN_ROUNDS=10`（wait 队列的 TTL 会持续往业务队列溢出，drain 不是一轮能完成的），
purge 前重查深度。12 个单测覆盖。

---

## 4. 反事实断言：删掉的东西真的不在了

删代码最容易的失败方式是"删了一半"——声明没了但某处还在 `basic_publish` 到已删除的 exchange，
运行时才 404。所以本轮刻意加了三组**反向断言**：

| 断言 | 位置 | 防的是 |
| --- | --- | --- |
| broker 上一个 V1 实体都不该存在（`*.retry.*`、`*.republish`、`repopilot.events.retry*` 全 null） | `RabbitTopologyIT.A2b` | 声明代码删了但 broker 里残留，旧消费者还在绑 |
| `repopilot.consumer.retried` / `.republished` 两个 counter **不再注册** | `MessagingObservabilityIT.retiredCountersAreGone` | 指标名留着但永不增长——看板上是一条恒为 0 的曲线，让人以为"没有重试"而不是"没有重试机制" |
| Worker 源码里不再出现 `confirm_delivery(` / `REPUBLISH_` / `RETRY_KEY_PREFIX` | `test_consumer_protocol` 静态扫描 | 常量删了但某条分支还在用 |
| V1 的 `retried` 字段不再参与 `failed` 推导 | `MessagingObservabilityIT.retriedFieldNoLongerContributesToFailed` | 推导逻辑被"顺手加回来"，失败数变成恒 0 |

---

## 5. 本轮修掉的测试侧问题（都指向真实缺陷，没有靠放宽断言换绿）

1. **`MessagingObservabilityIT` 2 个失败**——用例还按 V1 假设断言
   `failed = retried + deadLettered`（期望 3）、并断言 `retried` counter 存在。
   改为 V2 语义（`failed = deadLettered`、断言 `deferred`/`held`），并**新增**一条
   `retriedFieldNoLongerContributesToFailed` 反向断言。
2. **`RateLimitIT` 8 个 skipped**——缺 `REPOPILOT_IT_REDIS_HOST`。
   Redis 容器本来就在 `:16379` 跑（`application-it.yml` 默认端口也对），只是门控变量没给。
   补齐后 **8/8 真跑**，`ApiHealthIT` 也因 `REPOPILOT_IT_REQUIRE_ALL_UP=true` 从"skip 1 条"变成 4/4。
3. **`test_consumer_execution.py` 3 个用例 `slow.entered.wait(5)` 超时**——
   **真实缺陷**：`runtime.run_task` 调 `poller.run_once_by_id`，而测试替身
   `BlockingPoller`/`CountingPoller`/`FlakyPoller` 只实现了 `run_once`，
   `AttributeError` 被 `_loop` 的 `except` 吞掉，表现为"卡住"而不是报错。
   三个替身补 `run_once_by_id` 委托。
4. **`ConsumerStatsController` 注释里一个字符是坏的 UTF-8**（"真��只在"），
   顺手修正——注释里的乱码会让后来的人怀疑整段结论是否可信。

---

## 6. 上线顺序与回滚

顺序（详见 `deploy/RUNBOOK-retire-retry-topology.md`）：

1. 部署后端（声明两层拓扑；**保留** DLX/DLQ，不删业务队列）；
2. 部署新 Worker（`WORKER_CLAIM_MODE=mq`）；
3. 用 `tools/retire_retry_topology.py --phase drain` 把旧 wait 队列里的消息捞回业务队列；
4. `--phase verify`：确认 V1 实体上深度为 0；
5. `--phase purge`：删旧队列与旧交换机。

回滚：`WORKER_CLAIM_MODE=poll` 让 Worker 退回"按批扫表领取"，
完全不依赖消息——V2 的 `maintain()` 与 `poll` 模式都在，
即使 broker 全不可用，任务仍会在一个扫描周期内被领走。
这是"消息只是加速器"这句话的兑现方式。

---

## 7. 提交与推送状态

- 本地 commit：`0bd7008`　`refactor(reliability): V2 抢占/发布/退避拓扑重构（Step 1+2+3）`
  42 files changed, 3825 insertions(+), 2550 deletions(-)（含 6 个新文件、2 个删除文件）。
- **未 Push**（按 `AGENTS.md` 205-206，push 需逐次显式授权）。
- 本轮**不含**以下工作区的无关改动：`README.md`、`repopilot-worker/app/evaluator/judge.py`、
  `repopilot-worker/tests/test_judge_evaluator.py`、`docs/reviews/e2e-2026-11-02-trace-eval.md`、
  `docs/assets/`——这些是另一条工作线（轨迹/评测链路 e2e 排查）的成果，不混进本次提交。
- 三份方案文档（`RepoPilot_V2_*.md`）留在工作区未跟踪：它们是过程稿，不属于仓库资产。

---

## 8. 已知未覆盖项（不掩饰）

| 项 | 状态 | 原因 |
| --- | --- | --- |
| `test_cli_runner_smoke.py` 4 条 | skipped | 真实 CLI 冒烟会产生真实费用，必须显式开启；不能为了"0 skip"默认打开 |
| 多实例并发发布的吞吐上限 | 未压测 | 本轮只证明正确性（不双发、不丢），没做吞吐基线；`RabbitTopologyIT` 的"1 次发布只建 1 个连接"是唯一量化断言 |
| wait 队列退役的实际 drain 时长 | 未实测 | 需要先造出真实积压；RUNBOOK 给了 `MAX_DRAIN_ROUNDS` 与排障对照表，但没有生产量级的数据 |
