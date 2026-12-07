# 领域模型与业务不变量

## 聚合关系

```mermaid
flowchart TD
  D["DatasetVersion"] --> C["DatasetCase"]
  X["Experiment"] --> T["ExperimentTarget"]
  T --> R["EvaluationRun"]
  C --> R
  R --> A["RunAttempt"]
  R --> E["TraceEvent / Artifact"]
  P["PlanVersion / Item"] -.冻结快照.-> R
  R --> V["EvaluationResult（run × planItem × evalRound）"]
```

V1/V2 图里那三层（`EvaluationBatch` → `EvaluationBatchRun` → `EvaluationJob` → `JobAttempt`）
在 V10 迁移里整块删除。评测不再是"另一拨 Worker 抢的另一类任务"，
而是 Run 封口后**同一个 Worker 当场做完**的一段工作，结论直接挂在 Run 上。

## 核心定义

- Agent 是对象身份；AgentVersion 是不可变执行配置，含 runnerType、模型/网关引用、prompt、工具白名单、超时、适配器版本。密钥仅存 secretRef。
- DatasetVersion 是固定样本集合；DatasetCase 的 case_key 是版本内稳定身份，input_json 必填，expected_json 可缺失。
- EvaluationPlanVersion 是固定算子集合、顺序、参数、required 标志与回归门禁配置；EvaluatorDefinition 也有不可变发布版本。
- Experiment 固定数据集与方案版本，以及 1~N 个 Target。发布版本可被归档但仍可读取，历史实验继续使用快照。
- Run 是一次逻辑观察单位，身份为 `(experiment_target_id, dataset_case_id, repeat_index)`。repeat_index 从 1 开始，不是重试次数。
- RunAttempt 是一次基础设施执行尝试。失败重试增加 Attempt，不增加实验重复样本。成功执行后锁定 accepted_attempt_id，后续算子只读取这个 Attempt 的数据。
- Run 在封口时**冻结** `evaluation_plan_version_id`。这一轮用哪些算子由这个快照决定，事后改实验配置不会让历史结论无法解释。
- EvaluationResult 是一份算子结论，定位键是 `(run_id, evaluation_plan_item_id, eval_round)`。`eval_round` 首次为 1，每次重评 `+1`。**没有 `result.version` 自增列**——轮次就是版本，两套版本真相是排查噩梦。
- 结论刻意**不带 `experiment_id`**：Run 已经唯一属于一个实验，多存一列只会多一个可能写错且看不出来的地方。

## 数据库与服务层约束分工

**V8 起整库没有物理外键**（47 条被逐条 DROP），所以下表的"数据库"一列几乎没有外键可写。
引用完整性改由「前缀/唯一索引 + 服务层同事务校验 + 集成测试」三件套保证；
`SchemaDictionaryIT.noPhysicalForeignKeyShouldRemain` 反向盯着"一条都别回来"。

| 规则 | 数据库 | 服务层 |
| --- | --- | --- |
| ID、版本号/slot 唯一 | UNIQUE / 主键 | 输入格式校验 |
| repeat_index≥1、score∈[0,1]、计数非负、`eval_round >= 1` | CHECK | 明确业务错误码 |
| Run 的 Target 与 Experiment 一致 | Target 上有 `experiment_id` 前缀索引 | 创建时在同一事务校验 |
| Run 的 Case 属于实验数据集版本 | `(dataset_version_id, case_key)` 唯一索引 | 在同一事务校验，禁止跨数据集引用 |
| 在线 Target 必须有已发布 AgentVersion | agent_version_id 可空 | ONLINE 模式强制校验；离线 Run 为 NULL |
| 发布版本内容不可修改 | 不用触发器实现业务版本管理 | 更新时锁父版本，校验状态；所有子项写入走同一规则 |
| Attempt 属于当前 Run | `run_attempts(run_id, attempt_no)` 唯一 | 校验当前租约、代次与状态 |
| 结论的算子项属于本轮方案版本 | `(evaluation_plan_version_id, evaluation_plan_item_id)` 前缀索引 | 落库前校验方案版本已发布且属于该 Run 的快照 |
| 同一轮同一算子项只能有一份结论 | UNIQUE `(run_id, evaluation_plan_item_id, eval_round)` | 返回资源冲突，不静默覆盖 |
| 父记录存在 | 无外键 | 写入前查询；`DeadlockRetry` 兜住并发下的瞬时不一致 |
| 重复 API/回调与内容冲突 | 唯一键、`completion_hash` 摘要字段 | 同键同摘要复用；同键异摘要返回 409 |

Java 是唯一业务写入入口。发布时与编辑时都锁定同一个版本行，避免“先检查草稿、随后并发发布”的竞态。归档只改生命周期状态，不改版本内容。

## 评测轮次与重评

评测与 Agent 执行是两个可独立重放的过程。**重新评测不得重新执行 Agent**：
Agent 已产生的 Run、accepted Attempt 与封口 Trace 保持不变，只把 `eval_round` 加一。

```
第 1 轮   Run 封口 → 同一个 Worker 跑算子 → evaluation_results(eval_round=1)
第 2 轮   重评：COMPLETED → EVALUATING，eval_round 1→2，实验重新打开
          → Worker 领到 phase=EVALUATE_ONLY（不跑 Agent）→ evaluation_results(eval_round=2)
          第 1 轮的结论一行都不动
```

规则：

1. 重评可以选择新的**已发布** EvaluationPlanVersion。Run 上的 `evaluation_plan_version_id` 随之更新为本轮版本——它描述的是"这一轮用的哪版算子"，而不是"历史上用过哪些"。历史轮次用哪版算子由 `evaluation_results.evaluation_plan_version_id` 自己记着。
2. 轮次在实验内递增（`eval_round + 1`），由**一条 UPDATE** 同时完成"状态回 EVALUATING / 清 `finished_at` / 轮次加一"，不是三次独立写入。
3. 重评开轮时实验必须从 `COMPLETED`/`PARTIAL_FAILED` 重新打开为 `RUNNING`（`reopenForReevaluation`）：领取侧按实验状态过滤，实验不打开，整轮 Run 无人可领。
4. 重评失败**收 `COMPLETED`**，不把 Run 打成 FAILED：Agent 那次是成功的，只是这一轮打分没跑出来。把 Run 打成 FAILED 会让历史轮次的成绩一起失真。
5. 报告默认展示**最新轮**，可以显式切回旧轮；响应回显实际使用的 `evalRound`，禁止"看起来是旧数据、实际是新结果"。不传参数时返回的轮次由服务端明确决定并回显，客户端不做猜测。
6. 在线与离线共用同一条链路：离线 Run 只是没有 RunAttempt、`sealed_at` 非空，Worker 领到后走 `phase=EVALUATE_ONLY`。
7. 人工结论只在**同轮次**覆盖自动结论：换一轮重评不会把上一轮的人工判定带过来，也不会让上一轮的人工判定失效。

## 在线与离线

所有 Run 的 dataset_case_id、experiment_id、target_id 必填，避免报告出现无法配对的记录。离线 Target 的 agent_version_id 可空，但 target_key、display_name 必填。原始 source_system/source_record_id 成对出现；离线必须提供，用于幂等与追溯。

V1 每个 Target 的 repeat_count 定义每个样本的槽位数量，创建在线实验时生成全部槽位；离线记录必须提供 repeatIndex，范围为 1..repeat_count。一个槽位只能导入一条历史记录；同槽位不同来源或不同正文报冲突，不静默覆盖。每个历史日志独立成样本时 case_key 必须区分，不能伪装为同一次重复。

LiteLLM 的单次调用日志默认 task_type=LLM_CALL，只说明一次模型调用，不自动提升为完整 Agent 任务。缺失工具轨迹、ground truth 或成本时保留缺失标记，相关算子返回 NOT_APPLICABLE 或 INDETERMINATE。

### 离线导入与样本归属（V1 冻结）

V1 不允许游离 Run：每个 EvaluationRun 必须有 `dataset_case_id`。历史记录本身没有 case_id 时，导入链路按以下顺序补齐归属，**不改动 Run 表结构**：

1. 选定目标数据集并创建/复用一个**草稿** DatasetVersion；
2. 由规范化输入推导稳定 `case_key`（来源系统 + 来源记录标识，或输入正文摘要；大小写敏感、可复算、不得随机生成）；
3. 在该草稿版本内生成 DatasetCase：`input_json` 取自记录正文，`expected_json` 在原始记录没有参考答案时保持 NULL；
4. 人工检查后发布该版本；
5. `OFFLINE_RUNS` 导入时，`caseKey` 必须命中已发布版本的既有样本，命中后建立 Run 与样本的关联；
6. 关联完成的 Run 进入统一评测引擎。

自动生成 DatasetCase **不等于补造标准答案**：不得写占位 `expected_json`、不得伪造 `task_outcome=SUCCESS`、不得生成不存在的工具轨迹。缺少 Ground Truth 时依赖答案的算子返回 `NOT_APPLICABLE`；缺少工具观测时 `trace.tool_error` 返回 `NOT_APPLICABLE` 而不是 PASS。

自动生成只发生在 `DATASET_CASES` 导入阶段（目标是草稿版本）。`OFFLINE_RUNS` 阶段不得向已发布数据集插入样本：命中失败的行整体拒绝并写 `import_error`，不静默新建样本。

## 状态与结论

Run.status 表示执行和评测管道的技术状态。task_outcome 表示任务结果，默认 UNKNOWN；由可信 Runner 的明确任务检查或方案声明的 task_outcome 来源算子决定，不使用 HTTP 200、文字流畅程度或“所有可用算子通过”自动推断成功。

结论 verdict=FAIL 是有效质量失败，不是技术错误。人工判断以独立 annotation_records 追加保存，报告可以选择“机器原始值”或“已审核标注覆盖视图”，不覆盖自动结果。

## V1 可复现性边界

固定数据集、Agent/方案/算子版本与配置摘要，保存模型标识、适配器版本、代码提交或镜像摘要、运行参数、使用的输入与最终输出。外部模型可能变化；无法固定供应商服务内部版本时明确标注，不能承诺完全确定性重现。
