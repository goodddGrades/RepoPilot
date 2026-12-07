# 状态机、租约与故障恢复

## 状态全集

| 对象 | 状态 |
| --- | --- |
| Agent / Dataset | ACTIVE, ARCHIVED |
| 三类配置版本、EvaluatorDefinition | DRAFT, PUBLISHED, ARCHIVED |
| Experiment | DRAFT, QUEUED, RUNNING, COMPLETED, PARTIAL_FAILED, FAILED, CANCELLED |
| Run | PENDING, QUEUED, RUNNING, EVALUATING, COMPLETED, FAILED, TIMED_OUT, CANCELLED |
| RunAttempt | RUNNING, COMPLETED, FAILED, TIMED_OUT, CANCELLED |
| AnnotationTask | PENDING, CLAIMED, SUBMITTED, REVIEWED, RETURNED, CANCELLED |
| ImportBatch | PENDING, RUNNING, COMPLETED, PARTIAL_FAILED, FAILED, CANCELLED |
| Outbox | PENDING, PUBLISHED, FAILED |
| Verdict | PASS, FAIL, INDETERMINATE, NOT_APPLICABLE |
| TaskOutcome | UNKNOWN, SUCCESS, FAILURE, NOT_APPLICABLE |

状态值由代码枚举及迁移 CHECK 共同约束，拒绝未知值。终态不自动回到执行态。用户重评**不新建批次与 Job**：V3 把执行与评测合并在同一次 Worker 调用里，重评就是在原 Run 上开新一轮（`COMPLETED → EVALUATING` + `eval_round + 1`），复用历史 Run 与封口 Trace，不重跑 Agent，历史轮次的结论原样保留。基础设施重试在同一 Run 下追加 Attempt。

V1/V2 的 `EvaluationBatch` / `Job` / `JobAttempt` 三组状态随四张表一起删除（V10 迁移）。它们的职责被两件东西接走：**算子结论**进 `evaluation_results`（按 `eval_round` 分轮），**重试**进 `RunAttempt` + 3 档延迟队列。

## 允许的转换

- Experiment：DRAFT→QUEUED；QUEUED→RUNNING；RUNNING→COMPLETED/PARTIAL_FAILED/FAILED；DRAFT/QUEUED/RUNNING→CANCELLED。另有一条**唯一的例外**：COMPLETED/PARTIAL_FAILED→RUNNING（重评开轮，`reopenForReevaluation` 同时清 `finished_at`）。不打开实验，新开的轮次会因领取侧按实验状态过滤而整轮无人可领——表现是"API 返回 202、库里是 EVALUATING、Worker 永远领不到"。提交阶段校验失败保持 DRAFT；暂时无 Worker 保持 QUEUED，由运维显示等待。
- 在线 Run：PENDING→QUEUED→RUNNING→EVALUATING→COMPLETED。离线：PENDING→EVALUATING→COMPLETED。重评：COMPLETED→EVALUATING（同一条 UPDATE 里 `eval_round + 1`、清 `finished_at`，并在同事务里 `reopenForReevaluation`）。任何非终态可 CANCELLED；执行失败耗尽→FAILED/TIMED_OUT；评测必需算子失败→FAILED。
  - `EVALUATING` 的语义是「已封口、待（或正在）评测」。`sealed_at != null` 决定 Worker 领到它之后走 `phase=EXECUTE_AND_EVALUATE` 还是 `EVALUATE_ONLY`，不需要第二张表来表达。
  - 重评失败收 `COMPLETED` 而不是 FAILED：Agent 那一次是成功的，只是这一轮打分没跑出来。把 Run 打成 FAILED 会让历史轮次的成绩一起失真。
- RunAttempt：创建时 RUNNING；之后只到 COMPLETED/FAILED/TIMED_OUT/CANCELLED。
- ImportBatch：PENDING→RUNNING→COMPLETED/PARTIAL_FAILED/FAILED；PENDING/RUNNING→CANCELLED。`DATASET_CASES` 导入按 2026-10-18 裁决为**整批原子**：任一错误行则整批不写入、不落批次，只可能产生 `COMPLETED` 或 `FAILED`；`PARTIAL_FAILED` 仅保留给后续 `OFFLINE_RUNS` 场景。
- Annotation：PENDING→CLAIMED→SUBMITTED→REVIEWED；SUBMITTED→RETURNED→CLAIMED；任意未审核状态→CANCELLED。
- Version：DRAFT→PUBLISHED；DRAFT→ARCHIVED（丢弃建错的草稿，2026-10-18 裁决）；PUBLISHED→ARCHIVED；不支持回到 DRAFT。ARCHIVED 是终态：不可修改、不可发布、不可被新实验引用，历史记录保留（归档时刻以 `updated_at` 记录，V1 不新增专列）。Agent/Dataset 可 ACTIVE→ARCHIVED，不物理删除历史。

同状态心跳是更新时间，不算状态转换。非法转换返回 INVALID_STATE_TRANSITION/409。Java 实现可测试的转换表和原子数据库条件更新，不能只在 Controller 中判断。

## 领取与 fencing（隔离旧执行者）

1. Java 以数据库 UTC 为准，在短事务中锁定可执行 Run，检查状态、next_retry_at、尝试预算、实验未取消与能力匹配；`sealed_at IS NOT NULL` 的 Run 只跑算子，能力条件不生效（否则一台纯评测机被迫声明自己不用的执行能力）。
2. 创建 Attempt，attempt_no 单调递增；生成随机 leaseToken，仅保存 SHA-256 摘要，设置 worker_id、lease_until；设置父记录 active_attempt_id。
3. 提交后才由 Worker 执行。禁止持有数据库行锁等待模型/工具返回。
4. 续租、事件上传、完成回调均检查：Worker 凭证有效、Token 匹配、Attempt RUNNING、未过租约、父 active_attempt_id 匹配、父未取消。Worker 本机时钟不能决定有效性。
5. 回收器与回调锁同一父行。先赢得事务的合法操作生效；租约已过期的完成请求返回 STALE_ATTEMPT/409，不能复活。
6. 成功回调**一次性**交回 Agent 输出、Trace、规则/单测得分与 Judge 结论，在 `WorkService.complete(...)` 的同一事务里落库并触发 `ExperimentAggregationService.aggregateIfSettled`。封口时锁定 Run.accepted_attempt_id 并清除 active_attempt_id；同一完成回调凭相同摘要可重放返回成功，不再新增任何行。异摘要返回409。即使终态幂等重放也必须校验 Worker 与原 Token，不能泄露他人结果。fail回调也保存终态completion_hash，同正文复用原回执，异正文拒绝；已被回收器判为过期的Attempt仍拒绝迟到回调。

默认参数是可配置设计起点：租约60秒、心跳15秒、领取最多10项、每 Worker 本地并发2、Run 最多2次尝试、每个任务另有10分钟硬截止时间，续租不能无限延长硬截止。超时预算写入实验/方案快照，不读取后续可变配置。

**`active_attempt_id` 是代次栅栏**：租约过期被回收后重新领取会产生新的 attempt_id，旧执行者的迟到回调因代次不匹配一律拒绝。没有这一列，"迟到的成功"会把新一轮正在跑的结果覆盖掉，而两条路径都会各自认为自己是合法的。

## 重试

网络断连、明确限流和暂时服务不可用可重试；无效配置、schema错误、权限拒绝不自动重试；质量 FAIL 不重跑掩盖。连接已断但上游可能已接受的模型调用属于不确定重试，记录重复调用风险与所有尝试成本，不能承诺外部调用恰好一次。

V3 的退避是 **3 档原生 TTL + 数据库兜底**，两条路径分工明确：

| 路径 | 触发 | 谁负责叫醒 | 数据库写什么 |
| --- | --- | --- | --- |
| A | Worker 报可重试错误 | Worker 把持久化消息投到 `retry.wait.<档位>`，TTL 到期由 broker 自己回流主队列 | `status='QUEUED'`、`next_retry_at = now + 档位时长 + 30s 余量` |
| B | 断电、进程被杀、MQ 丢包 | `RunMaintenanceScheduler` 巡逻，`next_retry_at` 到期后补写一条 `run.ready` | 领取时清 `next_retry_at` |

档位是 5s / 30s / 120s，越界夹到最后一档。**余量不是保险丝而是分工线**：数据库的保护时限比 MQ 的倒计时晚 30 秒，所以窗口内巡逻绝不会抢跑（否则同一任务会被投两次），窗口外巡逻必然接管（否则 MQ 丢一条消息就永久停摆）。档位配置与拓扑必须一致，`WorkerProperties` 构造期逐档比对 `RabbitTopology.RETRY_TIERS`，不一致直接失败——脱节的表现是"重试时间莫名其妙"，而不是报错。

旧 Attempt 先终态，父 Run 保持 `QUEUED`（不是 RUNNING：它已经不在任何人手上跑），`active_attempt_id` 置空并写下一次可领取时间；预算耗尽后父终态。失败 Attempt 的 Trace 保留，但评测输入只取 accepted_attempt_id。结论只由有效 Attempt 创建，`(run_id, evaluation_plan_item_id, eval_round)` 唯一。重评是**在原 Run 上开新一轮**，不是复活旧 Attempt，也不是新建批次。

## 封口与迟到事件

Worker 在调用 complete 之前拿到全部 Trace，`complete` 一个请求同时交回输出与结论。完成事务验证封口摘要后写入 `sealed_at`，此后不再接受新的业务事件；重复已存在 event_id 可重放，新的迟到事件拒绝并记录计数。V1 不使用"等待几秒应该到齐"作完整性判断。离线整行 Run+events 提交后封口，失败整行回滚——离线路径**不经过 Worker MQ 队列**，直接在导入事务里落库。

## Run / Experiment 聚合

Run 的**方案项算子**必须全部有结论才能技术完成；NOT_APPLICABLE/INDETERMINATE 仍属于算子正常执行，质量门禁另行判断。必需算子 FAILED 导致 Run FAILED；可选算子失败保留警告但不让技术成功率下降。人工结论只在**同轮次**覆盖自动结论。

实验启动时固定 expected_run_count=样本数×各Target.repeat_count之和。在线必有对应槽位；离线允许缺失但缺失数必须进入报告。所有已提交工作终态后：无缺失且技术成功全数→COMPLETED；至少一个技术成功且有失败/缺失→PARTIAL_FAILED；无技术成功→FAILED。取消优先→CANCELLED。质量 FAIL 不让 Experiment 技术状态变 FAILED。离线0条有效记录禁止开始。

**不再有"批次"这一层聚合**：结论按 `(run_id, plan_item_id, eval_round)` 直接挂在 Run 上，Run 聚合完即可判定实验。重评开轮时实验被重新打开（`reopenForReevaluation`），新一轮结束时再按同一口径聚合一次——历史轮次的结论不动，报告默认展示最新轮次并允许切回旧轮。

## Outbox 与 MQ（TASK-011）

业务状态变化和 Outbox 插入同一事务。发布器短事务领取 PENDING 到租约；不持锁跨网络；持久化消息、durable 队列、publisher confirms、mandatory routing；确认成功且未被退回才标记 PUBLISHED。确认丢失可能重发，必须允许重复。

消费者把消息里的 runId 放进本地有界队列后手动 ACK；本地队列满则不 ACK，靠 prefetch=1 形成背压。长时间 Agent 执行通过数据库 Attempt 承接，不保持 MQ 消息未确认直到模型完成。重复通知也照常 ACK：去重由 claim-one 的条件更新保证，第二次只影响 0 行并返回 409；不支持的事件版本进入隔离队列，不能无限 requeue。消费成功不代表 Agent 成功。

Outbox 超限置 FAILED并告警；人工重新投递保留同 event_id，增加发布次数；已经抢到 Run 的重复唤醒不会重新产生副作用（claim-one 影响 0 行）。轮询扫描负责发现通知遗漏，MQ只是加速。Redis锁不是正确性前提。

发布确认回写须匹配当前claimToken和有效发布租约，失效发布器不能将新领取者的事件错误标为已发布。V2删除了Inbox表与`POST /internal/v1/notifications/accept`入口：去重位置从"消息入口的唯一键"后移到"副作用入口的条件更新"，由`claim-one`一条带全部条件的UPDATE决定谁赢，影响行数1是赢家、0是输家。这解决了V1的一个真实代价——登记写在claim之前，后端抖一下这条唤醒就变成"待重试"，而任务其实还在库里等着。Python消费者不再向后端登记，只解析信封并本地排队，不直连MySQL；路由见API契约。

## 限流（TASK-014）

限流保护的是**依赖容量**，不是正确性：它不参与状态判定，也不改变任何业务事实。三条约束：

1. **状态必须共享。** 令牌桶在 Redis 里，多实例看到同一个桶。进程内计数器在扩缩容后立刻失效，
   而且"每实例 N 次"等于"总量 N × 实例数"，是伪限流。
2. **判定必须原子。** 「补令牌 → 判断 → 扣减 → 写回」在 Lua 内完成；应用侧 `GET`+`SET`
   在并发下会超额放行，超额量随并发度增长。
3. **依赖故障不得污染业务结论。** 429（超限）与 503（依赖故障）严格区分；
   模型调用被限流是**可重试技术错误**，不得记为质量 FAIL、不得产出分数。
   Redis 故障时按策略 `FAIL_OPEN` 或 `FAIL_CLOSED`，**不允许退化为本地计数**。

阈值、Key 设计、两层接入点与排查见 [`../modules/rate-limiting.md`](../modules/rate-limiting.md)。

## 故障验收

必须注入：领取后进程崩溃、续租丢失、新 Attempt 开始后旧回调抵达、数据库提交后 ACK 前崩溃、发布成功后确认丢失、导入同一行重放、取消与回调并发、必需算子技术失败、Agent业务失败但算子正常完成。断言唯一结果、无状态倒退、无跨 Attempt 污染、计数可重算。
