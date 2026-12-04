# 本机端到端实跑记录：轨迹 → 评测 → 结果（2026-11-02）

目的：不靠文档与设计说明，用真实进程把「配置 → 实验 → Run 执行 → 轨迹封口 → 算子评测 → 结论落库」
跑一遍，据此回答轨迹事件、CLI Runner、Artifact、Token Usage、Judge 复用五个问题。

## 1. 实际环境与拓扑

| 组件 | 实际形态 |
| --- | --- |
| OS | Windows 10，Git Bash |
| MySQL | 本机隔离实例 `8.0.22`，`127.0.0.1:13306`，库 `repopilot_demo`（空库起，Flyway 迁到 V7，**28 张业务表**） |
| 后端 | `./mvnw spring-boot:run`，`SERVER_PORT=18080`（8080 被系统占用） |
| Worker | `uvicorn app.main:app --port 8000`，`WORKER_CAPABILITIES=RUN:MOCK + 5 个 EVAL`，`WORKER_JUDGE_PROVIDER=stub` |
| RabbitMQ | **未运行**（Docker Desktop 未启动，沙箱禁止代启 `wsl.exe`）。后端 outbox 每轮跳过发布并保留事件，不影响 Run/评测链路 |
| 对象存储 | `local`（`var/storage`），未用 MinIO |
| Redis | **未运行**。`WORKER_RATE_LIMIT_ENABLED` 默认 `true`，Judge 因此被限流拒绝（见 §5 问题 2） |

## 2. 实际执行与结果

驱动方式：`tools/demo-task-003.sh` 建配置 → 自建脚本建实验 → 反复 `POST /worker/run-once`，
**由 Worker 自己领取并执行 Run、领取并执行评测 Job**（不是脚本伪造 verdict）。

| 实验 | 算子（方案项） | 结果 |
| --- | --- | --- |
| `01M6DDMK0MJ1RC8HQV2VEK14F2` | output.non_empty / answer.exact_match / judge.rubric | 3 Run × 3 算子 = **9 条结论，全部 PASS** |
| `01M6DDS5PC886A139ADCE1BHHM`（对照） | 同上，但 case-2 的 `expected.answer` 故意写错 | 9 条结论：case-2 的 `answer.exact_match` = **FAIL / 0.0 / 「与期望值不一致」**，其余 PASS |

对照实验证明链路**真的在判**，不是全绿自证：同一个 Run 内 `output.non_empty` 仍 PASS（输出确实非空），
只有比对真值的算子判 FAIL。

单 Run 实际观测（`run-events.json`）：

```
RUN_STARTED → MODEL_REQUEST → MODEL_RESPONSE → OUTPUT_PRODUCED → RUN_COMPLETED   （5 条）
output:  {"mock":true,"answer":"mock answer for case-1",...}
usage:   {"costUsd":0.0,"totalTokens":12}
observationMetadata: {"outcomeSource":"RUNNER_REPORTED","traceCoverage":"EVENT_MANIFEST_ONLY","adapterVersion":"worker-protocol/1"}
```

全库统计：`trace_events` 共 **160 条**，出现过的 `event_type` 只有 5 种
（RUN_STARTED / MODEL_REQUEST / MODEL_RESPONSE / OUTPUT_PRODUCED / RUN_COMPLETED）；
`artifacts` 12 条 = 1 条 `IMPORT_FILE` + 11 条 `OUTPUT`。

## 3. 原始结果文件

全部在 `tmp/e2e-demo/`（未提交，可随时删）：

| 文件 | 内容 |
| --- | --- |
| `experiment.json` / `runs.json` | 对照实验详情与 3 个 Run 列表（真实接口返回） |
| `run-detail.json` | 单个 Run：状态、output、usage、attempts、封口时间、traceEventCount |
| `run-events.json` | 该 Run 的 5 条封口轨迹事件（含 eventId / sequenceNo / payload） |
| `run-evaljobs.json` | 该 Run 的 3 个评测 Job 与结论 |
| `04-setup.log` `05-setup2.log` `06-setup3.log` | 配置创建过程（Agent/数据集/方案/实验） |
| `run-real-eval.sh` `run-real-eval-2.sh` | 本次实跑脚本（可直接重跑，每次带新后缀） |
| `03-run-nocancel.log` | `demo-task-004.sh` 的「不取消实验」变体输出 |

## 4. 五个问题的实证结论

1. **trace_events 事件类型**：8 种（`TraceEventTypes` 白名单，payload 必填字段逐个校验）——
   RUN_STARTED、RUN_COMPLETED、MODEL_REQUEST、MODEL_RESPONSE、TOOL_STARTED、TOOL_COMPLETED、
   OUTPUT_PRODUCED、ERROR。**没有**独立的事件类型表示「文件修改 / 命令执行 / 测试结果」：
   这三类只能作为 `TOOL_STARTED`/`TOOL_COMPLETED` 的 `toolName` + `argumentsSummary` 承载，
   且 `outcome` 只有 SUCCESS/FAILURE 二值。本次实跑中 Mock Runner 一条工具事件都没发。
2. **Claude CLI Runner**：`argv = [cli, ...extraArgs, "-p", "--output-format", "json", "--max-turns", N]`，
   **只解析最后那个 JSON 信封**，没有 `stream-json`、没有逐事件解析。它发的 `TOOL_COMPLETED`
   是合成事件：`toolCallId = cli-<runId 前 8 位>`、`toolName = CLI 可执行文件名`、
   `durationMs` = 整个进程耗时、`outcome` 恒为 SUCCESS。也就是说**真实工具调用完全不可见**。
3. **Artifact**：登记类型只有 4 个——`OUTPUT`、`STDOUT`、`EVIDENCE`、`IMPORT_FILE`
   （`ArtifactService.ALLOWED_TYPES`），存储只有本地文件系统（`type: local`）。
   全仓**没有** Git Patch、Base Commit、工作区快照的任何实现；`_git_commit()` 在
   **已被 `_cleanup()` 删掉的临时目录**里跑 `git rev-parse HEAD`，不是仓库，实际恒为 `None`。
4. **Token Usage**：直接从 CLI 原始响应读——`usage.input_tokens / output_tokens /
   cache_read_input_tokens`、`total_cost_usd`、`modelUsage`，字段名映射成
   `inputTokens/outputTokens/cacheReadInputTokens/costUsd/currency`；**缺失就不写，不补 0**
   （Judge 侧同理，缺成本写 `costKnown=false`）。全链路没有字符数估算、没有 tiktoken 反推。
5. **judge.rubric 能否只加 Rubric + ContextBuilder**：核心逻辑（注入边界、JSON schema 校验、
   重试与 usage 累加、INDETERMINATE 降级）可直接复用，但有三处**不是配置能解决的**：
   - rubric 正文来自代码里的 `default_rubrics()`，`config.rubricKey` 只能选，不能定义；
     本例中演示脚本传 `rubricKey="r1"` 直接 `EVALUATOR_CONFIG_INVALID`；
   - 待评对象固定在 `data.output`（`outputPath`/`expectedPath`），不看 trace、不看 artifact；
     `evaluate(data, trace)` 虽然拿到了 `TraceEvents`，Judge 里**一次都没用**；
   - 新算子要同时在 `registry.py` 注册 key 并让 Worker 声明 `EVAL:<key>`，
     EvaluatorDefinition 需走 API 建行；Java 侧 config 是自由 `JsonNode`，不用改。

## 5. 实跑暴露的问题（按严重度）

1. **Artifact 输出模式必然封口失败（真实缺陷）**：`WORKER_UPLOAD_ARTIFACT=true` 时 12 个 Run
   全部 `500`，MySQL 报 `Check constraint 'ck_evaluation_runs_4' is violated`
   （`output_json IS NULL OR output_artifact_id IS NULL`）。根因：Worker 回传 `"output": null`，
   反序列化成 `NullNode`（非 Java null），`JsonNodeTypeHandler.setNonNullParameter` 写入字符串
   `"null"`，MySQL 存成 JSON 字面量 null → `output_json IS NOT NULL` 成立。
   副作用：artifact 已上传、Run 没封口，留下 11 条孤儿 `OUTPUT` 记录。
   绕法：`WORKER_UPLOAD_ARTIFACT=false`（本次实跑即此配置）。
2. **Judge 默认依赖 Redis**：`WORKER_RATE_LIMIT_ENABLED` 默认 true，Redis 未起时
   Judge 直接 `RATE_LIMIT_UNAVAILABLE`，且 Job 会持续 `RUNNING` 重试。本次显式关闭后通过。
3. **演示脚本掩盖了配置错误**：`tools/demo-task-007.sh` 自行提交 `verdict/score`，
   所以 `rubricKey="r1"` 这种不存在的 rubric 也能"演示成功"；换成真实 Worker 会立刻失败。
4. **算子必填配置未在文档体现**：`output.non_empty` / `answer.exact_match` 都强制要求
   `config.outputPath`，方案里留空即 `EVALUATOR_CONFIG_INVALID`。

## 6. 结论边界（不可外推）

- Runner 用的是 **MOCK**，Judge 用的是 **stub 桩**（`provider=stub`，`costKnown=false`）：
  本次证明的是"协议、状态机、算子装载、结论落库"这条链路，**不代表真实模型效果**。
- 未验证：真实 `claude` CLI 的 `RUN:CLI` 路径、RabbitMQ 通知链路（浏览器/worker 唤醒）、
  MinIO、Redis 限流、离线导入路径。
