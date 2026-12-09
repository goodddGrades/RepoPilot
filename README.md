<div align="center">

# RepoPilot

**面向 Agent 的轨迹管理与离线评测平台**

把散落在日志里的 Agent 执行过程，沉淀成可复现的实验；  
用规则与 LLM Judge 给出可解释的结论；  
再用配对回归与发布门禁回答一个问题——**这次改动，到底变好还是变坏？**

  


![ci](https://github.com/goodddGrades/RepoPilot/actions/workflows/ci.yml/badge.svg?branch=develop)

![Java](https://img.shields.io/badge/Java-21-orange?logo=openjdk\&logoColor=white)

![Spring Boot](https://img.shields.io/badge/Spring%20Boot-3.5.16-6DB33F?logo=springboot\&logoColor=white)

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python\&logoColor=white)

![Vue](https://img.shields.io/badge/Vue-3.5-4FC08D?logo=vuedotjs\&logoColor=white)

![MySQL](https://img.shields.io/badge/MySQL-8.0-4479A1?logo=mysql\&logoColor=white)

![RabbitMQ](https://img.shields.io/badge/RabbitMQ-3.13-FF6600?logo=rabbitmq\&logoColor=white)

![tests](https://img.shields.io/badge/tests-661%20passed-brightgreen)

</div>

![实验报告：门禁结论、版本对比与槽位明细](docs/assets/screenshots/04-report-gate.png)

| 后端                           | Worker                      | 前端       | 质量                      |
| :--------------------------- | :-------------------------- | :------- | :---------------------- |
| 23 张表 · 9 个模块 · 70 个 REST 端点 | 6 种评测算子 · Mock / CLI Runner | 13 个业务页面 | 680 个测试 · CI 5 个 job 全绿 |

---

## 这个项目要解决什么

一个真实场景：客服工单 Agent 从 v1.2 升到 v1.3，prompt 改了三行，工具多了一个参数。

上线前你想知道"它到底变好还是变坏"，于是遇到四个问题：

| 问题             | 常见做法                 | 为什么不够                               |
| -------------- | -------------------- | ----------------------------------- |
| 执行过程只在日志里，无法重放 | 翻 ELK / grep traceId | 日志是给人读的，没有事件序号、没有封口边界，复现不了当时到底发生了什么 |
| 评测口径每个人都不同     | 写零散脚本、Excel 打分       | 阈值、rubric、算子版本没有冻结，两次结论不可比          |
| 人工复核的结论散落在表格里  | 群里对齐、文档记录            | 无法批量回归，也说不清"哪条用例、哪个算子变差"            |
| 没有发布门禁         | 靠感觉放行                | 回归被漏掉时，没有任何机制拦住它                    |

RepoPilot 把这件事做成一条流水线：

```
固定数据集版本 + 冻结评测方案 → 两个 Agent 版本各跑一遍 → 逐 Run 评测
   → 按 (用例, 重复次数) 配对 → 回归 / 改善 / 稳定 / 单侧缺失 → 门禁结论
```

关键不在于"跑了个分"，而在于**每个结论都带分母、带证据、带版本**：  
每一条回归都要能点开对应的 Run；门禁不通过要说清违反了哪条规则；  
覆盖率只有 75% 时，系统会告诉你"证据不足"，而不是悄悄判成通过。

---

## 核心能力

| 能力            | 说明                                                                         |
| ------------- | -------------------------------------------------------------------------- |
| **轨迹管理**      | 事件级采集（`event_id` + 序号 + 时间 + payload），按 Attempt 隔离，完成后封口，支持回放与证据跳转         |
| **在线评测**      | Worker 领取任务执行 Agent（Mock / CLI），执行完自动进入评测                                  |
| **离线评测**      | 导入规范化 JSONL，逐行校验、幂等恢复、缺失槽位单列——**只允许数据入口不同，其余链路完全共用**                       |
| **评测引擎**      | 规则算子、代码测试、LLM Judge 可插拔；`required` / `optional` 语义分明                       |
| **代码修复闭环**    | 检出仓库 → 采集 Agent 的 diff → 防作弊还原测试目录 → 合入隐藏用例 → pytest 判定 PASS/FAIL；自带 8 题轻量题库 |
| **按轮次重评**    | 方案版本在提交时冻结；结论以 `(Run, 方案项, 轮次)` 为键，重评只重新打分、不重跑 Agent，**历史轮次只增不改**，报告可切回旧轮 |
| **人工标注与失败归因** | `PENDING → CLAIMED → SUBMITTED → REVIEWED / RETURNED` 工作流，人工结论独立存储，不覆盖自动结论 |
| **版本回归**      | 同实验内两个 Target 按 `(caseId, repeatIndex)` 配对，输出回归/改善/稳定/单侧缺失/技术失败            |
| **发布门禁**      | 规则随方案版本冻结，结论 `FAIL / INCONCLUSIVE / PASS`，并列出违规 Run 与已满足规则                 |
| **工程可靠性**     | 租约 + fencing、幂等三层、Outbox/Inbox、Redis + Lua 原子限流、可观测指标                      |

---

## 系统架构

```mermaid
flowchart LR
    subgraph Client["接入层"]
        Web["Vue 3 控制台<br/>实验 · 报告 · 标注"]
    end

    subgraph Server["Java 21 · Spring Boot 3.5 · 模块化单体"]
        direction TB
        Rest["REST API<br/>15 个 Controller · 67 个端点"]
        Core["9 个领域模块<br/>experiment · evaluation · trace<br/>annotation · report · dataset"]
        Proto["Worker 协议 /internal/v1<br/>claim · heartbeat · event · complete"]
    end

    subgraph Worker["Python 3.11 · FastAPI Worker"]
        direction TB
        Poll["领取任务<br/>HTTP 轮询 / MQ 唤醒"]
        Run["Runner<br/>Mock · CLI Agent"]
        Eval["Evaluator<br/>规则 · Judge · 测试命令"]
    end

    MySQL[("MySQL 8<br/>23 张表")]
    Redis[("Redis 7<br/>令牌桶")]
    MQ[("RabbitMQ<br/>通知加速")]
    MinIO[("MinIO<br/>Artifact")]

    Web -->|"JSON + Idempotency-Key"| Rest
    Rest --> Core
    Core --> Proto
    Core --> MySQL
    Core --> MinIO
    Core --> MQ
    Proto -->|"租约 · 回执"| Poll
    Poll -->|"事件 · 完成"| Proto
    Poll --> Run
    Run --> Eval
    Rest -.->|"入口限流"| Redis
    Eval -.->|"Judge 限流"| Redis
    MQ -.->|"唤醒"| Poll
```

**三个刻意的取舍**

- **模块化单体，不上微服务。** 9 个模块按 `com.repopilot.modules.*` 分包，只能经由 application 层协作，禁止跨模块读别人的表。当前规模下单进程的事务边界比服务边界更有价值——回归对比要 join、门禁要聚合、一题的执行与评测要在同一事务里收口，拆开只会把一致性变成分布式问题。
- **Java 做状态机和一致性，Python 做执行与评测。** Agent 生态在 Python，而领取/租约/幂等/封口这些"不能错"的部分留在强类型、可穷举测试的一侧。两侧只通过 `docs/contracts/` 里的 OpenAPI 与 JSON Schema 通信。
- **MySQL 作为唯一事实来源，MQ 只是加速器。** 消息丢了不影响正确性：轮询扫描能兜住遗漏。这样 MQ 故障时系统变慢，但不会变错。

**技术栈**

| 层次     | 技术                                                                         |
| ------ | -------------------------------------------------------------------------- |
| 后端     | Java 21 · Spring Boot 3.5.16 · MyBatis · Flyway · Spring AMQP · Micrometer |
| 存储     | MySQL 8.0（业务事实）· Redis 7（限流令牌桶）· MinIO（Artifact）                           |
| Worker | Python 3.11+ · FastAPI · pydantic-settings · pytest                        |
| 前端     | Vue 3.5 · TypeScript · Vite · Element Plus · Pinia                         |
| 基础设施   | Docker Compose（MySQL / RabbitMQ / MinIO / Redis）· GitHub Actions           |

---

## 一次实验的完整链路

```mermaid
flowchart TD
    A["提交实验<br/>固定数据集版本 + 方案版本快照"] --> B["展开 Run 槽位<br/>样本 × Target × repeatCount"]
    B --> C{"接入方式"}
    C -->|在线| D["Worker 领到 Run<br/>跑 Agent + 采集轨迹"]
    C -->|离线| E["导入 JSONL → 逐行校验 → 落库"]
    D --> F["当场按方案项评测<br/>规则 / 测试命令 / LLM Judge"]
    E --> G["只跑方案项<br/>不重跑 Agent"]
    F --> H["一次 complete 交回<br/>输出 + 轨迹清单 + 全部结论"]
    G --> H
    H --> I["同一事务落库<br/>封口 · 结论 · 触发聚合"]
    I --> J["算子结论<br/>PASS · FAIL · INDETERMINATE · NOT_APPLICABLE"]
    J --> K["聚合 Run 与实验的技术状态"]
    J --> L["配对回归<br/>按 用例 × 重复次数 对齐两个 Target"]
    L --> M["发布门禁<br/>FAIL / INCONCLUSIVE / PASS"]
```

注意两个状态是**分开**的：`Experiment.status` 只说明"平台把该跑的跑完了"，  
质量好不好由门禁规则单独判定。截图里那条橙色提示说的就是这件事——  
**实验 COMPLETED 不等于质量通过**。

### Run 状态流转

```mermaid
stateDiagram-v2
    direction LR
    [*] --> PENDING: 生成槽位
    PENDING --> QUEUED: 在线 · 待执行
    PENDING --> EVALUATING: 离线 · 导入即评测
    QUEUED --> RUNNING: Worker 领取（带租约）
    RUNNING --> COMPLETED: 一次 complete 落库（封口 + 结论）
    EVALUATING --> COMPLETED: 纯评测任务落库
    RUNNING --> FAILED: 技术失败（含纯评测失败）
    RUNNING --> TIMED_OUT: 硬截止
    PENDING --> CANCELLED
    QUEUED --> CANCELLED
    RUNNING --> CANCELLED
    EVALUATING --> CANCELLED
    COMPLETED --> [*]
    FAILED --> [*]
    TIMED_OUT --> [*]
    CANCELLED --> [*]
```

状态机本身是**纯规则**（不查库、不依赖 Spring），可以穷举测试；  
真正的并发安全不靠它，而靠数据库条件更新与租约校验。

---

## 设计深潜：为什么这么做

### 1. 轨迹不是日志：事件、封口与完整性

日志用于"人去看"，轨迹用于"机器去评"。所以每条事件都必须是可去重、可排序、可回溯的：

| 字段            | 为什么必须有                    |
| ------------- | ------------------------- |
| `event_id`    | 全局唯一，重复上传直接忽略——这是幂等的支点    |
| `sequence_no` | Worker 侧单调递增，乱序到达也能还原因果顺序 |
| `occurred_at` | 毫秒精度 UTC，且与事件哈希口径一致       |
| `payload`     | 结构化 JSON，供算子按路径取值         |

**封口（seal）** 是这套设计的关键：Worker 在上传完全部事件、拿到逐项确认之后才调用 `/complete`；  
完成事务写入 `completion_hash` 后，**不再接受任何新的业务事件**。  
于是"评测输入"是确定的——不会出现"报告生成完之后又补进来一条工具调用"这种事。

迟到事件不会被静默丢弃：重复的 `event_id` 走重放，新的迟到事件被拒绝并计数。  
当轨迹只有事件清单、没有完整工具观测时，系统会标注 `EVENT_MANIFEST_ONLY`，  
依赖工具证据的算子返回**不适用**而不是"通过"——截图中那条橙色提示就是这个语义。

### 2. 异步执行：短事务 + 租约 + fencing

Agent 一次执行可能几分钟，不可能用 HTTP 请求撑着，也不能持有数据库行锁等模型返回。

```mermaid
sequenceDiagram
    autonumber
    participant W as Worker
    participant A as Java API
    participant DB as MySQL

    W->>A: POST /internal/v1/runs/claim
    A->>DB: 短事务：校验状态、重试预算、实验未取消
    A->>DB: 创建 Attempt（attempt_no + 1，存 token 摘要，租约 60s）
    A-->>W: attemptId / leaseToken / deadlineAt
    Note over W: 事务已提交，执行发生在锁外
    W->>A: POST /events（逐条 eventId + sequenceNo）
    A->>DB: 唯一约束去重后追加
    W->>A: POST /complete（输出 + 轨迹清单 + 全部方案项结论）
    A->>DB: 校验 token 摘要 + 租约未过期 + active_attempt_id 匹配
    alt 校验通过
        A->>DB: 同一事务：写 completion_hash、封口、落结论、触发聚合
        A-->>W: 200 已收口
    else 租约已被回收
        A-->>W: 409 STALE_ATTEMPT（迟到回调不复活旧 Attempt）
    end
```

三个细节值得单独说：

- **校验用三个条件，不是一个。** 只比对 token 不够——回收器可能已经把 Run 交给新 Worker，  
  所以还要 `active_attempt_id` 匹配、租约未过期。少任何一条，旧执行者都能覆盖新结果。
- **Worker 的本机时钟不作数。** 有效期一律以数据库 UTC 为准，避免时钟漂移制造"合法的迟到"。
- **续租不能延长硬截止。** 心跳延长的是租约，`deadline_at` 是天花板；否则一个卡死的 Agent 可以永远续命。

### 3. 幂等：把"至少一次"收敛成"效果恰好一次"

系统不承诺外部调用只发生一次（做不到），但承诺**状态只前进一次**。三层机制各管一段：

| 层级  | 机制                       | 覆盖的故障                    |
| --- | ------------------------ | ------------------------ |
| 请求级 | `Idempotency-Key` + 请求摘要 | 客户端超时重发、网关重试；同键异正文返回 409 |
| 事件级 | `event_id` 唯一约束          | 网络抖动导致的事件重复上传            |
| 完成级 | `completion_hash`        | 完成回调重放；同摘要返回原回执，异摘要拒绝    |

配合"不确定重试"的记账方式：连接断了但上游可能已经接受时，记录重复调用风险并把**所有尝试的成本**计入，  
而不是假装只调用了一次。

### 4. 并发控制：把锁的范围压到最小

压测暴露了两个真实并发缺陷，都不是靠"加重试"解决的：

**缺陷一：事件写入的间隙锁死锁。** 原实现先 `SELECT ... WHERE event_id IN (...) FOR UPDATE` 再插入。  
REPEATABLE READ 下，对**尚不存在**的行加的是间隙锁，而 `event_id` 是单调递增的 ULID——  
并发 Worker 的 ID 在唯一索引上必然相邻，间隙互相重叠，形成稳定复现的死锁。  
修法是**去掉 `FOR UPDATE`**，改由唯一约束 `uk_trace_events_event_id` 承担幂等：  
查不到就插、插不上就回查内容是否一致。幂等的真正保证是约束，不是那把读锁。

**缺陷二：批次行的热点锁。** 批次状态更新原本排在 Job 批量插入之后，导致批次行锁被持有到事务结束；  
而初始批次是所有 Run 封口都要碰的唯一热点行，8 个 Worker 并发时全部排在它上面。  
修法是**在同一事务内把 `markRunning` 前移**：原子性不变（要么全成功要么全回滚），  
但热点行的锁持有时间从"整批插入"缩短到"一条 UPDATE"。

> V3 合二为一之后，"批次行"整个不存在了——一题一任务，没有批次要更新。
> 同一类问题最终是**删掉结构**解决的，而不是把锁缩短：删掉的复杂度不会再回来。

| 指标（8 并发 × 60 Run × 40 事件）  | 修复前              | 修复后                            |
| -------------------------- | ---------------- | ------------------------------ |
| 事件上传 500 错误                | 每次必现             | **0**                          |
| InnoDB `lock_deadlocks` 增量 | 每轮必现             | **0**（16 并发 × 120 Run：95 → 95） |
| `run.execute` P50 / P95    | 193.8 / 381.4 ms | **119.4 / 177.7 ms**           |

死锁在并发数据库里是正常现象，应用必须能恢复，所以仍有 `DeadlockRetry`（指数退避 + 抖动，接入四条写路径）。  
但它的判定很窄：只认死锁与锁等待类异常，  
**唯一键冲突、连接故障、业务异常一律不重试**——把 bug 包进重试里，只会让它变成"偶发问题"。

### 5. 消息：Outbox + 按 ID 原子抢占，MQ 只是加速器

- 业务状态变更与 Outbox 记录**同一事务**写入，发布器用短事务**批量**领取（`SKIP LOCKED`
  一次领出最多 100 条，共用租约与 claimToken）+ publisher confirms，确认成功且未被退回才标记 `PUBLISHED`。
  发布器内部是单长连接 + 单 confirm 通道（懒创建、断线重建），不再每条消息建一个 channel。
- 消费者**不写任何去重表**。它把消息里的 `(kind, id)` 解析出来，交给执行线程去打
  `POST /internal/v1/work/claim-one`：一条带全部条件的 UPDATE
  （状态、退避到点、无活跃租约、重试预算、能力匹配）决定谁赢，**影响行数 1 是赢家、0 是输家**。
  抢到返回 200，抢不到统一 409 `NOT_CLAIMABLE`。
- **去重位置从"消息入口"挪到"副作用入口"**，这是这一版最重要的改动。
  V1 靠 `inbox(consumer_name, event_id)` 唯一键在消息入口挡重复；但"消息见过"只是
  "副作用没发生"的代理指标，而真正的副作用入口是抢占。挪过去之后，一张表、每条消息一次
  HTTP 往返、以及"登记失败就让唤醒变成待重试"的耦合都消失了。
- 消费失败只在两种结局之间选：**可重试**（后端抖了）直接 ACK——退避不在消费者里做，
  由 `/fail` 回执与巡逻接管（见 5.1）；**不可重试**（契约错误）
  `basic_reject(requeue=False)` 进 DLQ。消费者永远不 `nack(requeue=true)`：
  那会把消息立刻放回队首，形成"取出→失败→立刻取回"的热循环。
- 消费成功 ≠ Agent 成功：长执行由数据库 Attempt 承接，不把 MQ 消息挂在未确认状态等模型返回。

### 5.1 队列拓扑：3 档原生 TTL 延迟重试 + 数据库兜底

```
发布者 ──► repopilot.events（topic）
              │  task.ready ──────────────► repopilot.tasks（quorum）
              │  run.finished ────────────► repopilot.experiment.finished
              │  experiment.finished ─────► （同上，留档无消费者）
              │
              │  retry.5s / 30s / 120s
              ├──► repopilot.retry.wait.5s    x-message-ttl=5s
              ├──► repopilot.retry.wait.30s   x-message-ttl=30s
              └──► repopilot.retry.wait.120s  x-message-ttl=120s
                        │ TTL 到期 → dead-letter 回 repopilot.events
                        │            routing key 改写为 task.ready
                        └────────────► repopilot.tasks
```

三个 TTL 队列的七个参数缺一不可：`x-queue-type=quorum`、`x-message-ttl`、
`x-dead-letter-exchange=repopilot.events`（**业务交换机，不是 DLX**）、
`x-dead-letter-routing-key=task.ready`。指错成 DLX 会让每一次正常重试都记成死信，
DLQ 立刻被重试淹没；不设 dead-letter-routing-key 则消息到期后被 broker 丢弃。

**为什么 3 个固定档位而不是每条消息各自 TTL**：AMQP 的 TTL 是**队列级**参数。
把不同 TTL 的消息塞进一个队列，先到期的会被后到期的堵在后面（队头阻塞）。
3 档让同一档里的消息等一样久，互不阻挡。

**为什么不需要 RabbitMQ 延迟插件**：broker 自己的 TTL + 死信足够。
实测（RabbitMQ 3.13.7 + quorum）TTL 到期回流后 `x-retry-tier` 头**被保留**，
所以档位能在多次重试之间递增；`x-death` 记录每一跳，可作排障证据。

**两条重试路径，时间线首尾相接**

| 路径 | 触发 | 动作 | 覆盖的故障 |
| --- | --- | --- | --- |
| A · 正常 | Worker 报可重试错误 | `/fail` 写 `next_retry_at = 现在 + 档位 + 30s 保护余量`，回执带回 `retryTier` 与 `retryRoutingKey`；Worker 据此把一条新唤醒投进对应等待队列 | Agent 上游抖动、轨迹接口 5xx、Judge 限流 |
| B · 兜底 | `RunMaintenanceScheduler` 巡逻 | 到点后由巡逻重新写一条 `run.ready`，与首次投递走完全相同的路径 | Worker 投递前崩溃、broker 丢包、整个 broker 挂过一段 |

保护余量（默认 30s）不是保守，而是把两条路径**排开**：MQ 的 TTL 倒计时与服务端时钟
不可能完全对齐，再多一次投递往返，若数据库把"可派发时间"直接设成档位时长，
巡逻会在 TTL 即将到期的瞬间抢先补发一条——同一档里出现两条唤醒。
虽不致命（claim 只有一个能赢），但"到底该谁负责"就没法回答了。

**配置与拓扑必须一致，并且启动期校验。** `repopilot.worker.retry-tiers`
与 `RabbitTopology.RETRY_TIERS` 是同一份事实的两半：前者算数据库的可派发时间，
后者是队列的 `x-message-ttl`。两者不一致不会报错，只会让余量失效、巡逻抢跑，
所以启动时直接硬失败（`WorkerProperties` 构造期校验档数与逐档时长）。

**权威时间点仍然在数据库。** MQ 只是"提前叫醒"：查询 `evaluation_runs.next_retry_at`
就能回答"这条任务下次什么时候会被重试"，不需要去猜消息躺在哪个队列里。
这也是 MQ 丢包不会造成永久静默的原因。


### 6. 限流：Redis + Lua 原子令牌桶

限流保护的是**依赖容量**，不参与任何状态判定。三条硬约束决定了实现方式：

1. **状态必须共享。** 进程内计数器在扩容后立刻失效，而且"每实例 N 次"等于"总量 N × 实例数"，是伪限流。
2. **判定必须原子。** 补令牌 → 判断 → 扣减 → 写回必须在 Lua 内一次完成；应用侧 `GET` + `SET` 在并发下必然超额。
3. **依赖故障不得污染业务结论。** 429（超限）与 503（依赖故障）严格区分；被限流的模型调用是可重试技术错误，  
   **不得记成质量 FAIL，也不得产出分数**。

两层接入点，两种故障策略：

| 接入点                | 桶                                   | 故障策略          | 理由                                               |
| ------------------ | ----------------------------------- | ------------- | ------------------------------------------------ |
| Java API 写入 / 批量入口 | 30 容量 · 0.5 个/秒；批量 5 容量 · 0.05 个/秒  | `FAIL_OPEN`   | API 可用性优先；但明确"不限流 + unavailable 指标"，**不退化为本地计数** |
| Python Judge 模型调用  | 10 容量 · 0.2 个/秒，维度 `PROVIDER_MODEL` | `FAIL_CLOSED` | 打满上游配额是**不可逆**的损失，宁可本次失败并可重试                     |

阈值全部来自配置，业务代码里没有任何数字；Key 里带环境段，多环境共用一台 Redis 时不会互相吃额度。

### 7. 存储：为什么单库就够

- `trace_events.payload_json` 用 JSON 列存；主查询走 `(run_id, occurred_at, id)` 与 `(run_attempt_id, sequence_no, id)` 索引，  
  回放和算子取值都不需要全表扫描。报告要 join、门禁要聚合，关系库比文档库更合适。
- 设计容量按万级 Run、百万级事件估算；压测目前只覆盖到 120 Run / 4800 事件，这个量级下列存没有收益。
- 文档里的原则是**只有 MySQL 成为明确瓶颈后才讨论列存**；业务数据也不做 Redis 缓存——  
  Redis 只存限流令牌桶，不承担读缓存职责（缓存一致性不会因为"顺手用了 Redis"就自动解决）。

字段的唯一来源是一份字典 `docs/contracts/database-schema.json`：改字段先改字典，再生成实体；
`tools/gen_java_from_dict.py --check` 在 CI 里逐字节比对实体与 Mapper，防止两边漂移。

**没有物理外键**：业务表之间只有逻辑关联（`run_id`、`plan_item_id`、`experiment_id` 等字段 + 索引），
引用完整性由应用层在写入入口显式校验（父实体存在、状态允许、跨归属拒绝）。
去掉外键不是为了省事——InnoDB 在插入子行时会先给被引用行加共享锁，
高并发下这把锁会参与锁升级，是间歇性死锁的常见源头；
而"父行是否存在"本来就该由业务规则判定，数据库只能判"这一行在不在"。
V8 迁移删掉了 V1~V7 建立的 47 条外键，**关联列上的索引全部保留**，
`SchemaDictionaryIT` 用真实库断言"整库 0 条外键"且"每条逻辑关联仍有前缀索引"。
唯一索引与 CHECK 保留在数据库里：它们防的是并发撞同一行，应用层很难无锁判定。

> 这一节只保留结论和理由。每条设计的完整论证、反例与验收方式在  
> [`docs/architecture/`](docs/architecture) 与 [`docs/modules/`](docs/modules) 里，包括失败场景清单与对应测试。

### 8. 代码修复闭环：为什么"改测试"骗不过去

代码修复题（SWE-bench 式）的判定不能只看 Agent 的自我总结，也不能让隐藏用例提前暴露：

```
题库（base 提交） → Runner 检出 → Agent 改代码 → git diff 采集
                                                    │
评测侧：克隆基线 → 应用 Agent 补丁 → 还原测试目录 → 合入隐藏用例 → pytest
```

三个顺序如果换位置，结论就会反过来：

- **先应用补丁、再还原测试目录**。反了就把 Agent 的修复一起还原掉；
- **先还原、再合入隐藏测试**。反了就把隐藏测试也还原掉，"没跑"被当成"通过"；
- **采补丁必须在清理工作目录之前**。反了只剩"Agent 跑过了"这条记忆，修复内容全部丢失。

退出码之外还有两条红线：`exit 0` 但 `0 passed`（全 skip / 未收集）**拒绝判 PASS**——
那是"让测试消失"，不是修好了；隐藏测试补丁合不进去是**题库与基线不匹配**，
属于平台故障，绝不能被记成"这次修复失败"。

题库是仓库里的 `bench/`（8 道纯 Python 分层 Bug，共用 1 个基线提交），
导出脚本生成 `examples/bench-cases.jsonl`，`verify_bench.py` 保证**基线必 FAIL、参考修复必 PASS**：

```bash
python tools/bench/verify_bench.py       # 8/8 题双态自检
python tools/bench/export_cases.py --check
```


## 界面

系统截图来自本机真实运行的完整链路（Mock Runner，输出带 `mock=true` 标记，不是真实模型效果）。

| 实验列表 | 实验详情：Run 与评测 |
| ---- | ------------ |
| 实验列表 | 实验详情         |

**实验详情**里能看到"按轮次重评"的样子：首轮 24 个 Run 各自带结论，重评只针对选中的 Run  
重新打分（`eval_round` +1，不重跑 Agent），历史轮次原样保留；报告默认看最新轮，也可以切回旧轮。

### Run 执行证据：轨迹回放

![Run 轨迹](docs/assets/screenshots/03-run-trace.png)

**Run 详情**把"执行"和"评测"放在同一页：顶部是运行元信息（结果、封口时间、Trace 事件数）与轨迹完整性，  
中间是执行尝试（Worker、租约、硬截止）和可展开的轨迹时间线，底部是**评测结论**——按方案项的明细表，
展开可看 Judge 的审计字段与 evidence；某一轮没产出结论就明确写"没有结论"，不补 0、不补 PASS。

### 人工标注与失败归因

![人工标注](docs/assets/screenshots/05-annotations.png)

标注页同时展示**自动结论**与**人工结论**两列：自动判 `INDETERMINATE` 的 Run 被人工改判 `FAIL`，  
并给出归因分类，两者并列而不是互相覆盖。

---

## 快速开始

需要 JDK 21、Docker + Compose v2、Python 3.11+、Node.js ≥ 20.19。

### 1. 基础设施

```bash
cp .env.example .env
docker compose --env-file .env -f deploy/docker-compose.yml up -d
```

| 服务       | 地址                                               |
| -------- | ------------------------------------------------ |
| MySQL 8  | `127.0.0.1:13306`，库 `repopilot`                  |
| RabbitMQ | `127.0.0.1:5672`，管理台 <http://127.0.0.1:15672>    |
| MinIO    | API `127.0.0.1:9000`，控制台 <http://127.0.0.1:9001> |
| Redis 7  | `127.0.0.1:16379`                                |

> 没有 Docker 的机器可以用 `./tools/it-mysql.sh start` 起一个隔离的本地 MySQL 8（只监听回环、独立数据目录）。

### 2. 后端（8080）

```bash
cd repopilot-server
set -a && source ../.env && set +a          # 注入 MYSQL_* / RABBITMQ_* / REDIS_*（Windows 用 IDE 或手动 export）
REPOPILOT_WORKER_TOKEN=local-demo-token ./mvnw spring-boot:run
```

首次启动由 Flyway 建 23 张表；健康检查 <http://127.0.0.1:8080/api/health>（真实探测 MySQL / RabbitMQ / Flyway）。

> `REPOPILOT_WORKER_TOKEN` 必须显式设置。留空时 `/internal/v1` 全部 401，Worker 领不到任务——  
> 这是刻意的默认拒绝，不是缺陷。

### 3. Worker（8000）

```bash
cd repopilot-worker
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env
WORKER_SERVER_BASE_URL=http://127.0.0.1:8080 \
WORKER_TOKEN=local-demo-token \
WORKER_CAPABILITIES=RUN:MOCK,EVAL:output.non_empty,EVAL:answer.exact_match,EVAL:trace.tool_error,EVAL:cost.budget,EVAL:judge.rubric \
WORKER_JUDGE_PROVIDER=stub \
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

默认不自动轮询（`WORKER_AUTOSTART=false`），演示时用 `POST /worker/run-once` 显式触发，一轮一个任务，便于观察状态推进。

### 3b. 换成真实 CLI（CUSTOM Runner）

`MOCK` 只验证流程。要让本机已登录的 Coding Agent 真改代码，把能力换成 `RUN:CUSTOM`：

```bash
# 1) 建好确定性题库（默认落在 var/repos/repopilot-bench）
python tools/bench/build_repo.py

# 2) 声明 CUSTOM 能力启动 Worker；claude / codebuddy 由可执行文件名或 flavor 区分
WORKER_CAPABILITIES=RUN:CUSTOM,EVAL:test.command,EVAL:output.non_empty \
WORKER_RUNNER_CLI=codebuddy \
WORKER_RUNNER_CLI_FLAVOR=auto \
WORKER_REPO_ALLOW_REMOTE=false \
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

`WORKER_RUNNER_CLI_PERMISSION_MODE` 默认 `acceptEdits`——无头 `-p` 没有 TTY，不放行文件编辑时
Agent 只能读不能写，会稳定产出空补丁且退出码为 0。要让它自己跑测试自测，把
`WORKER_RUNNER_CLI_ALLOWED_TOOLS` 显式设成 `Read,Write,Edit,Glob,Grep,Bash`。

**codebuddy 装在哪个盘都行，但要连 `vendor` 一起搬**：单个 `codebuddy.exe` 约 185 MB，加上同目录的
`vendor` 运行时合计约 **236 MB**。官方 `codebuddy.exe install` 会装到 `%LOCALAPPDATA%\codebuddy`
（系统盘），而且会顺带拉起一个常驻 server——同机跑着 WorkBuddy 时因 49813 被占而直接失败。想放非系统盘
就手动把 `codebuddy.exe` 和 `vendor/` **放进同一个目录**（`vendor` 是沙箱运行时依赖，分开就起不来），
再把该目录加进 PATH；登录凭据存在 `~/.codebuddy`，与安装路径无关，搬目录不影响登录态。

**codebuddy 必须先登录一次**：OAuth 只能在交互式 TUI 里完成（直接跑 `codebuddy`，选
Chinese Site，浏览器授权），`-p` 非交互模式没有 TTY，也没有 `/login` 可用。未登录时 CLI
的退出码是 **0**、错误只在 stderr，Worker 会明确报 `RUNNER_NOT_AUTHENTICATED`，而不是含糊地
说"输出不是合法 JSON"。

**同机跑着 WorkBuddy 时要给独立端口**：codebuddy 每次启动都要起一个本地 server，不给端口就
固定去抢 `49813`，而 WorkBuddy（内核同为 codebuddy）正占着它，表现为**连模型之前**就失败：
`Failed to start server. Is port 49813 in use?`。`WORKER_RUNNER_CLI_SERVER_PORT` 默认 `0`
（由系统分配空闲端口），一般不需要改；要固定端口便于排查时再填具体数字。

**在 WorkBuddy 里跑 Worker 时，子进程环境会被清洗**：WorkBuddy 会往它启动的进程注入一整套
`CODEBUDDY_*` / `WORKBUDDY_*` / `CLIENT_INFO_*` 变量（含 `NODE_OPTIONS=--require=...shim`），
把自己的产品身份强加给同内核的 CLI。带着这些变量，codebuddy 会以 `workbuddy-desktop` 身份去读
桌面端那份**加密**凭据（`AtRestEncryption missing-key`），拿到 `hasAccessToken=false`，
于是每次请求都 401 `Authentication required`——**用户明明登录过，却怎么都跑不起来**。
Worker 已经自动剥离这些前缀的变量（以及 `NODE_OPTIONS` / `BASH_ENV` / `PYTHONPATH`），
代理、证书、PATH 照旧保留，不需要额外配置。

**轮次上限别按 claude 的经验给**：`WORKER_RUNNER_CLI_MAX_TURNS` 默认 `30`。真实改代码任务要
"读文件 → 改 → 自测" 好几轮，给 8 轮经常在动手之前就用完。另注意 codebuddy 撞上限的形态比 claude
隐蔽得多：**退出码 0、stdout 全空**，只有 stderr 里一行 `Max turns (N) exceeded`；不单独识别
就会报成"输出不是合法 JSON"，把"任务没做完"伪装成"协议不兼容"。

**codebuddy 的 `--output-format json` 给的是会话数组**，不是 claude 那种单个对象：数组里依次是
user message / reasoning / assistant message，最后才是 `{"type": "result", ...}`。Worker 会显式
找 `type=result` 那一项，字段（`usage` / `num_turns` / `permission_denials`）与 claude 一致。

### 3c. 三项评测：静态校验 / 跑测试 / 模型评审

一道代码修复题的结论不该只有一个数。平台把"改得对不对"拆成三个独立算子，各自出 verdict：

| 算子 | 回答的问题 | 典型失败 |
| --- | --- | --- |
| `static.check` | 这份改动本身有没有硬伤 | 冲突标记没清、语法写坏、补丁对不上基线、改动越界 |
| `test.command`（`pytest.repo`） | 行为对不对 | 隐藏用例没过、零执行的成功 |
| `judge.rubric`（`code.repair.v1`） | 是不是真在修题目说的问题 | 改测试/加 skip 蒙混、只改注释、针对样例写死 |

`static.check` **只解析源码、绝不执行**（`compile()` 而非 `import`），所以它能放在 pytest 之前当便宜的关卡；
三者的结论互不影响，评审不可用时另外两项照常出结论。

`judge.rubric` 与 Runner 可以共用同一个 CLI，按可执行文件名自动识别形态（codebuddy 自动带 `--port 0`），
共用同一套环境清洗——早期 Judge 漏实现 `describe()`，只有在真机跑 `judge.rubric` 时才会暴露成
`/worker/status` 500；桩测试永远碰不到。

```bash
WORKER_CAPABILITIES=RUN:CUSTOM,EVAL:static.check,EVAL:test.command,EVAL:judge.rubric \
WORKER_JUDGE_PROVIDER=codebuddy \
WORKER_JUDGE_CLI=D:/codebuddy/bin/codebuddy.exe \
WORKER_RABBITMQ_ENABLED=true \
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**端到端验证要把 `WORKER_RABBITMQ_ENABLED` 打开**：主链路是"服务端发带 `runId` 的 `run.ready`
→ Worker 消费后 `POST /internal/v1/work/claim-one` 按 id 抢占"。`WORKER_AUTOSTART=false` 时
扫库兜底完全不跑，所以此时能跑完的 Run 只可能是按 id 领到的。用 `/worker/run-once` 驱动是
扫批领取（`claim`），验的不是这条链路。

一键跑题库：

```bash
python tools/bench/e2e_custom_run.py            # 复用题库/方案 → 建实验 → 等结果
python tools/bench/e2e_custom_run.py --prepare  # 只准备资源（数据集 + 三项方案 + Agent）
```

题库与评测方案按 `code` 复用（`bench` / `bench-eval`），不会每跑一次就多一份同名数据集。

AgentVersion 的 `runnerType` 选 `CUSTOM` 才能被这类 Worker 领到；`CODEX` 没有专用适配器，
需要跑 Codex CLI 时用 `CUSTOM` + `WORKER_RUNNER_CLI_FLAVOR=codex`。

### 4. 前端（5173）

```bash
cd repopilot-web
npm install
npm run dev
```

页面只渲染真实接口返回的数据；后端不可达时显示"后端不可达"，不展示任何模拟数据。

### 5. 用 curl 跑通闭环

5 个脚本按页面操作顺序调用真实接口，每次运行带随机后缀，可以对同一个库重复执行：

```bash
BASE=http://127.0.0.1:8080/api/v1 WORKER_TOKEN=local-demo-token bash tools/demo-task-003.sh
BASE=http://127.0.0.1:8080/api/v1 WORKER_TOKEN=local-demo-token bash tools/demo-task-004.sh
BASE=http://127.0.0.1:8080/api/v1 WORKER_TOKEN=local-demo-token bash tools/demo-task-005.sh
BASE=http://127.0.0.1:8080/api/v1 WORKER_TOKEN=local-demo-token bash tools/demo-task-006.sh
BASE=http://127.0.0.1:8080/api/v1 WORKER_TOKEN=local-demo-token bash tools/demo-task-007.sh
```

| 脚本                 | 打通的链路                                              |
| ------------------ | -------------------------------------------------- |
| `demo-task-003.sh` | Agent / 数据集 / 算子 / 方案版本的创建、发布、归档与 JSONL 导入         |
| `demo-task-004.sh` | 实验提交 → Run 槽位 → Worker 领取（租约）→ 事件上报 → 一次 complete 收口 |
| `demo-task-005.sh` | 离线导入：逐行回执、幂等恢复、缺失槽位                                |
| `demo-task-006.sh` | Trace 查询与回放：签名游标分页、Attempt 隔离、证据跳转                 |
| `demo-task-007.sh` | 评测闭环：领到 Run → 当场出结论 → 收口 → 重评开新一轮（只重新打分）        |

---

## 项目结构

```
RepoPilot/
├── repopilot-server/                 # Java 21 · Spring Boot：状态、数据与对外契约
│   └── src/main/
│       ├── java/com/repopilot/
│       │   ├── common/               # 状态机、幂等、租约、Outbox/Inbox、限流、游标、存储
│       │   └── modules/              # 9 个业务模块，只能经 application 层协作
│       └── resources/db/migration/   # Flyway V1~V10，V3 重构后 24 张表
├── repopilot-worker/                 # Python · FastAPI：执行 Agent、跑评测算子
│   ├── app/runner/                   # Mock / CLI Agent Runner（含仓库检出与补丁采集）
│   ├── app/git_workspace.py          # 检出 / 采集 diff / 还原测试 / 安全清理（Runner 与算子共用）
│   ├── app/evaluator/                # 规则、轨迹、测试命令（含 pytest.repo）、LLM Judge
│   └── tests/                        # pytest（含真实 Redis / RabbitMQ / 本地 git 仓库用例）
├── repopilot-web/                    # Vue 3 · TS · Vite：13 个业务页面
├── deploy/                           # docker-compose（MySQL / RabbitMQ / MinIO / Redis）
├── bench/                            # 轻量代码修复题库：8 题 + 隐藏用例 + 参考修复
├── docs/                             # 设计基线：架构 / 模块 / 契约 / 交付报告
│   ├── architecture/                 # 领域模型、可靠性、可观测性
│   ├── modules/                      # 各模块的取舍与边界
│   ├── contracts/                    # database-schema.json + 8 份 OpenAPI + JSON Schema
│   └── reviews/                      # 每个任务的交付报告（含压测原始数据）
├── examples/                         # 规范化 JSONL / 事件样例
├── tools/                            # 演示脚本、设计自检、MySQL 隔离实例
└── .github/workflows/ci.yml          # 5 个 job：设计字典 + 后端双版本 + Worker + Web
```

---

## 测试与 CI

所有数字都是本机与 CI 实跑结果，不是估算。

| 范围                                  | 命令                                  | 结果                          |
| ----------------------------------- | ----------------------------------- | --------------------------- |
| 后端单元测试                              | `./mvnw test`                       | **124 通过 / 0 失败 / 0 跳过**    |
| 后端集成测试（真实 MySQL / RabbitMQ / Redis） | `./mvnw verify`                     | **267 通过 / 0 失败**（本地 1 跳过，见下） |
| Worker（含真实 Redis / RabbitMQ / 本地 git 仓库） | `pytest -q`                 | **325 passed / 4 skipped**  |
| 代码修复题库双态自检                          | `python tools/bench/verify_bench.py` | **8/8 题：基线必 FAIL、参考修复必 PASS** |
| 题库 → 算子端到端                           | `python tools/bench/e2e_smoke.py`   | **8/8：gold PASS / 空补丁 FAIL / 作弊 FAIL / 重评一致** |
| 前端类型检查 + 构建                         | `npm run type-check` · `vite build` | **通过**                      |
| 设计一致性自检                             | `python tools/verify_design.py`     | **PASS · 1084 项检查 / 23 张表** |

集成测试不使用 H2，必须在真实 MySQL 上跑；`RateLimitIT` 在 CI 里是真实执行而非跳过。
本地那 1 条跳过是**就绪探针**用例（`REPOPILOT_IT_REQUIRE_ALL_UP` 门控）：本地只起了
MySQL / RabbitMQ / Redis，没起 MinIO，CI 里依赖齐全所以是 0 跳过——跳过会出现在报告里，
不会伪装成"已验证"。

4 条跳过全部是**会产生真实费用的 CLI 冒烟测试**，需要显式开启凭据才会运行。

CI 的 5 个 job：

| job              | 内容                                     |
| ---------------- | -------------------------------------- |
| 设计字典自检           | 静态规则 + 检查器自测 + 迁移/实体/Mapper 与字典一致性     |
| 后端（MySQL 8.0）    | 单元 + 集成 + 打包，**0 跳过**                  |
| 后端（MySQL 8.0.36） | 同上，验证跨小版本行为一致                          |
| Worker           | pytest，含真实 broker 的退避/死信链路与真实 Redis 限流 |
| Web              | 类型检查 + 生产构建                            |

> 第一次 CI 真跑时 Worker job 红了 22 条用例（14 failed / 8 errors）：测试假定 AMQP 拓扑已存在，  
> 而干净的 broker 里没人声明过。修复不是跳过用例，而是在 pytest 前显式执行  
> `tools/task013_broker.py declare-topology`。



---

## 已知限制

不掩盖边界，这些是当前版本真实的状态：

| # | 限制                     | 说明                                                                  |
| - | ---------------------- | ------------------------------------------------------------------- |
| 1 | **未接入真实用户鉴权**          | 演示环境操作者身份由服务端固定，页面上的操作记在同一个 `operator` 名下；接入登录后需改为按账号记录             |
| 2 | **Worker 默认走 HTTP 轮询** | RabbitMQ 消费默认关闭（`WORKER_RABBITMQ_ENABLED=false`）；消息只是加速器，轮询能完整工作    |
| 3 | **真实 Judge 未纳入 CI**    | CI 用 `stub` Judge（结果带 `provider=stub` 标记）；真实模型调用需要外部 CLI 凭据与费用      |
| 4 | **压测规模有限**             | 单机、60~~120 Run、2400~~4800 事件，20~30 秒；不覆盖长时内存增长与连接池耗尽                |
| 5 | **跨实验比较不在 V1 范围**      | 只支持同一实验内两个 Target 的受控对比；跨实验会返回不可比原因                                 |
| 6 | **Redis 仅用于限流**        | 未做查询缓存；`/api/health` 里 Redis 状态为限流链路探测，不代表业务依赖                      |
| 7 | **前端主包偏大**             | Element Plus 全量引入，主 chunk 约 1.1 MB / gzip 367 kB；业务页已按路由切分（2~25 kB） |

---

## 文档

设计基线是仓库的一部分，代码与文档不一致会被自检脚本拦下（完整索引见 [`docs/README.md`](docs/README.md)）：

- [`docs/00-product-scope.md`](docs/00-product-scope.md)：产品范围与不做什么
- [`docs/architecture/`](docs/architecture)：系统总览、领域模型、可观测性、可靠性设计
- [`docs/modules/`](docs/modules)：在线/离线评测、轨迹管道、评测引擎、标注、报告与门禁、限流
- [`docs/contracts/`](docs/contracts)：数据库字典 + OpenAPI + JSON Schema
- [`docs/reviews/`](docs/reviews)：每个任务的交付报告、契约差异、实测数据
- [`docs/01-local-development.md`](docs/01-local-development.md)：本地运行与排障 Runbook

关键设计文档：

| 主题                | 文档                                                                     |
| ----------------- | ---------------------------------------------------------------------- |
| 状态机、租约、fencing、重试 | [06-reliability-design.md](docs/architecture/06-reliability-design.md) |
| 评测引擎与算子语义         | [evaluation-engine.md](docs/modules/evaluation-engine.md)              |
| 配对回归与门禁           | [experiment-analysis.md](docs/modules/experiment-analysis.md)          |
| 分布式限流             | [rate-limiting.md](docs/modules/rate-limiting.md)                      |
| Outbox / Inbox 运维 | [messaging-reliability.md](docs/modules/messaging-reliability.md)      |
