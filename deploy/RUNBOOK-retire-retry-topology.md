# Runbook：退役 V1 重试拓扑

> 适用版本：RepoPilot V3（一题一任务 + 原生 3 档延迟重试）。
> 目标读者：执行发布与排障的运维 / 后端。
> 前置阅读：`docs/architecture/05-event-contract.md` 的「V3 实际拓扑」。

## 1. 这次变更改了什么

V1 在 broker 侧维护了一套四层退避拓扑（重试交换机 + 3 个 TTL 等待队列 +
再发布交换机 + 再发布队列）。V2 把它整段删掉，退避改由数据库
`evaluation_runs.next_retry_at` 表达。**V3 又把其中唯一有价值的一层装回来了**：
队列级 TTL + 死信回流，没有 republish 二传手。

于是**有两组长得很像的等待队列**，这是本 runbook 最需要小心的地方：

| 队列名 | 谁在用 | 处置 |
|---|---|---|
| `repopilot.retry.wait.t1` / `t2` / `t3` | V1，已无代码 | **清理** |
| `repopilot.retry.wait.5s` / `30s` / `120s` | **V3，在用** | **绝对不要动** |

删错一组的后果不是"少一个队列"，而是**所有失败任务的重试永久失效**，
而且 `--phase purge` 的退出码仍然是 0。

| 类型 | 名字 | 处置 |
|---|---|---|
| 交换机 | `repopilot.events.retry.v2` | 清理 |
| 交换机 | `repopilot.events.republish` | 清理 |
| 交换机 | `repopilot.events.retry` | 清理（更早的 headers 版本） |
| 队列 | `repopilot.retry.wait.t1` / `t2` / `t3` | 清理（**V1 命名，带 t 前缀**） |
| 队列 | `repopilot.retry.republish` | 清理 |
| 交换机 | `repopilot.events` | **保留**（业务交换机，topic） |
| 交换机 | `repopilot.events.dlx` | **保留** |
| 队列 | `repopilot.tasks` | **保留**（V3 主任务队列，绑 `task.ready`） |
| 队列 | `repopilot.experiment.finished` | **保留** |
| 队列 | `repopilot.retry.wait.5s` / `30s` / `120s` | **保留**（V3 延迟档位） |
| 队列 | `repopilot.events.dlq` | **保留** |

### 1.1 V2 遗留的两个空队列

V2 的 `repopilot.run.ready` 与 `repopilot.evaluation.ready` 在 V3 已被
`repopilot.tasks` 取代，代码不再向它们投递，**但它们仍可能留在 broker 上**。

退役工具刻意**不**处理这两个：`repopilot.evaluation.ready` 里可能还躺着
V1/V2 时期的 `evaluation.ready` 消息，而该事件类型随评测 Job 模型一起删除，
重投出去只会变成死信——工具无法在不丢消息的前提下处理它，只能交人工判断。
处理步骤见 §4.2。

## 2. 上线顺序（不要颠倒）

```
① 发布 V3 后端（声明器声明 V3 拓扑：main queue + 3 档 TTL；不创建 retry.v2）
        ↓
② 发布 V3 Worker（消费 repopilot.tasks，失败时把持久化消息投到 retry.<档位>）
        ↓
③ 观察 30 分钟：确认 retry.wait.t* 深度不再增长、retry.wait.5s 开始有入队
        ↓
④ 执行退役工具的 drain → verify → purge
```

**为什么必须先发代码再清拓扑**：如果先删交换机、旧 Worker 还在跑，
它尝试发布到已被删除的重试交换机会拿到 `NOT_FOUND`。
旧 Worker 的 `_publish_to_retry` 走 confirm + mandatory，
失败会退回死信路径——消息不会丢，但会**全部进 DLQ**，
于是清理拓扑变成一次人为制造的死信风暴。

**第 ③ 步的两个信号要一起看**：只看"`retry.wait.t*` 不再增长"是不够的，
那只说明旧 Worker 下线了。还要看到 `retry.wait.5s` 开始有入队，
才说明 V3 的延迟重试链路真的在工作——否则清理完 V1 残留，
系统会进入"失败任务只有数据库兜底、没有任何快路径"的静默降级状态。

## 3. 退役操作

工具：`tools/retire_retry_topology.py`。全部操作在真实 broker 上，
强制三阶段，任何一步失败都不删任何东西。
工具在导入时会校验"待删除名单 ∩ 保留名单 = ∅"，交集非空直接报错退出——
这是为了防止上面 §1 那个删错一组的场景。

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

* 逐条 `basic_get`，从信封的 `eventType` 恢复**投递键**，
  重新发布到 `repopilot.events`，**confirm 成功后才 ACK**。
* **V3 起事件名与投递键不是一回事**：信封里写 `run.ready`，
  投出去必须用 `task.ready`。工具内部走一张映射表
  （`EVENT_ROUTES`）；原样把 `run.ready` 投出去会匹配不到任何绑定、
  被 broker 退回，表现为"消息救回来了却一直失败"。
* 发布失败 → `nack(requeue=True)` 放回，阶段失败退出，**不删任何实体**。
* **解不出 `eventType` 的消息不猜**：原样放回并中止。
  猜一个投递键会把消息投给错误的队列——消息不丢，
  但被错误的消费者处理，而且从日志上看不出来。
  这类消息需要人工判断（用 `--verify-only` 能看出它卡在哪个队列）。
* `evaluation.ready` 是**已知的"无处可投"类型**：该事件类型在 V3 已删除，
  工具会明确报出这一点（而不是含混地说"未知 eventType"）。
  这类消息只能人工处置，见 §4.2。
* wait 队列带 `x-message-ttl`，drain 期间会持续有消息 TTL 到期流向
  republish 队列，所以工具会自动多轮排空（上限 10 轮）。

投回的消息会像新事件一样被处理。去重靠 `claim-one` 的条件更新
（同一个 Run 只能被占一次），所以重投不会产生重复副作用——
这也是为什么可以安全地重投而不是"重放"。

### 3.3 verify：确认排空

```bash
python tools/retire_retry_topology.py --phase verify
```

必须看到所有待退役队列「已不存在」或「深度 0」，
且保留拓扑全部在场（含 3 个 V3 档位队列）。
**verify 未通过不要执行 purge。**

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

### 4.1 清理 V1 实体

```bash
# 看深度：任何不是 0 的都先停下
rabbitmqctl list_queues name messages | grep -E 'retry\.wait\.t|retry\.republish'

# 删队列（queue_delete 会自动解除 binding）
rabbitmqctl delete_queue repopilot.retry.wait.t1
rabbitmqctl delete_queue repopilot.retry.wait.t2
rabbitmqctl delete_queue repopilot.retry.wait.t3
rabbitmqctl delete_queue repopilot.retry.republish

# 删交换机（队列删完再删，否则交换机上还挂着 binding）
rabbitmqctl delete_exchange repopilot.events.republish
rabbitmqctl delete_exchange repopilot.events.retry.v2
rabbitmqctl delete_exchange repopilot.events.retry
```

### 4.2 清理 V2 遗留的空队列

**顺序不能反：先确认深度为 0，再删。** 带消息的队列删掉就是静默丢消息。

```bash
# 1. 看深度
rabbitmqctl list_queues name messages | grep -E 'repopilot\.(run\.ready|evaluation\.ready)'

# 2a. 两个都是 0 → 直接删
rabbitmqctl delete_queue repopilot.run.ready
rabbitmqctl delete_queue repopilot.evaluation.ready
```

若 `repopilot.run.ready` 非空：先把里面的消息逐条导出，
确认它们对应的 Run 都已是终态（`evaluation_runs.status` 不再需要唤醒），
再删队列。这些消息的 `eventType` 是 `run.ready`，理论上可以被
V3 主队列消费，但**不建议手工重投**——队列里积压到退役阶段还没被消费，
说明这些 Run 早就被数据库兜底处理过了，重投只会得到一串 409。

若 `repopilot.evaluation.ready` 非空：这些是 V1/V2 的评测 Job 消息，
对应的 `evaluation_jobs` 表已被 V10 迁移删除，**没有任何代码能处理它们**。
正确做法是导出留档（`rabbitmqadmin get queue=... requeue=false`），
确认业务上不需要之后删队列。**不要**把它们重投到 `repopilot.events`：
那里没有绑定 `evaluation.ready`，消息会经 mandatory 退回，
而如果有人在 `repopilot.events` 上加了通配符绑定，它们会被投进主任务队列，
被当作 `run.ready` 去 `claim-one` —— 又一个"消息不丢但处理错"的陷阱。

### 4.3 验收：V3 拓扑应当只剩这些

```bash
rabbitmqctl list_exchanges name type | grep repopilot
rabbitmqctl list_queues name messages | grep repopilot
```

期望结果：

```
# 交换机
repopilot.events        topic
repopilot.events.dlx    topic
# 队列
repopilot.events.dlq
repopilot.experiment.finished
repopilot.retry.wait.5s
repopilot.retry.wait.30s
repopilot.retry.wait.120s
repopilot.tasks
```

## 5. 回滚

**代码回滚不需要动 broker**：V1 代码启动时会用
`queueDeclare` / `exchangeDeclare` 幂等地把四层拓扑重新创建出来。
`RabbitTopologyDeclarer.declare()` 对"参数不符"还会先删后建。

**拓扑回滚单独做**（例如只回滚拓扑、不回滚代码——没有意义，但记录在此）：

```bash
python tools/task013_broker.py declare-topology   # 声明 V3 语义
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
| drain 中止，提示 `evaluation.ready` 无处投递 | V1/V2 的评测 Job 消息，事件类型已删除 | 按 §4.2 导出留档后删队列 |
| drain 后消息没进 `repopilot.tasks`，工具却报成功 | broker 上有 `run.ready` 的通配符绑定把消息接走了 | 查 `rabbitmqctl list_bindings`，删掉多余绑定后重跑 |
| verify 失败：某队列深度不为 0 | wait 队列的 TTL 还在把消息送进 republish，drain 轮次不够（上限 10） | 等 TTL 全部到期（最长 120 秒）后重跑 drain |
| purge 被拒：队列有消息 | drain 之后又有消息进来（旧 Worker 还在跑） | 先确认旧实例已下线，再 drain 一次 |
| purge 之后所有失败任务都不再重试 | **误删了 `repopilot.retry.wait.5s/30s/120s`** | 重启后端让声明器重建队列；再查手上那份 `RETIRED_QUEUES` 是不是混进了 V3 名字 |
| 保留队列「不存在」 | 拓扑没声明上（后端未启动或声明失败） | 重启后端看日志里的「RabbitMQ 拓扑声明完成」 |
| 退役后仍有消息进 DLQ | 契约错误（非法 JSON、未知版本），与拓扑无关 | 走 `GET /internal/v1/messaging/dead-letters` 排查 |

## 7. 验证清单

- [ ] `--verify-only` 里保留实体齐全（含 3 个 `retry.wait.*s`）
- [ ] `--phase drain` 退出码 0，且没有「无法判定」消息
- [ ] `--phase verify` 退出码 0
- [ ] `--phase purge` 退出码 0
- [ ] `rabbitmqctl list_exchanges | grep repopilot` 只剩 2 个
- [ ] `rabbitmqctl list_queues | grep repopilot` 只剩 6 个（§4.3 那张表）
- [ ] `repopilot.retry.wait.t*` 与 `repopilot.retry.republish` 已消失
- [ ] `repopilot.retry.wait.5s/30s/120s` **仍在**，且 `x-message-ttl` 是 5000/30000/120000
- [ ] 后端重启日志出现「RabbitMQ 拓扑声明完成」且不含 `retry.v2`
- [ ] 新建一条 Run，事件进 `repopilot.tasks` 并被消费
- [ ] 故意让一条 Run 失败，确认它进了 `repopilot.retry.wait.5s` 并在 5 秒后回到 `repopilot.tasks`
