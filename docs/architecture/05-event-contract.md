# 事件与消息契约

## 两类eventId

TraceEvent描述Agent执行内部动作；Outbox消息描述业务资源可领取或已完成。二者分别生成ULID，不能把同一个运行中所有动作都复用Run ID作为eventId。

`trace-event.schema.json`定义规范化轨迹；`event-envelope.schema.json`定义MQ信封。所有生产者遵守schemaVersion=1。未知版本返回400/隔离，不尝试猜测字段。新增可选字段不改变旧语义，破坏性变更升级版本并同时提供迁移策略。

## 轨迹事件

| eventType | payload最低字段 | 用途 |
| --- | --- | --- |
| RUN_STARTED / RUN_COMPLETED | runnerType / taskOutcome | 执行边界，最终状态仍以Run为准 |
| MODEL_REQUEST | model,requestSummary | 记录脱敏模型请求摘要 |
| MODEL_RESPONSE | model,outputSummary,usage? | 响应与用量，可引用Artifact |
| TOOL_STARTED | toolCallId,toolName,argumentsSummary | 工具调用开始 |
| TOOL_COMPLETED | toolCallId,toolName,outcome,durationMs | 工具结束，outcome为SUCCESS/FAILURE |
| OUTPUT_PRODUCED | outputSummary | 最终输出或附件引用 |
| ERROR | errorCode,message | 脱敏异常 |

Schema约束信封，payload按本注册表在服务层二次校验。规范字段完整不代表来源观测完整。sourceEventId为上游标识；eventId是归一化标识，重放稳定。在线Worker在首次生成事件时确定ID，网络重发保持ID和正文；离线先检查来源记录幂等，再生成事件ID，并在同一行事务提交。

traceId为32位小写十六进制非零，spanId/parentSpanId为16位非零，可缺失；来源不符合OTel格式时保存externalTraceRef，规范traceId为null。不要生成伪造OTel Trace ID填补未知上游ID。平台自身HTTP观测Trace与被评测Agent Trace分开关联。

拓扑优先parentSpanId与toolCallId；顺序使用sequenceNo和occurredAt辅助；数据库id只作稳定平局排序。parent不存在显示缺失父节点；重复sequenceNo允许；乱序抵达不能导致状态错误。对于两个都缺失顺序/时间分辨率不足的事件，显示“顺序不确定”。

## 消息信封

字段：eventId,eventType,schemaVersion,occurredAt,aggregateType,aggregateId,correlationId,payload。correlationId使用Experiment ID或Run ID，不能假设它是OTel Trace ID；需要链路传播另用traceparent头。

通知注册（V3）：run.ready（payload.runId）、run.finished（payload.runId）、experiment.finished（payload.experimentId）。只携带身份，不在MQ发送prompt、密钥、完整Trace或最终大输出。V1/V2 的 evaluation.ready（payload.jobId）随评测 Job 模型一起删除——评测已并入 Run。

交换机 repopilot.events，topic 类型；队列 repopilot.tasks（主任务队列，绑 `task.ready`）与 repopilot.experiment.finished，均为 quorum 队列。消息持久化、队列 durable，manual ACK；prefetch 默认与本地并发一致。

**消费与执行分离**：消费回调只做三件短事——Inbox 登记、唤醒计数+置位、ACK；
Agent Run 在 Worker 的独立执行线程里串行跑（`worker-exec`，只有一个）。
ACK 表达"唤醒已被接住"，不表达"任务已执行"；任务由数据库 + claim 租约保证。
因此长任务不会阻塞 AMQP 连接，后续消息与延迟队列照常投递。

### V3 实际拓扑（主队列 + 3 档原生 TTL）

TASK-013 曾把重试扩展为四层（重试交换机 + 3 个 TTL 等待队列 + 再发布交换机 +
再发布队列）。V2 把这四层**整体删除**，退避交给数据库。V3 又把其中唯一有价值的
一层装回来：**队列级 TTL + 死信回流**，删掉 republish 二传手。

```
发布者 ──► repopilot.events（业务交换机，topic）
              │  binding: task.ready / run.finished / experiment.finished
              ▼
      repopilot.tasks（主任务队列，quorum, durable, DLX→repopilot.events.dlx）
              │  抢占成功      → basic_ack
              │  可重试失败    → 投 retry.<档位> 后 ACK 原消息
              │  不可重试失败  → basic_reject(requeue=false)
              ▼
      repopilot.retry.wait.5s / .30s / .120s（quorum, x-message-ttl）
              │  TTL 到期 → x-dead-letter-exchange=repopilot.events
              │             x-dead-letter-routing-key=task.ready
              ▼（broker 自己吐回主队列，无需再发布交换机/队列，也无需消费者转发）
      repopilot.tasks

  主队列 / TTL 队列 / 留档队列 ──reject──► repopilot.events.dlx
                                              └─► repopilot.events.dlq
```

**为什么 V2 删掉的东西 V3 又装回来**：关键在于**谁来等**。V2 的退避靠数据库
`next_retry_at` + 巡逻补发，于是"下次什么时候重试"只有一个答案，但那意味着
**任何一次重试都不少于一个巡逻窗口**，而且巡逻要为每个等待中的任务做一次扫描
加一次发布。V3 把等待放进 3 个固定档位的 TTL 队列之后：等待变成 broker 的事
（零扫描、零额外发布）；档位是队列级参数，不存在队头阻塞；而
"下一次什么时候重试"仍然只有一个权威答案——见下面的保护时限。

V2 那套四层的真正代价不是"用了 TTL"，而是**多一次 broker 转发 + 多一次消费
+ 必须先 confirm 才能 ACK 的脆弱顺序**。V3 保留 TTL，删掉的是那个二传手：
到期直接按写死的 `x-dead-letter-routing-key=task.ready` 回到主队列。

**事件名 ≠ 投递键**（V3 的硬约束）：

| | 事件名 | 投递键 |
|---|---|---|
| 例子 | `run.ready` | `task.ready` |
| 位置 | 信封的 `eventType`，**契约的一部分** | binding 与 `x-dead-letter-routing-key`，**拓扑的一部分** |
| 改它的代价 | 改 schema、改历史数据、改监控口径 | 改 binding |

分开的理由来自 AMQP 本身：TTL 等待队列到期时，`x-dead-letter-routing-key`
只能是**一个写死的字符串**，无法表达"沿用原事件类型"。如果主队列按事件名绑定，
3 个档位就得为每种事件类型各绑一次键。因此只剩一个投递键 `task.ready`，
由 `RabbitTopology.routingKeyFor(eventType)` 这一层显式映射。
**发布器与声明器必须用同一张映射**：不一致的表现是"消息被 broker 退回"，
而发布器把退回当失败（不会静默丢）。

**两套时钟为什么不打架**：数据库的 `next_retry_at` 被明确定义为
"延迟窗口的**保护时限**"，取值 = 档位时长 + 30 秒余量，与 broker 的 TTL 倒计时
刻意排开。职责被划死了：**窗口内归 MQ，窗口外归数据库**。
`RunMaintenanceScheduler` 只在 `next_retry_at` 到期之后才允许补发，
所以它既不会抢在 TTL 前重复投递，也不会在 MQ 丢包后永远不接管。
启动期 `WorkerProperties` 会逐档校验配置时长与 `RabbitTopology.RETRY_TIERS`
一致，不一致直接构造失败——档位配置与拓扑脱节的表现是"重试时间莫名其妙"。

**可重试失败为什么仍然要 ACK 原消息**：`basic_nack(requeue=true)` 会把消息立刻
放回队首，后端持续不可用时形成热循环，一条消息就能占住整个消费者；
`basic_reject(requeue=false)` 会把一次短暂抖动变成需要人工介入的死信。
所以 Worker 把**持久化的新消息**投到 `retry.<档位>`，确认后才 ACK 原消息。
代价必须可见：这类 ACK 计入消费者的 `deferred`（`acked` 的子集）并写进 `errors`。

**Worker 投延迟消息不是必需路径**：数据库已经写下了权威时间点，MQ 只是提前叫醒。
所以投递失败只记日志、不回滚业务状态——"加速器坏了"不该升级成"任务做不了"。
但后端说重试却没给 `retryRoutingKey` 必须留 warning：那是契约漂移。

**DLQ 为什么必须保留**：契约错误（非法 JSON、缺字段、未知版本）重投一万次
结果一样。这类消息要留证据让人来看，静默 ACK 掉等于让排障失去唯一现场。
DLQ 绑定的 key 必须覆盖**全部投递键**（含 `retry.5s/30s/120s`）：AMQP 的 reject
路径无法改写死信 routing key，死信必然沿用原 key 到达 DLX，漏绑的后果是
死信被 DLX 收到却匹配不到队列、然后被 broker 直接丢弃。

**消息头**：`x-last-error`、`x-first-failed-at`（消费者可选的诊断头，用于 DLQ 摘要）。
`x-retry-tier` 在 V3 由 Worker 投延迟队列时写入，TTL 到期回流后被 broker 原样保留
（实测 RabbitMQ 3.13.7 + quorum 队列），于是下一次失败能据此进下一档。
`x-original-routing-key` 随 V1 的再发布拓扑一起退役，V3 不再产生；
DLQ 摘要仍会读取 `x-retry-tier`，因为队列里可能还躺着 V1 时期的旧消息。

**Publisher Confirm 必须检查返回值**：`waitForConfirms` 出现 NACK 时返回 `false` 而非抛异常。忽略返回值等于把 broker 的明确拒绝当成发布成功，Outbox 于是标 PUBLISHED，这条消息永远不再重发。

**队列参数是声明期契约**：`x-message-ttl`、`x-dead-letter-*`、`x-queue-type` 都不能事后修改。与既有队列参数不一致会 `PRECONDITION_FAILED` 并**关掉整个 channel**。另外，用带不同参数的 `queue_declare` 作用在已存在队列上会让 broker **按新参数重建该队列**（原参数全部丢失）——这意味着"探测性 declare"是破坏性操作，只能用 `passive=True`。详见事实记录第 14 条。

**死信查询与受控重放**：`GET /internal/v1/messaging/dead-letters?limit=N` 查询（不消费、不改变队列），`POST /internal/v1/messaging/dead-letters/replay` 受控重放。**刻意不提供全量重放**：`eventIds` 为空直接返回 400。重放保留原 eventId，继续走 `claim-one` 的条件更新与业务幂等——重放同一条消息，第二次抢占影响 0 行返回 409，副作用不会发生第二次。

**重试拓扑退役**：V1 的交换机与等待队列在代码删除后仍留在 broker 上。清理走 `tools/retire_retry_topology.py`，强制 drain → verify → purge 三阶段，**先保全再清理**：drain 阶段从信封的 `eventType` 恢复**投递键**（`run.ready → task.ready`，走同一张映射表）投回业务交换机，无法判定目标队列的消息**不猜**、原样放回并中止；purge 前重新检查深度，对仍有消息的队列拒绝删除。工具的待删名单与保留名单在导入期校验不相交——V3 的 `retry.wait.5s/30s/120s` 与 V1 的 `retry.wait.t1/t2/t3` 只差一个后缀，删错一组会让所有失败任务的重试永久失效。运维侧的回滚/清理步骤见 `deploy/RUNBOOK-retire-retry-topology.md`。

**消费统计上报（TASK-013-E）**：`POST /internal/v1/messaging/consumer-stats` 接收消费者上报的消费结果增量（acked / failed / deadLettered / duplicates / deferred / rejectFailed / held），后端累加为 Micrometer 计数。

为什么需要这个端点：一条被 reject 进死信的消息，在 `outbox_events` 里仍然是 `PUBLISHED`（发布确实成功了），业务表里也可能没有任何痕迹（它根本没走到 `claim-one` 那一步）。**消费结局的真值只在消费者进程里**，后端数据库无法回答"这一小时消费了多少、失败了多少、进了多少死信"。

上报的是**增量**不是累计值：累计值在消费者进程重启后会归零，后端累加就会让计数倒退。一个会倒退的计数器比没有计数器更危险，因为它看起来是对的。上报失败会被消费者吞掉（观测手段坏了不该让业务跟着坏），未上报的增量在下一轮重报。

消费者侧的不变量是 `delivered == acked + dead_lettered + reject_failed + held`。`deferred` 是 `acked` 的子集（可重试失败但已 ACK 的条数），**不参与**等式——单列出来是为了让"ACK 了但没干活"在观测上可见；`held` 则相反，它参与等式：背压时消息被**故意留在 unacked**，那是另一种结局，不是 ACK 的变体，漏计它会让"已处理"对不上"投递了几条"，看起来像还有消息卡在队列里。

**可观测性分工**：发布侧指标由后端自发（`repopilot.outbox.*`），消费侧计数由消费者上报（`repopilot.consumer.*`），链路级状态（积压、延迟、租约超时、DLQ 深度）由后端从数据库与 broker 探测（`repopilot.consumer.backlog.*`、`*.delivery.latency.*`、`*.lease.expired`、`*.dlq.depth`）。完整清单见 `docs/modules/messaging-reliability.md` §3。

Java发布、Python消费用于唤醒领取；服务内部事件聚合可以在事务后调用同一个调度器。事件通知无法取代数据库状态检查。消息重复是正常边界，不宣称恰好一次。

## 幂等与脱敏

Java计算eventHash，忽略接收时间和数据库ID，保留业务字段；相同eventId同hash返回DUPLICATE，相同eventId异hash返回409并整批回滚。artifactId必须归属同Run。sourceEventId只做关联，不替代eventId全局唯一约束。

认证头、Cookie、API key、secret字段在采集端删去，服务端再次按规则校验与脱敏。模型输出与日志作为不可信数据存储，前端只做转义展示，不能直接渲染为可执行HTML。
