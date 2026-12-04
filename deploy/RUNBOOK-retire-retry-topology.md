# Runbook：退役 V1 重试拓扑

> 适用版本：RepoPilot V2（两层拓扑）。
> 目标读者：执行发布与排障的运维 / 后端。
> 前置阅读：`docs/architecture/05-event-contract.md` 的「V2 实际拓扑（两层）」。

## 1. 这次变更改了什么

V2 删除了 broker 侧的整套退避重试拓扑，退避改由数据库
`evaluation_runs.next_retry_at` / `evaluation_jobs.next_retry_at` 表达。

**代码删除后，broker 上这些实体仍然存在**——声明器故意不自动删除它们
（自动删除会连带丢掉队列里尚未处理的消息）。需要人工按本 runbook 清理。

| 类型 | 名字 | 处置 |
|---|---|---|
| 交换机 | `repopilot.events.retry.v2` | 清理 |
| 交换机 | `repopilot.events.republish` | 清理 |
| 交换机 | `repopilot.events.retry` | 清理（更早的 headers 版本） |
| 队列 | `repopilot.retry.wait.t1` / `t2` / `t3` | 清理 |
| 队列 | `repopilot.retry.republish` | 清理 |
| 交换机 | `repopilot.events` | **保留**（业务交换机，topic） |
| 交换机 | `repopilot.events.dlx` | **保留** |
| 队列 | `repopilot.run.ready` / `repopilot.evaluation.ready` / `repopilot.experiment.finished` | **保留** |
| 队列 | `repopilot.events.dlq` | **保留** |

## 2. 上线顺序（不要颠倒）

```
① 发布 V2 后端（声明器只声明两层拓扑，不再创建 retry.*）
        ↓
② 发布 V2 Worker（不再往 retry 交换机发布，失败只 ACK 或进 DLQ）
        ↓
③ 观察 30 分钟：确认 retry.wait.t* 深度不再增长
        ↓
④ 执行退役工具的 drain → verify → purge
```

**为什么必须先发代码再清拓扑**：如果先删交换机、旧 Worker 还在跑，
它尝试发布到已被删除的重试交换机会拿到 `NOT_FOUND`。
旧 Worker 的 `_publish_to_retry` 走 confirm + mandatory，
失败会退回死信路径——消息不会丢，但会**全部进 DLQ**，
于是清理拓扑变成一次人为制造的死信风暴。

## 3. 退役操作

工具：`tools/retire_retry_topology.py`。全部操作在真实 broker 上，
强制三阶段，任何一步失败都不删任何东西。

### 3.1 先看现状（只读，随时可跑）

```bash
export RABBIT_HOST=... RABBIT_PORT=5672 RABBIT_USER=... RABBIT_PASSWORD=...
export RABBIT_VHOST=/            # 生产通常不是默认 vhost，一定要设

python tools/retire_retry_topology.py --verify-only
```

输出会分两段：「待退役实体」与「保留实体」。
**保留实体缺失要立刻停下**——那说明拓扑没声明上，
和退役无关，先修拓扑。

### 3.2 drain：把残留消息投回业务交换机

```bash
python tools/retire_retry_topology.py --phase drain
```

行为：

* 逐条 `basic_get`，从信封的 `eventType` 恢复业务 routing key，
  重新发布到 `repopilot.events`，**confirm 成功后才 ACK**。
* 发布失败 → `nack(requeue=True)` 放回，阶段失败退出，**不删任何实体**。
* **解不出 `eventType` 的消息不猜**：原样放回并中止。
  猜一个 routing key 会把评测消息投进执行队列——消息不丢，
  但被错误的消费者处理，而且从日志上看不出来。
  这类消息需要人工判断（用 `--verify-only` 能看出它卡在哪个队列）。
* wait 队列带 `x-message-ttl`，drain 期间会持续有消息 TTL 到期流向
  republish 队列，所以工具会自动多轮排空（上限 10 轮）。

投回的消息会像新事件一样被处理。Inbox 的
`(consumer_name, event_id)` 唯一键保证不会重复产生副作用——
这也是为什么可以安全地重投而不是"重放"。

### 3.3 verify：确认排空

```bash
python tools/retire_retry_topology.py --phase verify
```

必须看到所有待退役队列「已不存在」或「深度 0」，
且保留拓扑全部在场。**verify 未通过不要执行 purge。**

### 3.4 purge：删除残留实体

```bash
python tools/retire_retry_topology.py --phase purge
```

purge 前会**重新检查深度**，不信任"上次 verify 通过"——
两次执行之间可能有新消息进来（例如旧实例还在跑）。有消息就拒删。

一步到位（仅在已确认无积压时用）：

```bash
python tools/retire_retry_topology.py --phase all --yes
```

## 4. 手工兜底：`rabbitmqctl`

工具不可用（例如容器里没有 Python 或 pika）时的等价命令。
**先确认深度为 0 再删**：

```bash
# 看深度：任何不是 0 的都先停下
rabbitmqctl list_queues name messages | grep -E 'retry\.(wait|republish)'

# 删队列（queue_delete 会自动解除 binding）
rabbitmqctl delete_queue repopilot.retry.wait.t1
rabbitmqctl delete_queue repopilot.retry.wait.t2
rabbitmqctl delete_queue repopilot.retry.wait.t3
rabbitmqctl delete_queue repopilot.retry.republish

# 删交换机（队列删完再删，否则交换机上还挂着 binding）
rabbitmqctl delete_exchange repopilot.events.republish
rabbitmqctl delete_exchange repopilot.events.retry.v2
rabbitmqctl delete_exchange repopilot.events.retry

# 验收：只应剩两层拓扑
rabbitmqctl list_exchanges name type | grep repopilot
rabbitmqctl list_queues name messages | grep repopilot
```

期望结果：

```
# 交换机
repopilot.events        topic
repopilot.events.dlx    topic
# 队列
repopilot.evaluation.ready
repopilot.events.dlq
repopilot.experiment.finished
repopilot.run.ready
```

## 5. 回滚

**代码回滚不需要动 broker**：V1 代码启动时会用
`queueDeclare` / `exchangeDeclare` 幂等地把四层拓扑重新创建出来。
`RabbitTopologyDeclarer.declare()` 对"参数不符"还会先删后建。

**拓扑回滚单独做**（例如只回滚拓扑、不回滚代码——没有意义，但记录在此）：

```bash
python tools/task013_broker.py declare-topology   # 只会声明两层，V2 语义
```

要回到 V1 的四层拓扑，必须把代码里 `RabbitTopologyDeclarer` 的
retry 声明段恢复（见 git 历史），或手工执行
`docs/reviews/task-013-delivery.md` 里记录的声明参数。
**不要**手工声明 —— `x-message-ttl` 是声明期参数，
写错一个数字就会让后端启动时 `PRECONDITION_FAILED` 并关掉 channel。

## 6. 排障对照表

| 现象 | 可能原因 | 处置 |
|---|---|---|
| drain 中止，提示「无法判定目标队列」 | 消息体不是合法 JSON / 缺 `eventType` | 用 `--verify-only` 定位队列，人工取出该条后重跑 |
| verify 失败：某队列深度不为 0 | wait 队列的 TTL 还在把消息送进 republish，drain 轮次不够（上限 10） | 等 TTL 全部到期（最长 120 秒）后重跑 drain |
| purge 被拒：队列有消息 | drain 之后又有消息进来（旧 Worker 还在跑） | 先确认旧实例已下线，再 drain 一次 |
| 保留队列「不存在」 | 拓扑没声明上（后端未启动或声明失败） | 重启后端看日志里的「RabbitMQ 拓扑声明完成」 |
| 退役后仍有消息进 DLQ | 契约错误（非法 JSON、未知版本），与拓扑无关 | 走 `GET /internal/v1/messaging/dead-letters` 排查 |

## 7. 验证清单

- [ ] `--verify-only` 里保留实体齐全
- [ ] `--phase drain` 退出码 0，且没有「无法判定」消息
- [ ] `--phase verify` 退出码 0
- [ ] `--phase purge` 退出码 0
- [ ] `rabbitmqctl list_exchanges | grep repopilot` 只剩 2 个
- [ ] `rabbitmqctl list_queues | grep repopilot` 只剩 4 个
- [ ] 后端重启日志出现「RabbitMQ 拓扑声明完成」且不含 `retry`
- [ ] 新建一条 Run，事件进 `repopilot.run.ready` 并被消费
