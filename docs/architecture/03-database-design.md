# 数据库详细设计

唯一字段来源为 [database-schema.json](../contracts/database-schema.json)。本文件由它生成，用于审阅；修改时同步两者。共 28 张表（其中 `evaluation_batch_runs` 是纯关联表，用业务键作复合主键）。没有在云端生成或执行真实 Flyway migration；本地 TASK-002 需按已有版本号实施。

## 统一规范

MySQL 8，InnoDB，utf8mb4_bin；ULID列用CHAR(26)/ascii_bin，统一大写且应用层校验；SHA256为64位小写十六进制；OTel ID为小写十六进制、非全零。业务键使用大小写敏感比较，不静默trim后合并不同来源。所有时间DATETIME(3)，Java Instant，经显式UTC TypeHandler映射；数据库会话设UTC。created_at/updated_at由应用显式写入，领取与过期判断使用数据库UTC_TIMESTAMP(3)。版本与状态均结构化；扩展信息用原生JSON。`required`建DDL时加反引号避免关键字风险。

字段默认值表示插入默认；“-”表示无默认，调用者必须明确提供或允许NULL。SQL NULL与JSON null不混用，缺失的可选JSON存SQL NULL。一般扩展配置空值用JSON对象。布尔值映射BOOLEAN，状态不使用MySQL ENUM。

所有外键RESTRICT，无级联删除。普通多态资源引用不能伪造外键。在线/离线模式、跨版本归属、Artifact属于同Run等跨行规则由Java事务校验，见领域文档。

主键约定：业务表一律 `id CHAR(26)`（ULID）。V1/V2 曾有一个例外——纯关联表 `evaluation_batch_runs` 用 `(batch_id, run_id)` 复合主键；该表已随批次模型在 V10 删除，**现在没有任何表脱离这条约定**。

## 建表与迁移顺序

先建身份/版本/方案，再建 Experiment/Target，接着创建 Run、Attempt、Artifact、Trace、评测结论、Annotation、Import、Outbox/API幂等表。

**V8 起没有物理外键**：47 条外键被逐条 DROP，改由「前缀/唯一索引 + 服务层校验 + 集成测试」保证引用完整性。理由写在 V8 迁移与 06 文档里——物理外键把"写入顺序"变成一条隐性契约，而本系统的写入顺序由租约与条件更新决定，两者冲突时表现为难以复现的死锁与级联阻塞。代价是引用完整性不再由数据库兜底，因此每张表的索引必须能让服务层用**单条索引扫描**完成校验，且 `SchemaDictionaryIT` 逐条比对索引是否还在。

V3 没有"批次"和"Job"，所以不存在这两条建表依赖。取代它们的是**结论表的定位键**：`evaluation_results` 的 UNIQUE 是 `(run_id, evaluation_plan_item_id, eval_round)`，配合 `(evaluation_plan_version_id, evaluation_plan_item_id)` 的前缀索引，一次索引查找就能同时回答"这一轮的这一项有没有结论"和"这一项是否属于本轮方案版本"。

按仓库已有Flyway最大版本连续编号，推荐拆分身份配置、实验执行、轨迹与结论、人工与导入、可靠性辅助五组。新项目可把全部建表和最后补外键放在同一个按依赖排序的迁移集合。每个阶段完成后保证Flyway状态可验证，不能改写已执行迁移。

## 字段、约束与索引

以下PK均为id（`evaluation_batch_runs` 除外，见上）。索引分三类，声明时必须能说明属于哪一类：

1. **约束键**：主键与 UNIQUE，表达业务唯一性（如 `(experiment_id, batch_no)`、`(batch_id, run_id, evaluation_plan_item_id)`）；复合外键的被引用列必须有对应 UNIQUE。
2. **外键前缀索引**：每条外键都要有以约束列序列为左前缀的索引。本字典已逐条显式声明，**不依赖 InnoDB 隐式建索引**；TASK-002 必须用真实 DDL 验证"设计声明的索引 == 实际创建的索引"，不允许出现无法从字典追溯的索引。
3. **查询索引**：按已知读取路径追加（如 `(status, next_retry_at, created_at, id)`）。

三条去重规则：已由 UNIQUE/PK 以左前缀覆盖的列组合不再重复建索引；同一列组合不得既声明为 UNIQUE 又声明为普通索引；两条复合外键若索引列相同则合并为一条。当前字典中仅有 7 处索引与主键/唯一键同前缀（如 `evaluation_runs(id, active_attempt_id)`），都是复合外键无法并入主键导致的，已在各表说明原因。明确索引不等于已验证性能，TASK-012依据执行计划调整。

## agents

Agent身份，不持有运行密钥。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| code | VARCHAR(64) | 否 | - | 唯一业务标识，大小写敏感 |
| name | VARCHAR(128) | 否 | - | 名称 |
| description | TEXT | 是 | - | 说明 |
| agent_type | VARCHAR(32) | 否 | - | MOCK或CODING等注册类型，服务层白名单 |
| status | VARCHAR(32) | 否 | ACTIVE | 生命周期 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(code)。

查询索引：无额外查询索引。

CHECK：`status IN ('ACTIVE', 'ARCHIVED')`。

## agent_versions

发布后不可变的执行配置。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| agent_id | CHAR(26) | 否 | - | 所属Agent |
| version | INT | 否 | - | 从1递增 |
| runner_type | VARCHAR(32) | 否 | - | Runner种类 |
| config_json | JSON | 否 | - | 完整配置快照，仅含secretRef |
| config_hash | CHAR(64) | 否 | - | 规范化配置SHA256 |
| status | VARCHAR(32) | 否 | DRAFT | 版本状态 |
| published_at | DATETIME(3) | 是 | - | UTC发布时间 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(agent_id, version)。

查询索引：无额外查询索引。

CHECK：`version >= 1`；`runner_type IN ('MOCK', 'CODEX', 'CUSTOM')`；`status IN ('DRAFT', 'PUBLISHED', 'ARCHIVED')`。

外键：(agent_id) → agents(id)；RESTRICT。

## datasets

数据集身份。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| code | VARCHAR(64) | 否 | - | 唯一业务标识 |
| name | VARCHAR(128) | 否 | - | 名称 |
| description | TEXT | 是 | - | 说明 |
| status | VARCHAR(32) | 否 | ACTIVE | 生命周期 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(code)。

查询索引：无额外查询索引。

CHECK：`status IN ('ACTIVE', 'ARCHIVED')`。

## dataset_versions

发布后固定样本集合。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| dataset_id | CHAR(26) | 否 | - | 所属数据集 |
| version | INT | 否 | - | 版本序号 |
| status | VARCHAR(32) | 否 | DRAFT | 状态 |
| description | TEXT | 是 | - | 说明 |
| content_hash | CHAR(64) | 是 | - | 发布时生成，排序case_key后对完整样本集合求摘要 |
| published_at | DATETIME(3) | 是 | - | 发布时间 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(dataset_id, version)。

查询索引：无额外查询索引。

CHECK：`version >= 1`；`status IN ('DRAFT', 'PUBLISHED', 'ARCHIVED')`。

外键：(dataset_id) → datasets(id)；RESTRICT。

## dataset_cases

版本内样本身份。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| dataset_version_id | CHAR(26) | 否 | - | 所属版本 |
| case_key | VARCHAR(128) | 否 | - | 版本内稳定key，大小写敏感 |
| task_type | VARCHAR(32) | 否 | - | 任务类型，由注册表校验 |
| input_json | JSON | 否 | - | 规范化任务输入 |
| expected_json | JSON | 是 | - | 期望结果，未知时NULL |
| metadata_json | JSON | 是 | - | 标签与扩展信息，不存密钥 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(dataset_version_id, case_key)。

查询索引：无额外查询索引。

CHECK：无额外CHECK。

外键：(dataset_version_id) → dataset_versions(id)；RESTRICT。

## evaluator_definitions

算子实现与输入输出契约版本。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| evaluator_key | VARCHAR(64) | 否 | - | 算子稳定标识 |
| version | INT | 否 | - | 版本号 |
| display_name | VARCHAR(128) | 否 | - | 名称 |
| description | TEXT | 是 | - | 说明 |
| evaluator_type | VARCHAR(32) | 否 | - | 算子分类 |
| implementation_ref | VARCHAR(256) | 否 | - | 注册的实现及代码或镜像版本 |
| input_schema_json | JSON | 否 | - | 输入JSON Schema |
| output_schema_json | JSON | 否 | - | 输出JSON Schema |
| status | VARCHAR(32) | 否 | DRAFT | 版本状态 |
| published_at | DATETIME(3) | 是 | - | 发布时间 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(evaluator_key, version)。

查询索引：无额外查询索引。

CHECK：`version >= 1`；`evaluator_type IN ('RULE', 'TRACE', 'COST', 'TEST', 'LLM_JUDGE')`；`status IN ('DRAFT', 'PUBLISHED', 'ARCHIVED')`。

## evaluation_plans

评测方案身份。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| code | VARCHAR(64) | 否 | - | 唯一业务标识 |
| name | VARCHAR(128) | 否 | - | 名称 |
| description | TEXT | 是 | - | 说明 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(code)。

查询索引：无额外查询索引。

CHECK：无额外CHECK。

## evaluation_plan_versions

方案配置快照。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| plan_id | CHAR(26) | 否 | - | 所属方案 |
| version | INT | 否 | - | 版本号 |
| status | VARCHAR(32) | 否 | DRAFT | 版本状态 |
| config_json | JSON | 否 | - | 任务结果来源、门禁规则、重试与超时预算 |
| content_hash | CHAR(64) | 是 | - | 发布时完整方案摘要 |
| published_at | DATETIME(3) | 是 | - | 发布时间 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(plan_id, version)。

查询索引：无额外查询索引。

CHECK：`version >= 1`；`status IN ('DRAFT', 'PUBLISHED', 'ARCHIVED')`。

外键：(plan_id) → evaluation_plans(id)；RESTRICT。

## evaluation_plan_items

顺序执行的固定算子配置。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| plan_version_id | CHAR(26) | 否 | - | 所属方案版本 |
| evaluator_definition_id | CHAR(26) | 否 | - | 固定算子版本 |
| execution_order | INT | 否 | - | 从1递增且版本内唯一 |
| required | BOOLEAN | 否 | true | 影响技术完成，不等同于质量通过 |
| config_json | JSON | 否 | - | 算子参数与阈值，空配置用对象 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(plan_version_id, id)（供 Job 复合外键引用）；(plan_version_id, evaluator_definition_id)；(plan_version_id, execution_order)。

查询索引：(evaluator_definition_id)（外键前缀索引）。

CHECK：`execution_order >= 1`。

外键：(plan_version_id) → evaluation_plan_versions(id)；RESTRICT。

外键：(evaluator_definition_id) → evaluator_definitions(id)；RESTRICT。

## experiments

固定版本的实验。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| name | VARCHAR(128) | 否 | - | 名称 |
| description | TEXT | 是 | - | 说明 |
| mode | VARCHAR(32) | 否 | - | ONLINE或OFFLINE |
| dataset_version_id | CHAR(26) | 否 | - | 固定已发布样本版本 |
| evaluation_plan_version_id | CHAR(26) | 否 | - | 固定已发布方案版本 |
| status | VARCHAR(32) | 否 | DRAFT | 技术状态 |
| config_json | JSON | 否 | - | 运行预算等不可变提交快照 |
| expected_run_count | BIGINT | 否 | 0 | 开始时冻结的槽位总数 |
| started_at | DATETIME(3) | 是 | - | 首次开始 |
| finished_at | DATETIME(3) | 是 | - | 终态时间 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：除PK外无。

查询索引：(status, created_at, id)；(dataset_version_id)；(evaluation_plan_version_id)。后两条为外键前缀索引，显式声明以替代 InnoDB 隐式建索引。

CHECK：`expected_run_count >= 0`；`mode IN ('ONLINE', 'OFFLINE')`；`status IN ('DRAFT', 'QUEUED', 'RUNNING', 'COMPLETED', 'PARTIAL_FAILED', 'FAILED', 'CANCELLED')`。

外键：(dataset_version_id) → dataset_versions(id)；RESTRICT。

外键：(evaluation_plan_version_id) → evaluation_plan_versions(id)；RESTRICT。

## experiment_targets

在线/离线比较对象。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| experiment_id | CHAR(26) | 否 | - | 所属实验 |
| target_key | VARCHAR(64) | 否 | - | 实验内稳定标识 |
| display_name | VARCHAR(128) | 否 | - | 显示名称 |
| agent_version_id | CHAR(26) | 是 | - | 离线可空；在线必须已发布 |
| repeat_count | INT | 否 | 1 | 每个样本的重复观察数 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(experiment_id, target_key)；(experiment_id, id)。

查询索引：(agent_version_id)。`experiment_id` 已由唯一键 `(experiment_id, target_key)` 覆盖，不再重复建索引。

CHECK：`repeat_count >= 1`。

外键：(experiment_id) → experiments(id)；RESTRICT。

外键：(agent_version_id) → agent_versions(id)；RESTRICT。

## evaluation_runs

逻辑观察与最终接受输出。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| experiment_id | CHAR(26) | 否 | - | 所属实验 |
| experiment_target_id | CHAR(26) | 否 | - | 所属对象 |
| dataset_case_id | CHAR(26) | 否 | - | 固定样本；服务层校验属于实验版本 |
| repeat_index | INT | 否 | 1 | 逻辑重复编号，与Attempt不同 |
| import_batch_id | CHAR(26) | 是 | - | 首次创建此Run的批次 |
| mode | VARCHAR(32) | 否 | - | 须与实验相同 |
| status | VARCHAR(32) | 否 | PENDING | 技术状态 |
| eval_round | INT | 否 | 1 | 当前评测轮次；重评 +1，结论按轮次分开存 |
| evaluation_plan_version_id | CHAR(26) | 否 | - | 提交时冻结的方案版本；重评不会改它 |
| task_outcome | VARCHAR(32) | 否 | UNKNOWN | 业务任务结果 |
| source_system | VARCHAR(64) | 是 | - | 离线必填，在线可空 |
| source_record_id | VARCHAR(128) | 是 | - | 外部记录标识，成对出现 |
| source_record_hash | CHAR(64) | 是 | - | 原始规范化导入记录摘要 |
| trace_id | CHAR(32) | 是 | - | 合法OTel Trace ID；不能填ULID |
| external_trace_ref | VARCHAR(256) | 是 | - | 非OTel来源追踪引用 |
| output_json | JSON | 是 | - | 最终接受的规范化输出，小于等于64KiB |
| output_artifact_id | CHAR(26) | 是 | - | 较大输出引用，不与output_json同时有值 |
| usage_json | JSON | 是 | - | 最终观察用量、币种、来源与缺失标记 |
| observation_metadata_json | JSON | 否 | - | outputKnown、traceCoverage、outcomeSource与适配器版本等观测完整性 |
| attempt_count | INT | 否 | 0 | 已创建的执行尝试数 |
| active_attempt_id | CHAR(26) | 是 | - | 当前唯一执行尝试 |
| accepted_attempt_id | CHAR(26) | 是 | - | 最终被接受尝试；离线为空 |
| next_retry_at | DATETIME(3) | 是 | - | 再次可领取时间 |
| sealed_at | DATETIME(3) | 是 | - | 执行数据封口时间 |
| started_at | DATETIME(3) | 是 | - | 开始时间 |
| finished_at | DATETIME(3) | 是 | - | 技术终态时间 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(experiment_target_id, dataset_case_id, repeat_index)；(experiment_id, experiment_target_id, source_system, source_record_id)；(id, experiment_id)（供批次登记表复合外键引用，用于强制 Run 与批次同实验）。

查询索引：(experiment_id, status)；(status, next_retry_at, created_at, id)；(dataset_case_id)；(created_at, id)；(trace_id)；(id, active_attempt_id)；(id, accepted_attempt_id)；(output_artifact_id)；(import_batch_id)。`(id, active_attempt_id)` 与 `(id, accepted_attempt_id)` 只是两条复合外键的前缀索引，无法并入主键，且各自守护不同不变量（当前尝试 / 已接受尝试），不合并。

CHECK：`repeat_index >= 1`；`attempt_count >= 0`；`(source_system IS NULL) = (source_record_id IS NULL)`；`output_json IS NULL OR output_artifact_id IS NULL`（输出要么内联、要么落 Artifact，不能同时给）；`mode IN ('ONLINE', 'OFFLINE')`；`task_outcome IN ('UNKNOWN', 'SUCCESS', 'FAILURE', 'NOT_APPLICABLE')`；`status IN ('PENDING', 'QUEUED', 'RUNNING', 'EVALUATING', 'COMPLETED', 'FAILED', 'TIMED_OUT', 'CANCELLED')`。

外键：(experiment_id) → experiments(id)；RESTRICT。

外键：(experiment_id, experiment_target_id) → experiment_targets(experiment_id, id)；RESTRICT。

外键：(dataset_case_id) → dataset_cases(id)；RESTRICT。

外键：(id, active_attempt_id) → run_attempts(run_id, id)；RESTRICT。可空列，勾选 optional：NULL 表示当前没有进行中的尝试，非空时必须属于本 Run。

外键：(id, accepted_attempt_id) → run_attempts(run_id, id)；RESTRICT。可空列，勾选 optional：离线 Run 与未封口 Run 没有接受尝试。

外键：(output_artifact_id) → artifacts(id)；RESTRICT。

外键：(import_batch_id) → import_batches(id)；RESTRICT。

## run_attempts

每次执行尝试；失败重试保留历史。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| run_id | CHAR(26) | 否 | - | 逻辑Run |
| attempt_no | INT | 否 | - | 单调递增 |
| worker_id | VARCHAR(128) | 否 | - | Worker实例标识 |
| status | VARCHAR(32) | 否 | RUNNING | 尝试状态 |
| lease_token_hash | CHAR(64) | 否 | - | 随机Token摘要，不存明文 |
| lease_until | DATETIME(3) | 否 | - | 数据库UTC租约截止 |
| deadline_at | DATETIME(3) | 否 | - | 硬截止，续租不得越过 |
| completion_hash | CHAR(64) | 是 | - | 完成回调的规范化摘要，支持重放 |
| output_json | JSON | 是 | - | 尝试输出，失败亦可留存 |
| output_artifact_id | CHAR(26) | 是 | - | 大输出附件 |
| usage_json | JSON | 是 | - | 本尝试用量，包括重试成本 |
| started_at | DATETIME(3) | 否 | - | 领取时间 |
| finished_at | DATETIME(3) | 是 | - | 结束时间 |
| error_code | VARCHAR(64) | 是 | - | 结构化错误码 |
| error_message | VARCHAR(1024) | 是 | - | 已脱敏错误摘要 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(run_id, attempt_no)；(run_id, id)。

查询索引：(status, lease_until)；(output_artifact_id)（外键前缀索引）。

CHECK：`attempt_no >= 1`；`status IN ('RUNNING', 'COMPLETED', 'FAILED', 'TIMED_OUT', 'CANCELLED')`。

外键：(run_id) → evaluation_runs(id)；RESTRICT。

外键：(output_artifact_id) → artifacts(id)；RESTRICT。

## artifacts

对象存储元数据，可先上传后关联Run。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| run_id | CHAR(26) | 是 | - | 导入原文件可为空 |
| artifact_type | VARCHAR(32) | 否 | - | IMPORT_FILE/OUTPUT/STDOUT/EVIDENCE等注册类型 |
| storage_provider | VARCHAR(32) | 否 | - | 对象存储注册名 |
| object_key | VARCHAR(512) | 否 | - | 内部对象路径，不含签名URL |
| content_type | VARCHAR(128) | 否 | - | MIME类型 |
| size_bytes | BIGINT | 否 | - | 服务端校验长度 |
| sha256 | CHAR(64) | 否 | - | 服务端校验SHA256 |
| status | VARCHAR(32) | 否 | READY | 只在字节检查通过后创建READY记录 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |

唯一约束：除PK外无。

查询索引：(run_id)。

CHECK：`size_bytes >= 0`；`status IN ('READY', 'DELETED')`。

外键：(run_id) → evaluation_runs(id)；RESTRICT。

## trace_events

规范化、追加式轨迹事件。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| event_id | CHAR(26) | 否 | - | 全局幂等ULID；消息重放必须稳定 |
| run_id | CHAR(26) | 否 | - | 所属Run |
| run_attempt_id | CHAR(26) | 是 | - | 在线必须指向其执行尝试，离线可空 |
| source_event_id | VARCHAR(128) | 是 | - | 上游稳定标识 |
| event_hash | CHAR(64) | 否 | - | 事件规范化SHA256，用于同ID异载荷冲突 |
| trace_id | CHAR(32) | 是 | - | 合法32位小写十六进制非零 |
| span_id | CHAR(16) | 是 | - | 合法16位小写十六进制非零 |
| parent_span_id | CHAR(16) | 是 | - | 父span，可缺失 |
| sequence_no | BIGINT | 是 | - | 来源顺序，可重复，不作唯一键 |
| event_type | VARCHAR(64) | 否 | - | 见事件契约注册表 |
| occurred_at | DATETIME(3) | 否 | - | UTC事件发生时间 |
| payload_json | JSON | 否 | - | 脱敏载荷，单事件上限64KiB |
| artifact_id | CHAR(26) | 是 | - | 大对象引用 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |

唯一约束：(event_id)。

查询索引：(run_id, occurred_at, id)；(trace_id)；(run_id, event_type)；(run_attempt_id, sequence_no, id)；(run_id, run_attempt_id)；(artifact_id)。第四条按尝试读轨迹；`(run_id, run_attempt_id)` 与 `(artifact_id)` 是外键前缀索引。

CHECK：`sequence_no IS NULL OR sequence_no >= 0`。

外键：(run_id) → evaluation_runs(id)；RESTRICT。

外键：(run_id, run_attempt_id) → run_attempts(run_id, id)；RESTRICT。可空列，勾选 optional：离线轨迹没有执行尝试。

外键：(artifact_id) → artifacts(id)；RESTRICT。

## evaluation_results

一条结论：某个 Run 的某个方案项在某一轮的结果。

V3 把评测并进执行之后，这张表的定位键从"Job"换成了 **`(run_id, evaluation_plan_item_id, eval_round)`**：
批次、Job、JobAttempt 三个概念都不存在了，结论直接挂在 Run 上。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| run_id | CHAR(26) | 否 | - | 所属 Run（也是归属实验的唯一来源） |
| evaluation_plan_item_id | CHAR(26) | 否 | - | 方案项 |
| eval_round | INT | 否 | 1 | 第几轮；重评只在这里 +1，历史轮次原样保留 |
| evaluation_plan_version_id | CHAR(26) | 否 | - | 产生这条结论的方案版本快照 |
| run_attempt_id | CHAR(26) | 是 | - | 产生结果的合法尝试；纯评测任务可能为空 |
| verdict | VARCHAR(32) | 否 | - | 质量结论 |
| score | DECIMAL(6,5) | 是 | - | 0 到 1，可空；超精度由服务端拒绝 |
| reason | TEXT | 是 | - | 简要解释 |
| evidence_json | JSON | 是 | - | 事件或附件引用 |
| result_json | JSON | 否 | - | 完整结果，含缺失原因和实现信息 |
| generated_by | VARCHAR(32) | 否 | - | 生成来源；必须与算子类型一致 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |

唯一约束：`(run_id, evaluation_plan_item_id, eval_round)`。
三列缺一不可：少了 `eval_round` 就是"重评覆盖历史"，少了 `evaluation_plan_item_id`
就是"同一轮里同一个方案项存了两份"——两种损坏在页面上都表现为"数据看着正常"。
索引：随唯一键创建；另按 `(evaluation_plan_item_id)` 支撑按算子统计。

CHECK：`eval_round >= 1`；`score IS NULL OR (score >= 0 AND score <= 1)`；
`verdict IN ('PASS', 'FAIL', 'INDETERMINATE', 'NOT_APPLICABLE')`；
`generated_by IN ('RULE', 'TEST', 'LLM', 'MOCK')`。

**没有 `experiment_id`**：归属只通过 `run_id` 表达。多存一份实验 ID 就多一个
可能与 Run 不一致的冗余字段，而"这条结论属于哪个实验"永远应当由 Run 回答。

## annotation_tasks

人工复核当前状态。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| run_id | CHAR(26) | 否 | - | 复核对象 |
| evaluation_plan_item_id | CHAR(26) | 是 | - | 可针对单个方案项；空表示整轮主导结论 |
| eval_round | INT | 否 | 1 | 复核的是哪一轮；人工结论只覆盖同轮次的自动结论 |
| status | VARCHAR(32) | 否 | PENDING | 标注状态 |
| assignee_id | VARCHAR(128) | 是 | - | 测试身份或未来用户ID，不建虚假users外键 |
| claimed_at | DATETIME(3) | 是 | - | 领取时间 |
| submitted_at | DATETIME(3) | 是 | - | 提交时间 |
| reviewed_at | DATETIME(3) | 是 | - | 审核时间 |
| version | BIGINT | 否 | 0 | 乐观锁版本 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：除PK外无。

索引：`(status, created_at, id)`；`(run_id, evaluation_plan_item_id, eval_round)`。

CHECK：`version >= 0`；`status IN ('PENDING', 'CLAIMED', 'SUBMITTED', 'REVIEWED', 'RETURNED', 'CANCELLED')`；`eval_round >= 1`。

**`eval_round` 必须参与复核语义**：不按轮次过滤会让第 1 轮的人工判定覆盖第 2 轮的
机器结论，报告读者会以为最新分也是人判的。

## annotation_records

追加式人工操作历史。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| annotation_task_id | CHAR(26) | 否 | - | 所属任务 |
| operator_id | VARCHAR(128) | 否 | - | 操作者 |
| action | VARCHAR(32) | 否 | - | CLAIM/SUBMIT/REVIEW/RETURN/CANCEL |
| verdict | VARCHAR(32) | 是 | - | 提交或审核的质量判断 |
| failure_category | VARCHAR(64) | 是 | - | 归因注册分类，允许OTHER |
| reason | TEXT | 是 | - | 解释 |
| evidence_json | JSON | 是 | - | 事件、附件及标注证据 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |

唯一约束：除PK外无。

查询索引：(annotation_task_id, created_at, id)。

CHECK：`action IN ('CLAIM', 'SUBMIT', 'REVIEW', 'RETURN', 'CANCEL')`；`verdict IN ('PASS', 'FAIL', 'INDETERMINATE', 'NOT_APPLICABLE')`。

外键：(annotation_task_id) → annotation_tasks(id)；RESTRICT。

## import_batches

导入文件与进度，恢复时锁批次行。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| import_type | VARCHAR(32) | 否 | - | DATASET_CASES或OFFLINE_RUNS |
| dataset_version_id | CHAR(26) | 否 | - | 样本导入为草稿；轨迹导入为已发布 |
| experiment_id | CHAR(26) | 是 | - | OFFLINE_RUNS必须有OFFLINE草稿实验 |
| file_artifact_id | CHAR(26) | 否 | - | 校验过的原文件 |
| status | VARCHAR(32) | 否 | PENDING | 批次技术状态 |
| total_count | BIGINT | 否 | 0 | 完成扫描后确定非空物理行数 |
| success_count | BIGINT | 否 | 0 | 含幂等复用行 |
| failed_count | BIGINT | 否 | 0 | 错误行数 |
| duplicate_count | BIGINT | 否 | 0 | 成功行中的幂等复用子集 |
| last_line_no | BIGINT | 否 | 0 | 最后提交的连续物理行号 |
| started_at | DATETIME(3) | 是 | - | 开始时间 |
| finished_at | DATETIME(3) | 是 | - | 结束时间 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：除PK外无。

查询索引：(experiment_id, status)；(status, created_at, id)；(dataset_version_id)；(file_artifact_id)。后两条为外键前缀索引。

CHECK：`total_count >= 0`；`success_count >= 0`；`failed_count >= 0`；`duplicate_count >= 0`；`duplicate_count <= success_count`；`last_line_no >= 0`；`import_type IN ('DATASET_CASES', 'OFFLINE_RUNS')`；`status IN ('PENDING', 'RUNNING', 'COMPLETED', 'PARTIAL_FAILED', 'FAILED', 'CANCELLED')`。

外键：(dataset_version_id) → dataset_versions(id)；RESTRICT。

外键：(experiment_id) → experiments(id)；RESTRICT。

外键：(file_artifact_id) → artifacts(id)；RESTRICT。

## import_records

每行导入回执，确保重放不重复计数。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| batch_id | CHAR(26) | 否 | - | 批次 |
| line_no | BIGINT | 否 | - | 从1开始的物理行号；空行不建回执 |
| record_hash | CHAR(64) | 否 | - | 原始行字节SHA256，不持有原文 |
| status | VARCHAR(32) | 否 | - | IMPORTED/REUSED/REJECTED |
| dataset_case_id | CHAR(26) | 是 | - | 成功时对应样本 |
| run_id | CHAR(26) | 是 | - | 历史运行导入时对应Run |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |

唯一约束：(batch_id, line_no)。

查询索引：(dataset_case_id)；(run_id)。均为外键前缀索引；`batch_id` 已由唯一键 `(batch_id, line_no)` 覆盖。

CHECK：`line_no >= 1`；`status IN ('IMPORTED', 'REUSED', 'REJECTED')`。

外键：(batch_id) → import_batches(id)；RESTRICT。

外键：(dataset_case_id) → dataset_cases(id)；RESTRICT。

外键：(run_id) → evaluation_runs(id)；RESTRICT。

## import_errors

脱敏错误定位，不存原始敏感行。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| batch_id | CHAR(26) | 否 | - | 所属批次 |
| line_no | BIGINT | 否 | - | 物理行号 |
| error_code | VARCHAR(64) | 否 | - | 结构化原因 |
| error_message | VARCHAR(1024) | 否 | - | 脱敏字段级摘要 |
| record_hash | CHAR(64) | 否 | - | 原始行SHA256 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |

唯一约束：(batch_id, line_no)。

查询索引：无额外查询索引。

CHECK：`line_no >= 1`。

外键：(batch_id) → import_batches(id)；RESTRICT。

## outbox_events

事务消息，TASK-002建表，TASK-011实现发布。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| aggregate_type | VARCHAR(64) | 否 | - | 聚合类型 |
| aggregate_id | CHAR(26) | 否 | - | 多态聚合ID，服务层校验，无虚假多态外键 |
| event_type | VARCHAR(64) | 否 | - | 事件类型 |
| event_version | INT | 否 | 1 | 信封版本 |
| payload_json | JSON | 否 | - | 完整稳定信封，不含正文与密钥 |
| status | VARCHAR(32) | 否 | PENDING | 发布状态 |
| retry_count | INT | 否 | 0 | 发布重试次数 |
| next_retry_at | DATETIME(3) | 是 | - | 下次发布时间 |
| publisher_id | VARCHAR(128) | 是 | - | 当前发布器 |
| lease_until | DATETIME(3) | 是 | - | 发布领取租约 |
| claim_token_hash | CHAR(64) | 是 | - | 发布领取隔离令牌摘要 |
| published_at | DATETIME(3) | 是 | - | 确认发布时间 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：除PK外无。

查询索引：(status, next_retry_at, created_at, id)。

CHECK：`event_version >= 1`；`retry_count >= 0`；`status IN ('PENDING', 'PUBLISHED', 'FAILED')`。

## ~~inbox_events~~（V2 已删除）

通知去重记录，TASK-011 启用，**V2 Step 4 由 `V8__drop_foreign_keys_and_inbox_v2.sql` 删除**。

删除理由：去重的目的从来不是"这条消息见过"，而是"这个副作用不重复发生"。
副作用入口是 `claim-one` —— 一条带全部条件的 UPDATE，同一条消息第二次来只影响 0 行。
把去重放在副作用入口比放在消息入口更可靠，也省掉每条消息一次 HTTP 往返：

* 消息投递两次时，第一次抢到 Run，第二次拿到 409，副作用不会发生第二次；
* 消费者崩溃导致的重投同理，不需要任何额外表来记账；
* 曾经靠 `(consumer_name, event_id)` 唯一键实现的"异内容检测"随表一起消失——
  它在 V1 里能发现"同 ID 不同正文"的数据损坏，但那份收益抵不上它带来的
  "后端抖一下、唤醒就变成待重试"的代价（登记发生在 claim 之前，见
  `repopilot-worker/app/consumer.py` 的模块注释）。

原表结构（6 列：`id` / `consumer_name` / `event_id` / `payload_hash` /
`processed_at` / `created_at`，唯一键 `(consumer_name, event_id)`）保留在此仅供
追查历史迁移；`V6__reliability_helpers.sql` 里仍有它的建表语句，那是历史，不改。

## api_idempotency_keys

创建与状态动作的请求幂等。

| 字段 | 类型 | 可空 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| id | CHAR(26) | 否 | - | 应用层生成ULID，ascii_bin |
| scope | VARCHAR(160) | 否 | - | 身份+操作+资源范围的规范化摘要标识 |
| idempotency_key | VARCHAR(128) | 否 | - | 调用者提供的请求标识 |
| request_hash | CHAR(64) | 否 | - | 规范化正文摘要 |
| resource_type | VARCHAR(64) | 否 | - | 已创建或已操作资源类型 |
| resource_id | CHAR(26) | 否 | - | 结果资源ID，多态无直接外键 |
| http_status | INT | 否 | - | 原始成功响应状态 |
| response_json | JSON | 否 | - | 原始成功响应data，返回时使用当前requestId |
| expires_at | DATETIME(3) | 否 | - | 至少7天，业务唯一键永久生效 |
| created_at | DATETIME(3) | 否 | - | UTC创建时间 |
| updated_at | DATETIME(3) | 否 | - | UTC更新时间 |

唯一约束：(scope, idempotency_key)。

查询索引：(expires_at)。

CHECK：无额外CHECK。


## 实体与映射

每表一个持久化Entity，JSON使用Jackson JsonNode及统一TypeHandler；解析失败抛异常。CHAR去空格规则必须明确，ULID始终26位。不要让数据库排序规则自动更改业务标识。时间精度按毫秒截断，测试非UTC JVM/连接配置，禁止偷偷转为服务器本地时间。

`evaluation_runs.evaluation_plan_version_id` 是 Run 封口时由服务层从实验复制的**方案版本快照**，不允许后续更新——它决定这一轮该用哪些算子，事后跟着实验配置漂移会让历史结论无法解释。

`evaluation_results` 刻意**不**带 `experiment_id`：Run 已经唯一属于一个实验，多存一列要么靠外键保证一致（V8 起没有外键），要么靠服务层每次写入都记得复制——后者迟早会写入一个跨实验的值，而且从任何一张表都看不出矛盾。要按实验筛选走 `evaluation_runs.experiment_id` 的索引连接。

Mapper只提供当前任务所需的基础读写，不一次性开放任意状态更新。后续领取和完成必须采用条件更新并检查影响行数，或锁行后变更。Entity不作为API响应。

## 版本归档语义（TASK-003 裁决）

三类配置版本表（`agent_versions` / `dataset_versions` / `evaluation_plan_versions`）的 `status` 均含 `ARCHIVED`。
2026-10-18 裁决允许 `DRAFT→ARCHIVED`，用于丢弃建错的草稿。归档在数据库层的表达只有 `status` 与 `updated_at`：

- **不新增 `archived_at` / `archive_reason` 列**：V1 以 `updated_at` 记录归档时刻；若后续审计需要独立字段，
  走 `V8` 迁移（按 `AGENTS.md` §7 流程），**不改 V2–V7**。
- **"归档后不可修改、不可发布"** 是应用层规则（状态机 + 条件更新），数据库 CHECK 无法表达"状态转换的时间先后"。
- **"不可被新实验引用"** 需要跨表判断（`experiments.dataset_version_id` → `dataset_versions.status`），
  MySQL 的 CHECK 不能跨表，因此由创建实验的事务内校验保证，集成用例 I24 覆盖。
  不要为这条规则加触发器——本项目的约束分工是"跨行规则由 Java 事务校验"。
- 归档是**逻辑终态**，不物理删除：历史报告、历史实验仍需读到这些版本的元数据与样本。

## 必须在真实MySQL验证

空库迁移、重复版本/样本/Run槽位/Attempt/eventId/结论定位键、非法score与状态、nullable离线AgentVersion、同Case不同Target/重复编号多个Run、UTC与JSON往返。轮次语义另外验证：同一 `(run_id, plan_item_id, eval_round)` 重复结论被 UNIQUE 拒绝；同一 Run 的同方案项在不同 `eval_round` 可各有一条结论；`eval_round >= 1` 由 CHECK 兜住；`evaluation_results` 不带 `experiment_id`；被删除的四张批次/Job 表不得残留于任何迁移。索引验收：导出 `information_schema.STATISTICS` 与设计字典逐表比对，确认每条前缀/唯一索引都在、无多余隐式索引。V8 起没有物理外键，所以"非法外键被拒绝"这一条改为验证**服务层校验确实拦住了跨实验引用**（`SchemaDictionaryIT.noPhysicalForeignKeyShouldRemain` 反向确认 `information_schema` 里一条都不剩）。服务层测试另外覆盖在线AgentVersion必填、跨实验Case归属和发布不可变；不能把服务规则说成数据库CHECK已完成。

`SchemaDictionaryIT` 把上面这些逐列、逐索引、逐 CHECK 与 `docs/architecture/database-schema.json` 比对——改表不同步改字典，它会红。
