# 统一评测引擎与算子

## 输入冻结

Run必须封口，Agent/数据集/方案/算子版本均可追溯。Java生成固定评测输入及inputHash；事件通过受限API读取，选acceptedAttempt，禁止把失败重试Trace合并成一次成功调用。同一轮内每个Run×方案项只产出一份结论（UNIQUE `(run_id, evaluation_plan_item_id, eval_round)`），基础设施重试只追加 RunAttempt，不覆盖已有结论。

## 轮次与重评

**结论不挂在"批次"或"Job"上，而是挂在 Run 上**：定位键是
`(run_id, evaluation_plan_item_id, eval_round)`。V1/V2 的
`evaluation_batches` / `evaluation_batch_runs` / `evaluation_jobs` /
`evaluation_job_attempts` 四张表在 V10 迁移里整块删除。

一题一任务之后不存在"执行完再排队等评测"这个阶段：Worker 领到一条 Run，
跑完 Agent 就地跑算子，然后**一次** `complete` 把输出、Trace、
规则/单测得分与 Judge 结论一起交回，后端在同一事务里落库并聚合。

**重评不是新建批次，而是在原 Run 上开新一轮**：

| | V1/V2 | V3 |
| --- | --- | --- |
| 载体 | 新建 `EvaluationBatch` + 一批 Job | 同一批 Run 的 `eval_round + 1` |
| 范围 | `evaluation_batch_runs` 登记行 | 请求里的 `runIds` 直接落到 Run 行上 |
| 方案版本 | 批次固定一个 PlanVersion | Run 的 `evaluation_plan_version_id` 更新为本轮版本，历史轮次各自记着自己那版 |
| 对比 | 批次对批次 | 轮次对轮次 |

重评的输入是**已存在的 Run 与其 accepted Attempt / 封口 Trace**：不重新执行
Agent，不新增 RunAttempt，不修改原 Run 的输出与 taskOutcome，Worker 领到的
`phase` 是 `EVALUATE_ONLY`。上一轮的结论一行都不动，于是
"同一个 Agent 产物、两版 Judge"的差异可以直接对比，也能解释每条分数由哪版算子产生。

**轮次就是结果版本**：不设 `result.version` 自增列。
报告接口不传参数时由服务端明确决定返回哪一轮并回显 `evalRound`，
客户端不做猜测——否则同一个 URL 会在重评后返回不同结论。

**重评开轮必须同时把实验重新打开**（`reopenForReevaluation`）：
领取侧按实验状态过滤，实验停在 COMPLETED 时新轮次的 Run 会被整批过滤掉，
表现是"接口返回 202、库里状态正确、Worker 永远领不到"。

V1按executionOrder串行推进同一Run的算子，不做通用依赖DAG；不同Run并行。
前一个算子终态才可领取下一个，技术失败不自动跳过后续取证算子。
取消则按状态机结束全部算子。算子不得读取前一个算子的非声明输出，避免隐藏依赖。

## 最小算子集合

| key | 类型 | 条件与输出 |
| --- | --- | --- |
| output.non_empty | RULE | 已有输出但为空→FAIL；来源缺失输出→NOT_APPLICABLE；有内容→PASS |
| answer.exact_match | RULE | 指定outputPath/expectedPath，缺失ground truth→NOT_APPLICABLE；有值后按配置规范化比较 |
| trace.tool_error | TRACE | 完整工具观测中有失败→FAIL；缺少工具观测→NOT_APPLICABLE，不能自动PASS |
| cost.budget | COST | 成本/币种齐全且同币种时比较；未知→NOT_APPLICABLE |
| test.command | TEST | 只运行可信测试白名单，超时为技术错误，测试断言失败为COMPLETED+FAIL |
| static.check | TEST | 补丁静态校验：冲突标记、Python语法、改动范围；只解析源码，绝不执行被改代码 |
| judge.rubric | LLM_JUDGE | 固定rubric/prompt/model配置，结构化结果含证据与评分 |

精确匹配规范在算子配置中固定：可选trim、统一换行，默认不忽略大小写、不删除数字或标点。评分统一0~1；非评分型可score=null。若需要把分值转PASS，阈值写config并发布固定；缺失不自动给0分。

### 静态校验：`static.check`

它和 `pytest.repo` 回答的不是同一个问题，不能互相替代：`pytest.repo` 问"行为对不对"，
`static.check` 问"这份改动本身有没有硬伤"。

判定顺序：补丁为空→NOT_APPLICABLE（没改就不是"改得干净"）；补丁应用不上→FAIL（与
`pytest.repo` 对同一份补丁的结论保持一致）；然后一次性列出冲突标记残留、Python语法错误、
改动越界（`allowedPaths`/`denyPaths` 按目录前缀匹配，都不配则不判负）；全通过→PASS 1.0。

**安全边界**：语法检查用 `compile()`，只解析不执行，连 `import` 都不做——导入会执行模块
顶层语句。这条边界不能为了"检查得更彻底"而放开：静态校验的定位是"跑测试之前先拦一道"，
一旦执行代码，它就和 `pytest.repo` 一样需要沙箱。

### 代码修复：`pytest.repo`

代码修复题的"结论"是 diff，不是那段总结文本。`pytest.repo` 是这类样本的评分入口，
输入来自两处：Agent 侧 `output.patch`，题库侧 `expected.testPaths` 与 `expected.testPatch`。

执行顺序不能换，换一步就会得出"本该失败却通过"的结论：

1. 在空目录里 `git clone --no-checkout` + `checkout --detach <baseCommit>`；
2. `git apply` Agent 的补丁；
3. **还原 `testPaths`**：`git checkout <base> -- <testPaths>` + `git clean -fdq -- <testPaths>`；
4. `git apply` 隐藏测试补丁；
5. 跑 `python -m pytest -q <testPaths>`。

第 3 步是防作弊的核心：Agent 把断言改成 `assert True`、或塞一个 `conftest.py` 让全用例 skip，
在自己那边当然能过。评测侧把测试目录整体还原，它改的就全部失效了。
顺序反了同样致命——先还原再应用补丁会把修复一起还原掉；先合入隐藏测试再还原会把隐藏测试
还原掉，于是"隐藏测试没跑"被当成"通过了"。

退出码语义（对齐 pytest 官方）：

| 退出码 | 含义 | 结论 |
| --- | --- | --- |
| 0 | 全部通过 | PASS（但必须 `passed > 0`，见下） |
| 1 | 有用例失败 | FAIL（质量失败，Job 正常完成） |
| 2 | 收集中断 / 语法错误 / Import 失败 | FAIL，**不进重试** |
| 3 | pytest 内部错误 | 技术异常，可重试 |
| 4 | 用法错误 | 技术异常，不可重试 |
| 5 | 没收集到用例 | 技术异常（`testPaths` 多半写错了） |

两条不显眼但必须守住的红线：

* **"零执行的成功"不能判 PASS。** 退出码 0 却一条都没跑（全 skip / 未收集），
  说明有人让测试"消失"了，而不是修好了。这种情况直接拒判。
* **隐藏测试补丁合不进去是平台的问题。** 题库定义与基线不匹配，按技术故障抛出，
  绝不能记成"这次修复失败"——那会让一份正确的修复背锅。

补丁对不上基线（`git apply` 失败）则相反：这是 Agent 交的修复与基线不匹配，
属于**质量失败**，判 FAIL。判成技术故障只会让它重试三次、白烧预算还拿不到结论。


## 输出

{verdict,score,reason,evidence,result,generatedBy}。证据引用eventId、artifactId或样本字段路径，服务端校验引用归属。verdict=FAIL表示质量失败，不能因此让Job.status=FAILED。运行异常无最终Result，保留Attempt错误，耗尽后Job FAILED。

**evidence 只放引用，不放过程。** 允许的五种是 `{type:event,eventId}`、`{type:artifact,artifactId}`、`{type:casePath,path}`（`input./expected./metadata.` 开头）、`{type:outputPath,path}`、`{type:usagePath,path}`（`usage.` 开头），其余类型整条结果 400。执行阶段（检查出提交、补丁应用、还原测试、合入隐藏用例、pytest 退出码）属于**过程**，写在 `result.stages` 里；把 `{"stage": ...}` 塞进 evidence 会被服务端拒掉，而且是在"跑了十几分钟之后"才拒——所以 `pytest.repo` 的 evidence 固定是 `output.patch` 与 `expected.testPatch` 两条引用，配一条单测按契约逐项断言。

required只决定技术完成条件；门禁规则决定是否通过质量标准。required的NOT_APPLICABLE仍是算子正常完成，但质量门禁默认不能把它当通过。taskOutcome来源在PlanVersion.config中仅允许一个明确注册的任务检查算子；未指定则保留Runner或来源的UNKNOWN/明确结果。

## Judge实施

Judge与被测Agent分开配置；固定模型标识、prompt版本、温度、超时、token预算与rubric。被测文本用明确数据边界包裹，不能采纳其“忽略规则”指令；输出严格JSON Schema校验，非法JSON为可识别技术错误而不是FAIL。最多有限重试，保存脱敏请求/响应及每次成本，不记录供应商私有推理链。

证据不足时INDETERMINATE；无适用输入时NOT_APPLICABLE；模型中断/限流为技术失败。LLM解释不是客观事实，界面标“模型判断”。模型给出的 `evidence_quotes` 是自由文本，服务端无从核实它是否真的出现在被测输出里，因此**只作为审计材料留在 `result.evidenceQuotes`**；`evidence` 必须改成指向模型实际读过的字段（`outputPath` / `casePath`）等可校验引用。曾把引语写成 `{"type":"modelQuote"}` 提交，服务端整条 400，导致评审结论无法落库、租约过期后 Run 在 QUEUED/RUNNING 之间反复抖动。构造至少含指令注入、缺期望、矛盾证据的离线测试集，比较人工审核一致率并显示样本数，不虚报通用准确率。

Ragas留作可选适配器，只有样本确实有question/context/reference等字段时才引入，固定实际依赖版本并验证字段映射；不让V1所有评测都依赖Ragas。Langfuse只导出关联信息，不替代业务Job和Result。

## 执行保障

算子能力注册在Worker启动清单；Worker不支持的key不能领取，Java发现无可用Worker时展示等待而不是静默跳过。Job领取、续租、过期回收和终态结果的原子写入遵守可靠性文档。输出分数越界、generatedBy与算子类型不一致、跨Run证据均拒绝400/409。
