# 在线执行

## 提交前校验

数据集和方案必须PUBLISHED且非空，所有Target必须绑定PUBLISHED AgentVersion；Runner已注册；预算有效；每样本重复数1~20；Run总数≤10000；样本taskType在Runner能力内。归档版本不允许新建实验引用，历史已绑定实验仍可读取。发布状态检查与开始动作处于同一事务或使用固定版本行锁，避免并发归档造成不明确行为。

开始动作对DRAFT实验行加锁，写QUEUED和完整Run集合，同步写幂等回执；二次start不新增Run。Run从PENDING置QUEUED的调度结果必须可恢复；后台扫描QUEUED实验的PENDING槽位，确保进程在事务后崩溃仍可推进。

## Runner契约

输入固定为任务样本、已发布AgentConfig、预算、工作目录、取消信号和事件出口；输出为结构化output、taskOutcome、usage或结构化技术错误。Mock必须支持成功、业务失败、技术异常、超时、可重试错误五种预设，不能把所有情况返回成功。

真实Runner通过注册适配器接入。**当前注册表只有 `MOCK` 与 `CUSTOM`**：`MOCK` 是内置预设执行器，`CUSTOM` 是 Worker 侧的 CLI 适配器（驱动本机已认证的 claude / codebuddy 等，由 `WORKER_RUNNER_CLI` + `WORKER_RUNNER_CLI_FLAVOR` 决定具体命令）。`CODEX` 在枚举与数据库里存在但**没有专用适配器**——需要跑 Codex CLI 时用 `CUSTOM` 并把 flavor 设为 `codex`；为同一个进程再开一个"专用 Runner"只会让配置出现两套等价写法。

"注册"与"声明"是两件事：注册表回答"有没有适配器"，Worker 用 `RUN:<type>` 声明"本机装没装"。只注册不声明，实验会排队到超时；只声明不注册，Worker 上线就被 400 拒掉。服务端按声明的能力派活，所以 `RUN:MOCK` 的 Worker 领不到 `CUSTOM` 的 Run。

真实Runner通过注册适配器接入。适配必须保留版本、进程退出码、脱敏stderr摘要、工作区、代码提交、最终输出与适配器版本。进程退出0只说明进程正常结束，不必然表示任务成功。执行命令使用参数数组，禁止把用户输入拼为shell。

**无头模式的权限**是这条链路最容易漏的一环：`-p` 没有 TTY，任何"当场询问"的工具都会被直接拒绝。缺 `--permission-mode`（默认 `acceptEdits`）时 Agent 能读不能写，代码修复样本会稳定产出空补丁、**退出码还是 0**——看起来像"Agent 判断不需要改"，实际上是被权限拦住了。所以：

* 权限模式默认开启，可由 `WORKER_RUNNER_CLI_PERMISSION_MODE` 覆盖；留空表示不下发；
* 代码修复样本默认放行 `Read,Write,Edit,Glob,Grep`，**不含 Bash**（评测阶段由平台跑 pytest，Agent 不需要执行任意命令）；
* CLI 记录的 `permission_denials` 会提取工具名写进 `output.permissionDenials`，空补丁的摘要会直接点名"哪个工具被拒了，去查 `WORKER_RUNNER_CLI_PERMISSION_MODE`"。

**退出码非 0 不等于技术失败。** 撞上 `--max-turns` 说明 Agent 把轮次用完了：这是任务结论（没做完），不是环境故障。当成可重试技术失败会每一轮再花一次钱、再停在同一处；当成成功又会把半成品伪装成完成。处理方式是结论记 `FAILURE`、补丁照采、`usage` 照记，交给评测按隐藏用例判分。

**同一个"轮次用完"，不同 CLI 的形态差很远**：claude 是退出码 1 + `terminal_reason=max_turns`；codebuddy 是**退出码 0、stdout 全空**，只在 stderr 留一行 `Max turns (N) exceeded`。后者不单独识别就会落到"输出不是合法 JSON 对象"，把"任务没做完"报成"协议不兼容"，排查方向整个跑偏。所以适配器在 **stdout 为空** 时先看 stderr 的轮次特征再判协议错误；默认 `WORKER_RUNNER_CLI_MAX_TURNS=30`（8 轮在真实改代码任务里经常还没动手就用完）。

**宿主 IDE 的身份变量必须挡在子进程外面**：IDE（如 WorkBuddy）会用 `CODEBUDDY_*` / `WORKBUDDY_*` / `CLIENT_INFO_*` 和 `NODE_OPTIONS=--require=...shim` 把自己的产品身份注入给它启动的进程。同内核的 CLI 带这些变量会以宿主身份去找凭据文件，读到的是**加密**的桌面端凭据（`AtRestEncryption missing-key`）→ `hasAccessToken=false` → 稳定 401，看起来完全像"用户没登录"。适配器对子进程环境做前缀剥离（`CODEBUDDY_` / `WORKBUDDY_` / `CLIENT_INFO_` / `ACC_PRODUCT_` + `NODE_OPTIONS` / `BASH_ENV` / `PYTHONPATH`），代理与证书原样保留。

**同一份 `--output-format json`，信封形状可能不同**：claude 给单个对象；codebuddy 给的是**整个会话数组**（user message / reasoning / assistant message / … 最后才是 `{"type": "result"}`）。解析器显式找 `type=result` 那一项（不按"取最后一个"猜，因为数组长度随是否推理、是否调工具而变），找不到时才退化成最后一个对象；整体解析失败还会回退到逐行解析，避免"多行 JSONL"被判成协议错误。

每Attempt独立工作目录；可信仓库可以用隔离worktree或临时副本。取消/超时清理子进程组与目录，不能只停止等待HTTP。V1只支持可信代码；工具与网络白名单、只读凭证、资源限制为实际启用的运行配置，不宣称容器自动等于安全沙箱。

## 代码修复样本

代码修复题（SWE-bench 式）与纯问答题走同一套协议，差别只在样本输入的形状和 Runner 的动作：

* 样本输入带 `repoUrl` + `baseCommit`（可选 `workdirSubpath`）时，Runner 先把仓库检出到本次
  Attempt 的独立工作目录，再让 Agent 直接在里面改代码；
* `repoUrl` 支持 `https://`（需 `WORKER_REPO_ALLOW_REMOTE=true` 显式放行）、`file://`，
  以及**命名本地仓库**（相对 `WORKER_REPO_CACHE_DIR` 解析，例如 `repopilot-bench`）。
  数据集里不写绝对路径，换台机器就能跑；解析结果必须落在允许的根内，防止样本读任意目录；
* `baseCommit` 只接受 7~40 位十六进制或保守引用名，且不许以 `-` 开头——否则一个构造出来的
  "提交号"就能变成 git 的选项；
* `baseCommit` 缺失不是"随便检出一个版本"，而是不可重试的配置错误：补丁不可复现。

**采补丁要在清理目录之前。** Runner 的正常路径是：检出 → 跑 Agent → `git diff` →
清目录；顺序反了，这一轮就只剩"Agent 跑过了"这一条记忆，修复内容全部丢失。
采集用 `git add -A -N .` 而不是 `git add`：前者只登记 intent-to-add，新增文件会出现在 diff 里，
而暂存区不被改动（否则后续任何一次 `git checkout -- .` 都还原不掉 Agent 的改动）。

`output` 里除了 `patch`，还带 `baseCommit`（实际检出的提交）、`changedFiles`、`repoUrl`、
`workdirSubpath`、`summary`。补丁超过 512K 字符直接按"改动超限"失败——截断的补丁 100% 应用不上，
把"改动太大"伪装成"补丁坏了"只会更难查。

**隐藏测试不能交给 Agent。** `expected` 里有 `testPatch`（验收用例）与 `testPaths`，
它们只在评测阶段使用；交给 Agent 的只有 `input.question`。提示里一旦带上隐藏用例，
Agent 可以照着写死返回值，那样的 PASS 说明不了任何事。

`WORKER_UPLOAD_ARTIFACT=true` 时，完成回调只带 `outputArtifactId`，正文留在对象存储里。
之后的纯评测（`phase=EVALUATE_ONLY`）必须用 `GET /internal/v1/artifacts/{id}` 把正文取回来，
否则代码修复题的 `patch` 就"看不见"：一份正确的修复会被判成"Agent 没有产出可评测的代码改动"。
取不回来按技术失败处理，绝不能退化成"没有输出 → NOT_APPLICABLE"。

## 完成与评测

Worker按事件协议写完整事件，确认后提交清单摘要。后端同事务封口、记录acceptedAttempt、转EVALUATING、为全部方案项幂等创建Job。首次规则实现前可以将Job留在PENDING，前端显示“等待评测”，不能用假分数模拟完成。

可重试错误在Attempt终态后等待nextRetryAt，Run保持RUNNING；耗尽后FAILED或TIMED_OUT，保留各次轨迹。任务业务失败可以有有效输出，仍进入EVALUATING并生成质量FAIL。

## 验收

2个Target×3个Case×2次重复应得到12个Run；其中1个基础设施重试只增加Attempt。重复start、重复complete不增加Run/Job；失效租约不能写Trace或结果；取消可停止尚未领取的Run，正在执行的进程尽力停止且不能回写成功终态。
