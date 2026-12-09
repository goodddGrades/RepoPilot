# 消息可靠性运维手册（TASK-011 / TASK-013）

面向**跑这套系统的人**：发布链路卡住了怎么办、积压怎么看、能不能手动补发。
设计约束见 [`../architecture/06-reliability-design.md`](../architecture/06-reliability-design.md) 的「重试」与「Outbox 与 MQ」两节。

## 0. 三句话版本

1. **消息丢了不会变成任务不做。** `outbox_events` 是唯一真相，RabbitMQ 只是加速器。
   broker 挂了业务照跑，只是慢一个轮询周期（默认 1s）。
2. **重复投递是正常的，不是故障。** confirm 丢失、消费者 ACK 前崩溃、发布器租约过期被重新领取，
   三个来源都会产生重复。去重靠 `claim-one` 的条件更新（同一个 Run 只能被占一次），
   重复**没有业务效果**。
3. **不要用"消息发成功了"判断 Agent 跑成功了。** 发布成功只表示"消费者被唤醒了"；
   Agent 是否成功由 `evaluation_runs` 的终态和 Attempt 回执决定。
4. **TASK-013 起，Worker 真的通过 RabbitMQ 消费了。** V3 的结构是
   **主任务队列 + 3 档原生 TTL 等待队列 + DLX/DLQ**：
   `repopilot.tasks` / `repopilot.retry.wait.5s|30s|120s` / `repopilot.events.dlq`。
   等待由 broker 的 TTL 完成（到期自己回流主队列），数据库的 `next_retry_at`
   退居**保护时限**，只救断电与丢包。契约错误直接进 DLQ，不无限重投。
   死信用 `GET/POST /internal/v1/messaging/dead-letters` 查询与受控重放。

## 1. 链路全貌

```
业务事务（实验提交 / Run 封口 / 重评开轮）
  └─ 同事务写 outbox_events（PENDING）        ← 状态变了但通知写失败 = 不可能
        │
OutboxScheduler（每 1s）                      ← 数据库扫描是恢复通道
  └─ 短事务批量领取：FOR UPDATE SKIP LOCKED → 整批挂租约 + 共用 claimToken → 提交
        │                                    ← 事务在这里就结束了
        ├─ 网络 IO（不持锁，逐条串行 confirm）
        │    RabbitEventPublisher：PERSISTENT + mandatory + publisher confirm
        │    routing key = RabbitTopology.routingKeyFor(eventType)
        │    （run.ready → task.ready：事件名不等于投递键）
        │    单长连接 + 单 confirm 通道（懒创建、断线重建、publish 同步化）
        │    共享通道是安全的：confirm 与 return 的回调都在 publish 返回前处理完
        │
        └─ 短事务批量回写（带 fencing）
             routed  → PUBLISHED（终态）
             失败    → retry_count+1，指数退避+抖动，仍 PENDING
             超上限  → FAILED，等人工

消费者（Python Worker，prefetch=1）
  └─ 解析信封 → 校验版本 → 把 runId 塞进本地有界队列 → ACK
       （队列满则不 ACK，靠 prefetch=1 形成背压）
            └─ 执行线程 → POST /internal/v1/work/claim-one   ← 按 ID 抢占
                  └─ 409 表示已被别人领走 / 状态未就绪 → 直接丢弃
            └─ 干完活 → POST /internal/v1/run-attempts/{id}/complete
                 （Agent 输出 + Trace + 规则/Judge 得分与结论，一次交回）
```

**等待归 broker，兜底归数据库**（V3）：

```
任务失败（Worker 调 /fail）
  └─ 后端在同一条 UPDATE 里：status='QUEUED'、清 active_attempt_id、
     next_retry_at = now + 档位时长 + 30s  ← **保护时限**，不是重试时刻
        │
        ├─ 路径 A（正常）：Worker 按回执里的 retryRoutingKey 把持久化消息
        │                 投到 retry.wait.<档位>，TTL 到期 broker 自己回流主队列
        │
        └─ 路径 B（断电 / MQ 丢包）：RunMaintenanceScheduler 巡逻，
                          next_retry_at 到期后补写一条 run.ready
```

消息只是"该干活了"的唤醒信号。路径 A 丢了、被 ACK 掉、甚至进了 DLQ，
任务本身都还在数据库里，路径 B 会在保护时限到期后接管。
V1 的四层退避拓扑（重试交换机 + 再发布交换机 + 再发布队列）已在 V2 删除，
清理步骤见 `deploy/RUNBOOK-retire-retry-topology.md`。

**领取与回写都是短事务，中间那次网络往返在事务外。** 这是 `06-reliability-design.md`
"不持锁跨网络"的直接落地：否则一条 5 秒的慢消息会把整行锁住 5 秒，期间所有发布器卡在这行上。

### 1.1 两条消费通道：消息与轮询（TASK-013-B）

Worker 有两条通道能触发执行，**两者并存是有意的**：

| 通道 | 作用 | 开关 | 默认 |
| --- | --- | --- | --- |
| RabbitMQ 消费 | 快速唤醒：消息到了就干活 | `WORKER_RABBITMQ_ENABLED` | **关** |
| HTTP 轮询 | 兜底：消息丢了、broker 挂了、消息误入死信，任务最终仍会执行 | `WORKER_AUTOSTART` | 开 |

**为什么消息通道默认关闭**：Worker 靠轮询就能完整工作，消息是**加速器**不是依赖。
默认打开会让"没配 RabbitMQ"这种完全合法的部署直接起不来。

**为什么不会重复执行**：两条通道最后都收敛到同一个 `run_once() → claim-one`。
`claim-one` 用一条**带全部条件**的 UPDATE 决定"谁执行"（状态、退避、活跃租约、重试预算、
能力匹配），影响行数 1 是赢家、0 是输家，
因此**同一任务只会被一个 Worker 领到一次**；另一条通道这一轮领到 409，什么也不做。
换句话说，重复的是**唤醒**，不是**执行**。

**ACK 时机**：本地队列**已接下这个 runId** 之后才 ACK。
ACK 表达的是"这条唤醒已经被可靠接住"，**不是**"任务已经执行完"：

- 本地队列满 → 不 ACK，靠 `prefetch=1` 形成背压；消费者不会在"本地排队"期间占着服务端租约；
- 执行线程已停止 → 交接失败 → 不 ACK，连接关闭后由 broker 重投；
- 极端情况：ACK 之后进程被强杀，这次唤醒没被执行——任务仍是 QUEUED，
  `WORKER_AUTOSTART=true`（默认）时由轮询兜底领走。纯消息模式下这个窗口存在，见 §11。

消息不是任务：真正的执行由 `claim-one` + 租约决定，ACK 从不代表"已经跑过"。

**长任务不占用消费者**：`on_wakeup` 只把 `runId` 放进本地有界队列就返回。
真正的 Agent Run 由 `runtime` 里**唯一的 `worker-exec` 线程**串行执行，
回调里只有"解析 + 校验 + 入队 + ACK"四件短事（几百微秒）。
因此 `prefetch=1` 也不会让一个跑十分钟的任务把连接堵住。

**唤醒用有界队列 + 兜底信号**（V2 改法）：
能点名任务的事件（只剩 `run.ready`：V3 一题一任务，评测不再单独有事件）把 `runId` 放进
长度上限 `WORKER_TASK_QUEUE_SIZE`（默认 256）的本地 deque；
入队成功才 ACK，队列满就不 ACK——**背压交给 broker，而不是在本地无限堆内存**。

**不 ACK 只是刹车，不是交接**：被扣下的那条消息占着 `prefetch=1` 的唯一窗口，
broker 不会在窗口空出来后自动重投给同一个消费者——它在等 ACK。所以执行线程
**每跑完一批**都要调 `consumer.release_held()`：本地队列一有空位，就把扣下的唤醒
重新交给 `on_wakeup`，成功后在消费线程里补 ACK（经 `add_callback_threadsafe`，
pika 的 channel 不是线程安全的）。少这一步，Worker 会停在"进程活着、队列几百条
ready、一条 unacked、日志静默"的永久卡死状态；2026-12-09 的端到端实验实测复现过。
补 ACK 时不再记一次 `acked`——这条消息的结局第一次已经记为 `held`，
重复记账会破坏 `delivered == acked + dead_lettered + reject_failed + held`。

点不出名的事件（`experiment.finished`，它只通知"收口了"）仍走
"计数 + Event"的扫库兜底：计数器 +1 并置位 Event，执行线程按计数跑对应轮次，
**某一轮 claim 为空就提前收敛**。两种机制并存的原因是它们回答不同的问题：
前者是"去干这一件"，后者是"去看看还有没有活"。

**重复投递**是正常边界：同一条消息投 N 次，N 次都会走到 `claim-one`，
第 2..N 次只影响 0 行、返回 409，副作用不会发生第二次。
代价最多是几次多余的 409 往返，发生在执行线程里，不占消费回调。

## 2. 三个不可违反的约束

| 约束 | 不这么做会怎样 |
| --- | --- |
| **确认回写必须 fencing**（`claim_token_hash` 匹配 **且** `lease_until > now`） | 租约过期的失效发布器回来写确认，会把新领取者正在处理的事件误标 PUBLISHED，该事件**永久不再重发** |
| **不确定 ≠ 失败**（confirm 超时按可重试算） | 把"可能已投递"当成"没投递"，事件被无限重投；反之当成成功则事件静默丢失。可重试的代价是重复，而重复由 `claim-one` 的条件更新吸收 |
| **Outbox 写入必须 `MANDATORY` 传播** | 用 `REQUIRED` 时"忘记加事务"会静默成功：Outbox 单独提交、业务回滚，产生指向不存在 Run 的通知 |

## 3. 指标

### 3.1 发布侧（Outbox）

| 指标 | 含义 | 告警建议 |
| --- | --- | --- |
| `repopilot.outbox.published` | 确认成功并标 PUBLISHED 的事件数（Counter） | 突然归零而 `pending` 上升 → 发布链路卡住 |
| `repopilot.outbox.scan.errors` | 发布轮次抛异常的次数（Counter） | 持续增长 → 数据库或配置有问题 |
| `repopilot.outbox.publish.failed` | 单条事件发布未成功的次数（Counter） | 持续增长 → 不可路由 / 连接故障 / confirm 超时 |
| `repopilot.outbox.exhausted` | 重试达到上限被置 FAILED 的事件数（Counter） | 增长 → 有人需要重新投递 |
| `repopilot.outbox.pending` | 仍待发布的事件数 | 持续增长 → MQ 不可用或发布器停摆 |
| `repopilot.outbox.oldest.pending.age.seconds` | 最老的未发布事件已积压的秒数 | **最有效的单一信号**：>60s 说明链路有问题 |
| `repopilot.outbox.failed` | FAILED 事件存量（永不自动清理） | >0 → 需人工介入 |

`oldest.pending.age` 比 `pending` 数量更有用：积压 3 条可能是正常突发，
积压 3 条且最老的等了 10 分钟一定是故障。

### 3.2 消费侧（TASK-013-E）

| 指标 | 含义 | 告警建议 |
| --- | --- | --- |
| `repopilot.consumer.consumed` | 消费成功并 ACK 的消息数（Counter） | — |
| `repopilot.consumer.failed` | 消费失败的消息数（Counter） | 增长 → 消费者侧有系统性问题 |
| `repopilot.consumer.dead_lettered` | 进入死信队列的消息数（Counter） | **增长即需人工介入** |
| `repopilot.consumer.duplicate` | 重复投递的消息数（Counter） | **V2 起恒为 0**：重复由 `claim-one` 吸收，消费者不再有"识别重复"这个动作。保留该名字是为了与上报协议字段对齐，不应用于告警 |
| `repopilot.consumer.deferred` | 可重试失败但已 ACK 的消息数（Counter） | 增长 → 后端一度不可用；任务走 3 档延迟队列重试，保护时限过后由数据库兜底 |
| `repopilot.consumer.held` | 因本地队列满而故意不确认的消息数（Counter） | 增长 → Worker 消费能力不足或 `WORKER_TASK_QUEUE_SIZE` 太小 |
| `repopilot.consumer.rejected` | 拒绝动作本身失败的消息数（Counter） | >0 → 连接不稳定，消息由 broker 重投 |
| `repopilot.consumer.dlq.depth` | 死信队列**当前存量** | >0 → 有死信待排查 |
| `repopilot.consumer.backlog.runs` | 待 Worker 领取的 Run 数（QUEUED） | 持续增长 → Worker 不足或消费者掉线 |
| `repopilot.consumer.backlog.oldest.age.seconds` | 最老的待领取 Run 已等待的秒数 | >300s → 任务在排队等 Worker |
| `repopilot.consumer.lease.expired` | 租约已过期但仍是 RUNNING 的 Attempt 数 | **持续 >0 → Worker 失联** |
| `repopilot.consumer.delivery.latency.avg.seconds` | 消息端到端平均延迟（发布确认→**首次被领取**） | 升高 → 链路排队 |
| `repopilot.consumer.delivery.latency.max.seconds` | 消息端到端**最坏**延迟 | 与均值并存：均值会掩盖卡住的那一条 |

延迟口径在 V2 变了：原来量的是"发布确认 → 消费者登记 Inbox"，
Inbox 删除后改用 `run_attempts.started_at` 的最早值。这更贴近真正要回答的问题——消息发出去之后，过了多久才有人开始干这件事。
负值（Attempt 早于发布确认，只可能出现在时钟回拨或数据被手工改动时）直接过滤，不参与统计。

消费者侧的计数不变量是 `delivered == acked + dead_lettered + reject_failed + held`。
`deferred` 是 `acked` 的**子集**（ACK 了但没干活），不参与等式；
`held` 参与等式，因为"故意不确认"是另一类结论，不是 ACK 的变体。

**V1 的 `repopilot.consumer.retried` / `republished` 已删除**：
broker 侧退避拓扑退役后，消息只有"ACK"与"进 DLQ"两种结局，没有中间态。
保留恒为 0 的计数器比删除更危险——看板上会出现一条平线，
让人以为"没有重试"而不是"没有重试机制"。
`duplicate` 是唯一的例外：它对应上报协议里的一个必填字段，
删指标会让字段名与指标名对不上，所以保留并在描述里写明"恒为 0、不要用于告警"。

**为什么消费计数由消费者上报**：一条被 reject 进死信的消息，
在 `outbox_events` 里仍然是 `PUBLISHED`（发布确实成功了），
业务表里也没有任何痕迹（它压根没走到 `claim-one` 那一步）。
**只有 broker 和消费者知道它的真实结局**。后端能观测到的
"外部信号"是队列深度与 DLQ 深度。

**上报的是增量不是累计值**：累计值在消费者进程重启后会归零，
后端累加就会让计数**倒退**。一个会倒退的计数器比没有计数器更危险，
因为它看起来是对的。

### 3.3 清理

| 指标 | 含义 | 告警建议 |
| --- | --- | --- |
| `repopilot.retention.outbox.deleted` | 清理任务删除的 Outbox 行数（Counter） | 长期为 0 → 清理任务可能没跑 |
| `repopilot.retention.errors` | 清理任务出现异常的轮次（Counter） | 增长 → 清理在失败 |
| `repopilot.retention.last.run.epoch.seconds` | 最后一次执行清理的时间 | 距今过大 → 清理任务没被调度 |
| `repopilot.retention.last.success.epoch.seconds` | 最后一次**成功**清理的时间 | 0 → 从未成功过 |
| `repopilot.retention.last.failure.epoch.seconds` | 最后一次**失败**清理的时间 | 0 → 从未失败过 |

**`repopilot.inbox.duplicate` / `repopilot.inbox.payload.conflict` /
`repopilot.retention.inbox.deleted` 随 V8 一起删除**（表没了，指标也就没有意义）。
`RetentionService` 的 `RetentionStatus` 同步去掉了 `inboxRetentionDays` /
`lastInboxDeleted` 两个字段——留着它们会让运维以为还有第二个清理对象。

**为什么"成功"与"失败"分开记**：合成一个布尔会丢掉排查方向。
"清理任务从 3 天前就一直在失败"要查为什么失败；
"3 天前成功过、之后没再跑"要查为什么没被调度——两者都显示"不健康"，
但处置完全不同。

### 3.4 指标暴露方式

后端用 Micrometer 注册。当前 `application.yml` 只暴露 `health,info`，
要抓指标需在部署配置里加：

```yaml
management:
  endpoints:
    web:
      exposure:
        include: health,info,metrics
```

或者引入 `micrometer-registry-prometheus` 后暴露 `prometheus` 端点。

**Worker 侧的累计消费统计**在 `GET /worker/status` 的 `consumer.totals` 字段里，
由 Worker 主动上报给后端（`POST /internal/v1/messaging/consumer-stats`）。

## 4. 排查手册

### 4.1 先看这三个查询

```sql
-- 各状态计数
SELECT status, COUNT(*) FROM outbox_events GROUP BY status;

-- 最老的未发布事件（判断卡了多久）
SELECT id, event_type, aggregate_id, retry_count,
       TIMESTAMPDIFF(SECOND, created_at, NOW()) AS age_seconds
  FROM outbox_events WHERE status = 'PENDING'
 ORDER BY created_at LIMIT 20;

-- FAILED（需要人工处理）
SELECT id, event_type, aggregate_id, retry_count, created_at
  FROM outbox_events WHERE status = 'FAILED' ORDER BY created_at;
```

### 4.2 按现象定位

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| `pending` 持续增长、`oldest age` 持续变大 | broker 不可用 | 查 `/api/health` 的 rabbitmq 组件；恢复后会自动补发，**不要手工改状态** |
| `pending` 不增长但 Run 一直 `QUEUED` | Worker 没在领取 | 与消息无关：查 Worker 是否在跑、`/internal/v1/work/claim-one` 是否 401 |
| `retry_count` 接近 `max-attempts`（默认 8） | 路由问题 | 多半是 **exchange 没绑 queue**：mandatory 退回会被当成失败。确认队列绑定后再重发 |
| 日志刷"发布确认被 fencing 拒绝" | 租约过短或发布太慢 | 调大 `app.repopilot.outbox.lease-seconds`（默认 30）。这是**告警不是错误**：说明 fencing 正在正确工作 |
| 某个 Run 反复 409 `NOT_CLAIMABLE` | 别人正在跑，或还在保护时限内 | 正常现象。持续超过最长档位加余量（120s + 30s）再查 `active_attempt_id` 与 `next_retry_at` 是否卡住 |

### 4.3 队列绑定

**V3 起路由键不再等于 `eventType`**。发布器用
`RabbitTopology.routingKeyFor(eventType)` 拿投递键，主队列只绑 `task.ready`：

| 事件名（信封） | 投递键（binding） | 目标队列 |
| --- | --- | --- |
| `run.ready` | `task.ready` | `repopilot.tasks` |
| `run.finished` | `run.finished` | `repopilot.experiment.finished` |
| `experiment.finished` | `experiment.finished` | `repopilot.experiment.finished` |

交换机需要为每个投递键绑至少一个队列，否则 mandatory 退回、事件永远发不出去：

```bash
# 列出当前绑定
rabbitmqctl list_bindings source_name destination_name routing_key

# 示例：绑定投递键 task.ready（注意不是 run.ready）
rabbitmqctl bind_queue repopilot.tasks source_name=repopilot.events routing_key=task.ready
```

**为什么不能图省事按事件名绑**：TTL 等待队列到期时
`x-dead-letter-routing-key` 只能写死一个字符串，无法表达"沿用原事件类型"。
主队列若按事件名绑定，3 个档位就得为每种事件类型各绑一次键。

## 5. 隔离与人工介入

### 5.1 什么情况下消息会被隔离

**先分清两件不同的事**：

| 类别 | 例子 | 去向 | 需要人管吗 |
| --- | --- | --- | --- |
| **业务 FAIL** | Agent 跑失败了、评测不通过 | **业务状态**（`evaluation_runs.status=FAILED`），消息本身处理成功 | 否，看业务报表 |
| **消息基础设施失败** | 契约错误、schema 不支持、拒绝动作失败 | **DLQ**（`repopilot.events.dlq`） | **是**，要人工判断 |

把这两者混为一谈是排查困难的主要来源：业务失败会让消息"成功"消费掉，
若把它也丢进 DLQ，DLQ 里就会塞满根本不需要重放的正常业务失败。

**消息侧进入 DLQ 的触发条件**：

| 触发 | 机制 | 该做什么 |
| --- | --- | --- |
| 信封 JSON 非法 | 消费者 `basic_reject(requeue=false)` | 查发布侧，通常是代码 bug |
| `schemaVersion` 不受支持 | 同上 | 升级消费者或回退消息版本 |
| 缺必填字段 | 同上 | **停止重试**，确认发布侧契约 |

**这几类都不允许 requeue 重试。** 无限重试会把一条坏消息变成队列永久阻塞——
这是 TASK-013 修掉的核心缺陷之一（此前用 `basic.nack(requeue=true)` 会把消息
放回队尾，"取一条→放回→再取一条"会绕回队首重复读到同一条）。

**可重试的失败不进 DLQ**：后端暂时不可用、依赖抖动这类是"过一会儿再试就好"，
消费者先投递一条持久化消息到对应的 `retry.wait.<档位>`，确认后再 ACK 原消息，
并计入 `deferred`。TTL 到期后 broker 自己把它送回主队列；
数据库的 `next_retry_at` 是**保护时限**，只在这条快路径失效时才由巡逻接管。
把可重试失败也塞进 DLQ，会让"需要人管"的信噪比迅速归零。

**DLQ 里能看到什么**：`x-death`（broker 记录的死信原因：哪个队列、因为什么、几次）、
原始信封（逐字节保留，便于还原是哪一条），以及消费者写入的
`x-last-error` / `x-first-failed-at`。
`x-death` 存在是"可追溯"的前提——没有它就无法知道一条死信是怎么死的。
（`x-retry-tier` 在 V3 又有了：Worker 投延迟队列时写入，TTL 到期回流后被 broker 原样保留，下一次失败据此进下一档。DLQ 摘要也读它，所以 V1 时期的老消息同样能显示。）

### 5.2 人工重新投递

`FAILED → PENDING`，**保留同一个 `event_id`**，并把 `retry_count` 归零。

```sql
-- 先确认这条事件确实还值得发（Run/Job 是否已到终态）
SELECT status FROM evaluation_runs WHERE id = (
  SELECT aggregate_id FROM outbox_events WHERE id = '<event_id>');

-- 确认无误后重新投递（保留 event_id，便于把 DLQ / Outbox / 消费者日志对上）
UPDATE outbox_events
   SET status = 'PENDING', retry_count = 0, next_retry_at = NULL,
       lease_until = NULL, publisher_id = NULL, claim_token_hash = NULL,
       published_at = NULL, updated_at = NOW(3)
 WHERE id = '<event_id>' AND status = 'FAILED';
```

服务内等价入口：`OutboxPublisherService.requeue(eventId)`。

**为什么保留 `event_id`**：它不是去重键了（去重靠 `claim-one` 的条件更新），
但它让"同一条业务事实"在所有地方都有同一个名字——DLQ 里的消息、Outbox 的行、
消费者日志里的那一行能直接对上。换 ID 等于每次重发都换一个身份，排查只能靠时间戳猜。
`retry_count` 归零是因为它统计的是"上一轮投递尝试了几次"，人工介入意味着新一轮从零开始。

**重新投递前必须先看聚合状态。** 如果 Run 已经 COMPLETED，重发只会让消费者
拿着一个已完成的 ID 去打 `claim-one` 并拿到 409——不会有副作用，
但日志里会多出一条让人误判的记录。

## 6. 保留策略

| 表 | 保留 | 理由 |
| --- | --- | --- |
| `outbox_events`（PUBLISHED） | 7 天（`REPOPILOT_RETENTION_OUTBOX_DAYS`） | 只为排查"某条消息什么时候发的"服务；业务真相在 Run/Job 行上 |
| `outbox_events`（PENDING / FAILED） | **永不自动删除** | PENDING 可能在重试窗口内；FAILED 是人工处理的唯一线索 |

`inbox_events` 已随 V8 迁移删除，不再有保留策略——去重不再是"一张表记多久"的问题。

**TASK-013 起已实现自动清理**（`RetentionService`，定时 + 分批），
不再是TASK-011 文档里说的"手工执行"。两条铁律：

1. **只删已完成且过期的。** Outbox 的判据是 `status='PUBLISHED'` **且 `published_at` 超保留期**，
   不是 `created_at`——3 天前创建、今天才发布的事件刚发布，可能还有消费者没处理完。
2. **分批删除。** 每条 `DELETE` 带 `LIMIT`，每批独立短事务，
   避免长事务锁住表、阻塞业务写入。批次大小可配（默认 500）。

（V1 还有第三条"Inbox 保留期必须长于重投窗口"。Inbox 删除后这条约束失去了对象：
去重由 `claim-one` 的条件更新完成，不存在"去重记录被清理掉、同一条消息又能重跑一遍"这种失效模式。）

### 6.1 排查看被清理了什么

```sql
-- 待发布积压与最老事件年龄（Outbox 未清理前一直可查）
SELECT COUNT(*) AS pending, MIN(created_at) AS oldest
  FROM outbox_events WHERE status = 'PENDING';

-- DLQ 深度（消息还在 broker 里，未被清理）
docker exec repopilot-rabbitmq rabbitmqctl list_queues name messages | grep dlq
```

## 7. 配置项

| 配置键 | 默认 | 调整它的时机 |
| --- | --- | --- |
| `app.repopilot.outbox.poll-interval-ms` | 1000 | 积压严重时可调小（会增加数据库轮询压力） |
| `app.repopilot.outbox.lease-seconds` | 30 | 日志频繁出现 fencing 拒绝时调大 |
| `app.repopilot.outbox.max-attempts` | 8 | 队列绑定长期修不好时可调大（但每次失败都会延后到 300s 上限） |
| `app.repopilot.outbox.batch-limit` | 100 | 单轮领取上限。V2 起**领取与回写各是 1 次短事务**（不再是每条一个事务）；发布仍在事务外逐条串行 confirm，所以这个数决定的是"一轮最多等多久"，不是越大越好 |
| `repopilot.outbox.publisher` | `rabbit` | 测试用 `fault-injecting` 注入故障 |

## 8. 故障演练

`MessagingReliabilityIT` 用可编程替身制造真实故障，不真的把 RabbitMQ 弄挂
（那既不可重复也会让 CI 不稳定）。13 个用例覆盖：

| 用例 | 验证的不变式 |
| --- | --- |
| 业务状态与 Outbox 同事务 | 不会出现"Run 回滚了但通知发出去了" |
| 信封只带 ID | 消息里没有待评测代码的输出、模型返回或密钥 |
| confirm 丢失 → 重发 | 消费者无重复业务效果 |
| 消息被退回 | 不算发布成功（无队列绑定时必须重发） |
| 失效发布器 fencing | 拿不到 0 行以外的结果，不会误标已发布 |
| 租约过期被接管 | 发布器崩溃后事件最终能发出 |
| 毒消息有限重试 | 8 次后置 FAILED，不无限重投 |
| 人工重投递保留 event_id | 消费者侧仍能去重 |
| MQ 不可用时 DB 扫描继续 | 恢复后不重跑已完成 Run |
| 全量重投 | 已完成 Run 不被拉回执行态 |
| 异内容隔离 | 不当正常重复静默 ACK |
| 通知接口状态码语义 | 重复 200 / 冲突 409 / 未知版本 400 |
| 未鉴权 401 | 不留任何痕迹 |

```bash
cd repopilot-server
export JAVA_HOME=/path/to/jdk21
eval "$(../tools/it-mysql.sh env)"
./mvnw -o test-compile
./mvnw -o failsafe:integration-test -Dit.test=MessagingReliabilityIT
```

## 9. 死信查询与受控重放（TASK-013）

```bash
BASE=http://127.0.0.1:18080
TOKEN=local-demo-token

# 查询（**不消费、不改变队列深度**）
curl --noproxy '*' -s -H "Authorization: Bearer $TOKEN" \
  "$BASE/internal/v1/messaging/dead-letters?limit=20"

# 受控重放：必须显式列出 eventId
curl --noproxy '*' -s -X POST -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"eventIds":["<eventId>"],"limit":10}' \
  "$BASE/internal/v1/messaging/dead-letters/replay"
```

**刻意不提供全量重放**：`eventIds` 为空返回 400，而不是"那就把整个 DLQ 都重放一遍"。
原因很直接——DLQ 里混着"数据损坏"和"依赖暂时不可用"两类消息，
批量重放会把前者也放回业务链路。

**重放保留原 eventId**：它让同一条消息在 DLQ、Outbox 与消费者日志里对得上。
去重不再依赖它——重放出去的消息照样走 `claim-one`，
若对应的 Run 已被占，抢占返回 0 行，重放**不会造成重复业务副作用**。
换句话说，重放的安全性来自"副作用入口的原子抢占"，而不是"消息 ID 唯一"。

**查询必须不改变队列**。实现上用 "hold 住全部 → 读完 → 统一放回"，
而不是"取一条→nack 放回→再取一条"——后者因为 nack 把消息放回**队尾**，
扫描会绕回队首重复命中同一条（实测：5 条消息 limit=20 得到 15 条，其中 10 条重复）。

### 9.1 查询后**立刻**查深度会看到 0 —— 这不是消息丢了

quorum 队列的 `basic.nack(requeue=true)` 是**异步重投**的：

```
basic_get(auto_ack=False) -> hold 住
basic_nack(requeue=true)  -> 此刻查深度 = 0
连接关闭                 -> 深度恢复为 1
```

所以在 `query()` 返回后的**几百毫秒内**用
`rabbitmqctl list_queues` 查 DLQ，会看到深度 0，
很容易误判成"死信被清空了"，甚至触发不必要的紧急处置。

**处置顺序**：

1. 先确认**最近是否有人调用过查询接口**（或跑过演示脚本 / 迁移工具）；
2. 若有，等 1 秒左右再看；
3. 仍为 0 才考虑"消息真的没了"。

**绝对不要**在查询后立刻执行 `queue_purge` 或 `queue_delete`——
此时消息正在重投途中，purge 会**真的把它丢掉**。

### 9.2 保留期清理的运维入口

清理是后台定时器，**成功时不打日志**（否则每小时一行噪声）。
于是"一直在跑"与"早就停了"在日志里完全同形——都是空的。
所以补了一个查询入口：

```bash
# 看状态：上次什么时候跑、删了多少、成功还是失败
curl --noproxy '*' -s -H "Authorization: Bearer $TOKEN" \
  "$BASE/internal/v1/messaging/retention"

# 立即执行一轮（规则与定时器完全相同，不接受任何过滤条件）
curl --noproxy '*' -s -X POST -H "Authorization: Bearer $TOKEN" \
  "$BASE/internal/v1/messaging/retention/purge"
```

响应里三个时间戳**分开**：`lastRunEpochSecond`（跑过没有）、
`lastSuccessEpochSecond`（成功过没有）、`lastFailureEpochSecond`（失败过没有）。
它们回答的是三个不同的问题：

| 现象 | 含义 | 先查什么 |
| --- | --- | --- |
| `lastRun=0` | 从未执行过 | 调度器是否启用、`app.repopilot.retention.*` 是否生效 |
| `lastRun` 很旧、`lastSuccess` 也旧 | 停了 | 应用是否还活着、定时线程池是否被占满 |
| `lastFailure` 比 `lastSuccess` 新 | 一直在失败 | 数据库锁、慢查询、删除条件 |

**手动 purge 不能成为绕过规则的入口**：接口不接受任何条件参数，
删什么完全由 `RetentionService` 决定——只删已发布且超期的 Outbox 行，
PENDING / FAILED 永不自动删除。FAILED 的人工清理只在代码里
（`purgeFailedOutbox`，强制要求显式时间下界），不暴露为 HTTP。

### 9.3 消费计数由消费者上报

`POST /internal/v1/messaging/consumer-stats`，**上报增量**。
后端的 `outbox_events` 无法回答"这一小时消费了多少条"：

| 消息结局 | `outbox_events` | 业务表 | 数据库能分辨吗 |
| --- | --- | --- | --- |
| 消费成功 | PUBLISHED | 有 Attempt / 结果 | 能（但滞后，且要逐条对） |
| 投递了但没人消费 | PUBLISHED | 没有任何痕迹 | **不能**（与下面一行同形） |
| 消费失败进 DLQ | PUBLISHED | 没有任何痕迹 | **不能**（与上一行同形） |

"投递了但没人消费"（要查消费者为什么没启动）与"消费失败进 DLQ"（要重放）
在数据库里完全一样：都只有一条 PUBLISHED 的 Outbox 行，业务表干干净净。
这个区分只有 broker 与消费者自己知道，所以计数只能由消费者上报。

V1 还有第三列 `inbox_events`，它能把"消费成功"和另外两种区分开
（有记录 = 消费到了）。Inbox 删除后这一列没了，于是连"消费成功"也只能靠
业务表反推——这正是为什么消费侧指标比发布侧更依赖上报。

## 10. 重试拓扑退役（V1 四层 → V3）

V1 的四层退避拓扑（重试交换机 + 3 个 TTL 等待队列 + 再发布交换机 + 再发布队列）
在 V2 被整段删除，V3 又装回其中**唯一有价值的一层**：队列级 TTL + 死信回流。
所以现在 broker 上**同时存在**两套长得很像的等待队列：

```
repopilot.retry.wait.t1 / t2 / t3        ← V1 命名，待清理
repopilot.retry.wait.5s / 30s / 120s     ← V3 在用，动不得
```

删错一组的后果不是"少一个队列"，而是**所有失败任务的重试永久失效**，
而 `--phase purge` 的退出码仍然是 0。工具的 `RETIRED_QUEUES` 与
`KEPT_QUEUES` 在导入期校验不相交，交集非空直接报错退出。

**代码删除后 broker 上的 V1 实体仍然存在**——声明器故意不自动删除，
因为自动删除会连带丢掉队列里尚未处理的消息。清理走专用工具：

```bash
# 1. 只看现状（只读，不改任何实体）
python tools/retire_retry_topology.py --verify-only

# 2. 把残留消息投回业务交换机（从信封 eventType 恢复**投递键**）
python tools/retire_retry_topology.py --phase drain

# 3. 校验残留队列已排空、保留拓扑仍在（含 3 个 V3 档位）
python tools/retire_retry_topology.py --phase verify

# 4. 确认无误后删除残留实体（**对仍有消息的队列会拒绝删除**）
python tools/retire_retry_topology.py --phase purge
```

**顺序不能换**：先删后迁 = 丢消息。工具强制这个顺序，
且 `verify` 在有积压时返回非 0 并阻止 `purge`；`purge` 前还会**重新检查深度**，
不信任"上次 verify 通过"（两次执行之间可能有新消息进来）。

投回的消息保留 eventId，并在头上打 `x-retired-from-queue` 以便追溯。
去重不靠它——重投出去的消息照样走 `claim-one`，抢不到就没有副作用。

**解不出 `eventType` 的消息不猜**：工具会原样放回并中止。
猜一个投递键会把消息投给错误的队列——消息不丢，
但被错误的消费者处理，且从日志上看不出来。

**`run.ready` 必须映射成 `task.ready` 再投**：V3 的事件名与投递键不是一回事，
原样用 `eventType` 当 routing key 会匹配不到任何绑定、被 broker 退回，
表现为"消息救回来了却一直失败"。`evaluation.ready` 则是**已知的无处可投**——
该事件类型随评测 Job 模型删除，工具会明确报出这一点，交人工处置。

V2 遗留的两个空队列（`repopilot.run.ready` / `repopilot.evaluation.ready`）
也属于清理对象，但**不在工具范围内**：`evaluation.ready` 消息重投只会变成死信，
工具无法在不丢消息的前提下处理它。手工步骤见 runbook §4.2。

完整的运维步骤、`rabbitmqctl` 兜底命令与排障对照表见
`deploy/RUNBOOK-retire-retry-topology.md`。

## 11. 尚未实现 / 已知限制

| 项 | 说明 |
| --- | --- |
| **告警接入** | Micrometer 指标已注册（含 TASK-013-E 补齐的消费侧、延迟、积压、租约超时、清理结果），但**未接告警平台**；§3 的阈值是建议值 |
| **DLQ 的独立保留策略** | DLQ 消息在 broker 里，**不受 `RetentionService` 管辖**（它只管数据库表）。DLQ 积压需要人工或独立策略处理。当前只提供 `repopilot.consumer.dlq.depth` 指标供告警，不自动清理 |
| **退避档位必须与 broker 拓扑一致** | 5s/30s/120s 是**队列级** `x-message-ttl`（声明期参数，改不了就得重建队列），`WorkerProperties` 启动时逐档比对 `RabbitTopology.RETRY_TIERS`，不一致直接构造失败。数据库的 `next_retry_at` 由同一份档位算出（档位 + 30s 余量），所以"改配置不改拓扑"这条路被堵死了 |
| **清理任务的调度器** | `RetentionService` 依赖 Spring 定时器，**单实例语义**。多副本部署会重复执行（幂等所以不会出错，但没有 leader 选举） |
| **跨机房/多集群** | 未验证。DLX 与业务交换机在同一 vhost，跨集群需要 federation 或镜像，语义要重新验证 |
| **消费统计的上报可靠性** | Worker 主动上报，**不保证送达**。上报失败的增量会在下一轮重报（宁可后端多计一次，也不让"处理了多少"对不上账），但 Worker 进程被杀时未上报的增量会丢失——所以后端计数是**下界**，不是精确值。精确对账要看 `run_attempts` 的实际行数 |
| **端到端延迟的样本窗口** | 延迟指标只统计**最近 100 条已发布事件**。窗口之外的慢消息不计入。这是为了避免全表 JOIN 在大库上变贵，代价是"很久以前卡住的那条"不会出现在延迟指标里 |
| **单执行线程（不并发跑多个 Run）** | 执行线程只有一个，Agent Run 串行执行。这是刻意的：并发执行会改变 `WORKER_MAX_TASKS`、心跳与租约的语义，CLI 本身也吃资源。消息再多也只是合并唤醒，不会并行开跑；要横向扩容请加 Worker 实例 |
| **纯消息模式的唤醒窗口** | `WORKER_AUTOSTART=false` 时没有轮询兜底：ACK 之后、执行之前进程被强杀，这次唤醒不会重放（任务仍是 QUEUED，但没人触发）。生产部署保持 `WORKER_AUTOSTART=true` 即可消除该窗口 |

## 12. 本地验证怎么跑

```bash
# 当前可跑的端到端回归（真实 MySQL + 真实 RabbitMQ）
bash tools/demo-task-003.sh

# tools/demo-task-013.sh 已退役：它演示的是 V1 的三档退避拓扑与 Inbox 去重，
# 那两套机制在 V2 Step 3 / Step 4 被整体移除，脚本已无法运行。
# 它保留在仓库里只为对照历史，不要再照着它排查线上问题。

# 重试拓扑退役工具的自动化测试（真实 broker，含"拒绝删除非空队列"等安全断言）
cd repopilot-worker
WORKER_TEST_RABBIT_HOST=127.0.0.1 WORKER_TEST_RABBIT_USER=repopilot \
WORKER_TEST_RABBIT_PASSWORD=repopilot_dev_pwd pytest tests/test_retire_retry_topology.py -v

# 后端全量（含真实 broker 的 RabbitTopologyIT）
cd ../repopilot-server
export JAVA_HOME=/c/Users/15334/.jdks/ms-21.0.10
REPOPILOT_IT_DB_HOST=127.0.0.1 REPOPILOT_IT_DB_PORT=13306 \
REPOPILOT_IT_DB_NAME=repopilot_it REPOPILOT_IT_DB_USER=repopilot \
REPOPILOT_IT_DB_PASSWORD=repopilot_it_only \
REPOPILOT_IT_RABBIT_HOST=127.0.0.1 REPOPILOT_IT_RABBIT_USER=repopilot \
REPOPILOT_IT_RABBIT_PASSWORD=repopilot_dev_pwd \
REPOPILOT_IT_REDIS_HOST=127.0.0.1 REPOPILOT_IT_REDIS_PORT=16379 \
REPOPILOT_IT_REDIS_PASSWORD=repopilot_dev_pwd \
REPOPILOT_IT_REQUIRE_ALL_UP=true ./mvnw -o verify
```

> 不给 `REPOPILOT_IT_REDIS_*` 时 `RateLimitIT` 会整类 skip（8 条），
> 不给 `REPOPILOT_IT_REQUIRE_ALL_UP=true` 时 `ApiHealthIT` 的 readiness 用例会 skip（1 条）。
> 两者都不报错，只在汇总里安静地少几条——验收时按"0 skip"核对，别按"BUILD SUCCESS"核对。

**注意环境变量前缀不同**：应用读 `MYSQL_*`，集成测试读 `REPOPILOT_IT_DB_*`。
用错前缀会得到 `Communications link failure`——看起来像连不上库，
实际是变量没被读取、退回了默认值 `root@localhost:3306`。
