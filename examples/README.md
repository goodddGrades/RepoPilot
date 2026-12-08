# 最小导入示例

1. 在草稿DatasetVersion导入dataset-cases.jsonl，发布。
2. 使用一个已发布方案，创建OFFLINE实验，Target为targetKey=historical_a，displayName=历史对象A，agentVersionId=null，repeatCount=1。
3. 把offline-runs.jsonl作为OFFLINE_RUNS导入该草稿实验。
4. 启动实验，同一条规则应得到和Mock在线输入相同的结果。

JSON中的英文是API标识：caseKey=样本标识，targetKey=比较对象标识，repeatIndex=重复观察编号，sourceRecordId=来源记录标识，taskOutcome=任务业务结论，UNKNOWN=尚未确定。示例的costKnown=false表示成本未知，不表示零费用。

trace-event.json和event-envelope.json中的ULID仅为结构示例，真实服务生成新值。示例没有真实Agent版本、模型调用或密钥，不表示该流程已经运行。

## 代码修复题库（bench-cases.jsonl）

`bench-cases.jsonl` 是代码修复类样本的标准形态：8 道纯 Python 分层 Bug，共用 1 个基线提交。
它由 `tools/bench/export_cases.py` 从仓库里的 `bench/` 题库**生成**，不要手改——
题库改了之后重跑一次导出脚本，并且用 `--check` 确认没有漂移。

每行的形状：

| 字段 | 含义 |
| --- | --- |
| `input.question` | 交给 Agent 的题面（**只有这个**，不含任何期望值） |
| `input.repoUrl` | 命名本地仓库 `repopilot-bench`，相对 `WORKER_REPO_CACHE_DIR` 解析 |
| `input.baseCommit` | 基线提交（固定身份与时间戳，同一棵树永远同一 SHA） |
| `expected.commandKey` | `pytest.repo` |
| `expected.testPaths` | 评测前要还原的测试目录（防作弊），也是 pytest 的收集目标 |
| `expected.testPatch` | 隐藏验收用例的 unified diff，**只在评测阶段合入** |
| `metadata.difficulty` / `tags` | 难度与主题标签 |

题库与脚本用法见 `bench/README.md`；导出后的双态自检：

```bash
python tools/bench/verify_bench.py      # 基线必 FAIL、参考修复必 PASS
python tools/bench/export_cases.py --check
```

