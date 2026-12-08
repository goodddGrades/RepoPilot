# repopilot-bench

RepoPilot 的轻量代码修复题库。**只依赖 Python 标准库与 pytest**：没有第三方包、
没有 C 扩展、不发网络请求，Windows / macOS / Linux 上都能秒级跑完。

## 目录约定

```
root/                 # 仓库根文件，所有题目共用（.gitattributes、pyproject.toml）
cases/<case_id>/
  repo/               # 基线（有 Bug）的文件，路径相对于仓库根
  hidden/             # 隐藏验收测试，**不会**提交进基线，只在评测时以 testPatch 合入
  gold/               # 参考修复，仅用于自检；不写进数据集，Agent 看不到
```

`cases/<case_id>/repo/` 与 `hidden/` 里的路径都以 `cases/<case_id>/` 为前缀落到
仓库里。例如 `cases/semver_range/repo/src/semverlite/version.py` 在仓库中是
`cases/semver_range/src/semverlite/version.py`。

## 为什么基线里看不到隐藏测试

SWE-bench 的立身之本：Agent 拿到的仓库里**没有**验收用例，它只能靠读代码和
题面理解缺陷，不能照着断言反推。所以隐藏测试放在 `hidden/`，导出时打包成
`expected.testPatch`（unified diff），只在评测阶段合入。

仓库里另有一份**可见**单测（`repo/tests/`），它在基线上就是全绿的——它覆盖的是
已经正确的行为，用来防止 Agent 把没坏的东西改坏。评测前会按 `expected.testPaths`
把这份目录还原成基线状态，Agent 改它骗不过去。

## 用法

```bash
# 1. 构建确定性的本地题库仓库（默认 var/repos/repopilot-bench）
python tools/bench/build_repo.py

# 2. 导出数据集 / 双态自检
python tools/bench/export_cases.py          # 只导出 examples/bench-cases.jsonl
python tools/bench/export_cases.py --check  # 只比对现有导出是否最新
python tools/bench/verify_bench.py          # 双态自检（基线必 FAIL、参考修复必 PASS）

# 3. 端到端：把导出的样本喂给 Worker 的 pytest.repo 算子
python tools/bench/e2e_smoke.py             # 全量；也可 `e2e_smoke.py bench-semver-range`

# 4. 走完整平台（服务端 + Worker）建实验并开始；只建实验、不跑 Agent
python tools/bench/e2e_custom_run.py bench-semver-range

# 5. 建实验并一路跑到出结论（自动 POST /worker/run-once 直到没有排队中的 Run）
python tools/bench/e2e_custom_run.py --execute
python tools/bench/e2e_custom_run.py bench-path-matcher --execute
```

`--execute` 会打印提交时的状态行，能直接看出是"模型没改对"还是"根本没跑起来"：

| 输出 | 含义 |
| --- | --- |
| `COMPLETED \| PASS 1.0 \| 隐藏验收用例全部通过` | 真跑通 |
| `COMPLETED \| FAIL 0.0 \| ...` | 跑通了，但补丁不对 |
| `RUNNER_NOT_AUTHENTICATED` | CLI 没登录，去本机终端跑一次 `codebuddy`（交互式） |
| `RUNNER_UPSTREAM_ERROR` | 上游拒绝/欠费，`errorMessage` 里是上游原文 |

Worker 地址默认 `http://127.0.0.1:18000`，用 `E2E_WORKER_BASE` 改。

三者的分工是**三层防线**，少一层就会出现"看起来都对，实际全错"：

| 脚本 | 回答的问题 |
| --- | --- |
| `verify_bench.py` | 这题本身立得住吗（基线真的失败、参考修复真的通过） |
| `export_cases.py --check` | 导出的 JSONL 与题库现状一致吗 |
| `e2e_smoke.py` | 算子认得导出的形状吗（gold→PASS、空补丁→FAIL、作弊→FAIL、重评一致） |

`e2e_smoke.py` 每种输入各跑一次 `pytest.repo`，8 题共 32 次真实 pytest，
在 Windows 上约 10 分钟——它验证的东西单测替代不了：题库、导出、算子三处任何一处
口径不一致，单测都发现不了。
