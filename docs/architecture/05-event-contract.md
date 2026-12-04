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

V1通知注册：run.ready（payload.runId）、evaluation.ready（payload.jobId）、run.finished（payload.runId）、experiment.finished（payload.experimentId）。只携带身份，不在MQ发送prompt、密钥、完整Trace或最终大输出。

交换机 repopilot.events，topic 类型；队列 repopilot.run.ready、repopilot.evaluation.ready、repopilot.experiment.finished，均为 quorum 队列。消息持久化、队列 durable，manual ACK；prefetch 默认与本地并发一致。

**消费与执行分离**：消费回调只做三件短事——Inbox 登记、唤醒计数+置位、ACK；
Agent Run 在 Worker 的独立执行线程里串行跑（`worker-exec`，只有一个）。
ACK 表达"唤醒已被接住"，不表达"任务已执行"；任务由数据库 + claim 租约保证。
因此长任务不会阻塞 AMQP 连接，后续消息与再发布队列照常消费。

### V2 实际拓扑（两层）

TASK-013 曾把重试扩展为四层（重试交换机 + 3 个 TTL 等待队列 + 再发布交换机 +
再发布队列）。V2 把这四层**整体删除**，退回到两层，并把退避交给数据库。

```
发布者 ──► repopilot.events（业务交换机，topic）
              │  binding: run.ready / run.finished / evaluation.ready / experiment.finished
              ▼
          业务队列（quorum, durable, DLX→repopilot.events.dlx）
              │  消费成功          → basic_ack
              │  可重试失败        → basic_ack（退避交给数据库 next_retry_at）
              │  不可重试失败      → basic_reject(requeue=false)
              ▼
          repopilot.events.dlx ──► repopilot.events.dlq（quorum, durable）
```

**为什么删掉 broker 侧退避**

1. **两套退避时钟会打架**：任务的重试权威在数据库
   （`evaluation_runs.next_retry_at` / `evaluation_jobs.next_retry_at`），
   broker 里再有一套 TTL 队列，运维想回答"这条任务下次什么时候重试"
   得同时看两个互相独立的时间。
2. **队列 TTL 无法按失败原因区分**：进同一档的消息等一样久；
   数据库字段可以按错误码算出不同的退避时长。
3. **消息本来就不需要保住**：它是"该干活了"的唤醒信号，任务在数据库里。
   丢一条只是慢一个扫描周期——`WorkService.maintain()` 会把退避到点或
   长时间无进展的记录重新发成 `*_ready`。
4. **少一处必须正确的失败路径**：V1 的"发布成功但 ACK 前崩溃"只有靠
   confirm 才能兜住，而 confirm 通道又会让未决 confirm 串到下一条消息。

**可重试失败为什么是 ACK 而不是 nack/reject**：`basic_nack(requeue=true)`
会把消息立刻放回队首，后端持续不可用时形成热循环，一条消息能占住整个消费者；
`basic_reject(requeue=false)` 会把一次短暂抖动变成需要人工介入的死信。
ACK 之后消息离开队列，任务由数据库的 `next_retry_at` 与后端巡逻兜底。
代价必须可见：这类 ACK 计入消费者的 `deferred`（`acked` 的子集）并写进 `errors`。

**DLQ 为什么必须保留**：契约错误（非法 JSON、缺字段、未知版本）重投一万次
结果一样。这类消息要留证据让人来看，静默 ACK 掉等于让排障失去唯一现场。

**消息头**：`x-last-error`、`x-first-failed-at`（消费者可选的诊断头，用于 DLQ 摘要）。
`x-retry-tier` 与 `x-original-routing-key` 随退避拓扑一起退役，V2 不再产生；
DLQ 摘要仍会读取 `x-retry-tier`，因为队列里可能还躺着 V1 时期的旧消息。

**Publisher Confirm 必须检查返回值**：`waitForConfirms` 出现 NACK 时返回 `false` 而非抛异常。忽略返回值等于把 broker 的明确拒绝当成发布成功，Outbox 于是标 PUBLISHED，这条消息永远不再重发。

**队列参数是声明期契约**：`x-message-ttl`、`x-dead-letter-*`、`x-queue-type` 都不能事后修改。与既有队列参数不一致会 `PRECONDITION_FAILED` 并**关掉整个 channel**。另外，用带不同参数的 `queue_declare` 作用在已存在队列上会让 broker **按新参数重建该队列**（原参数全部丢失）——这意味着"探测性 declare"是破坏性操作，只能用 `passive=True`。详见事实记录第 14 条。

**死信查询与受控重放**：`GET /internal/v1/messaging/dead-letters?limit=N` 查询（不消费、不改变队列），`POST /internal/v1/messaging/dead-letters/replay` 受控重放。**刻意不提供全量重放**：`eventIds` 为空直接返回 400。重放保留原 eventId，继续走 `claim-one` 的条件更新与业务幂等——重放同一条消息，第二次抢占影响 0 行返回 409，副作用不会发生第二次。

**重试拓扑退役**：V1 的交换机与等待队列在代码删除后仍留在 broker 上。清理走 `tools/retire_retry_topology.py`，强制 drain → verify → purge 三阶段，**先保全再清理**：drain 阶段从信封的 `eventType` 恢复 routing key 投回业务交换机，无法判定目标队列的消息**不猜**、原样放回并中止；purge 前重新检查深度，对仍有消息的队列拒绝删除。运维侧的回滚/清理步骤见 `deploy/RUNBOOK-retire-retry-topology.md`。

**消费统计上报（TASK-013-E）**：`POST /internal/v1/messaging/consumer-stats` 接收消费者上报的消费结果增量（acked / failed / deadLettered / duplicates / deferred / rejectFailed / held），后端累加为 Micrometer 计数。

为什么需要这个端点：一条被 reject 进死信的消息，在 `outbox_events` 里仍然是 `PUBLISHED`（发布确实成功了），在 `inbox_events` 里也可能没有记录（它根本没走到登记那一步）。**消费结局的真值只在消费者进程里**，后端数据库无法回答"这一小时消费了多少、失败了多少、进了多少死信"。

上报的是**增量**不是累计值：累计值在消费者进程重启后会归零，后端累加就会让计数倒退。一个会倒退的计数器比没有计数器更危险，因为它看起来是对的。上报失败会被消费者吞掉（观测手段坏了不该让业务跟着坏），未上报的增量在下一轮重报。

消费者侧的不变量是 `delivered == acked + dead_lettered + reject_failed + held`。`deferred` 是 `acked` 的子集（可重试失败但已 ACK 的条数），**不参与**等式——单列出来是为了让"ACK 了但没干活"在观测上可见；`held` 则相反，它参与等式：背压时消息被**故意留在 unacked**，那是另一种结局，不是 ACK 的变体，漏计它会让"已处理"对不上"投递了几条"，看起来像还有消息卡在队列里。

**可观测性分工**：发布侧指标由后端自发（`repopilot.outbox.*`），消费侧计数由消费者上报（`repopilot.consumer.*`），链路级状态（积压、延迟、租约超时、DLQ 深度）由后端从数据库与 broker 探测（`repopilot.consumer.backlog.*`、`*.delivery.latency.*`、`*.lease.expired`、`*.dlq.depth`）。完整清单见 `docs/modules/messaging-reliability.md` §3。

Java发布、Python消费用于唤醒领取；服务内部事件聚合可以在事务后调用同一个调度器。事件通知无法取代数据库状态检查。消息重复是正常边界，不宣称恰好一次。

## 幂等与脱敏

Java计算eventHash，忽略接收时间和数据库ID，保留业务字段；相同eventId同hash返回DUPLICATE，相同eventId异hash返回409并整批回滚。artifactId必须归属同Run。sourceEventId只做关联，不替代eventId全局唯一约束。

认证头、Cookie、API key、secret字段在采集端删去，服务端再次按规则校验与脱敏。模型输出与日志作为不可信数据存储，前端只做转义展示，不能直接渲染为可执行HTML。
