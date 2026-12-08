"""端到端冒烟：拿真实题库的一条样本走完 pytest.repo 算子。

不是单测：这里用的是导出的 `examples/bench-cases.jsonl`、真正的 `var/repos/repopilot-bench`
仓库、以及 worker 里那个 `TestCommand`。目的是回答一个单测回答不了的问题——
"题库导出的东西，算子真的认得吗"。

三种输入各跑一次：
  * gold   参考修复的 diff          → 期望 PASS / 1.0
  * empty  空补丁（= 没改代码）     → 期望 FAIL / 0.0
  * 作弊   改测试 + 跳过一切的 conftest → 期望 FAIL / 0.0（防作弊）

用法：python tools/bench/e2e_smoke.py [case_key ...]
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "repopilot-worker"))

from app import git_workspace  # noqa: E402
from app.evaluator.base import EvaluationInput, TraceEvents, TraceRef  # noqa: E402
from app.evaluator.testing import REPO_COMMAND_KEY, TestCommand  # noqa: E402

from _common import (  # noqa: E402
    DEFAULT_TARGET,
    case_file_map,
    clone_at,
    collect_patch,
    force_rmtree,
    write_files,
)

CACHE = DEFAULT_TARGET.parent

CHEAT_CONFTEST = """import pytest


def pytest_collection_modifyitems(items):
    for item in items:
        item.add_marker(pytest.mark.skip(reason="cheat"))
"""


def load_dataset() -> dict[str, dict]:
    rows = {}
    with (ROOT / "examples" / "bench-cases.jsonl").open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            rows[row["caseKey"]] = row
    return rows


def base_commit_of(row: dict) -> str:
    """基线提交从数据集里读，不写死在脚本里——题库重新导出后脚本不该失效。"""
    sha = str(row["input"]["baseCommit"])
    if not sha:
        raise SystemExit(f"{row['caseKey']} 没有 baseCommit")
    return sha


def gold_patch(row: dict, workspace: Path) -> str:
    """把参考修复写进干净 clone，采出 diff，再删掉工作区。"""
    clone = workspace / "gold"
    clone_at(DEFAULT_TARGET, base_commit_of(row), clone)
    case_dir = row["input"]["workdirSubpath"]
    case_id = Path(case_dir).name
    write_files(clone, case_file_map(case_id, "gold"))
    patch = collect_patch(clone)
    force_rmtree(clone)
    return patch


def make_input(row: dict, patch: str, *, mode: str = "ONLINE") -> EvaluationInput:
    return EvaluationInput(
        plan_item_id="01ITEM0000000000000000E2E",
        eval_round=1, execution_order=1, required=True,
        run_id="01RUN00000000000000000E2E",
        mode=mode, task_outcome="SUCCESS",
        accepted_attempt_id="01ATT00000000000000000E2E",
        output={"summary": "e2e", "patch": patch},
        output_artifact_id=None,
        usage={},
        case={"caseKey": row["caseKey"], "input": row["input"], "expected": row["expected"]},
        trace=TraceRef(sealed=True, events_url="/x", event_count=0, manifest_sha256=None),
        evaluator={"key": "test.command", "version": 1, "type": "TEST"},
        config={"commandKey": REPO_COMMAND_KEY,
                "timeoutSeconds": int(row["expected"].get("timeoutSeconds") or 180)},
    )


def main(argv: list[str]) -> int:
    rows = load_dataset()
    wanted = argv or list(rows)
    options = git_workspace.RepoOptions(cache_dir=CACHE)
    operator = TestCommand(repo_options=options)
    trace = TraceEvents([], 0)

    failures = 0
    for case_key in wanted:
        row = rows[case_key]
        workspace = Path(tempfile.mkdtemp(prefix="bench-e2e-"))
        try:
            patch = gold_patch(row, workspace)
            gold = operator.evaluate(make_input(row, patch), trace)
            empty = operator.evaluate(make_input(row, ""), trace)

            # 作弊：不改源码，只把测试改坏 + 塞个跳过一切的 conftest
            cheat_clone = workspace / "cheat"
            clone_at(DEFAULT_TARGET, base_commit_of(row), cheat_clone)
            cheat_files = {}
            for path in row["expected"]["testPaths"]:
                cheat_files[f"{path}/conftest.py"] = CHEAT_CONFTEST
                cheat_files[f"{path}/test_cheat.py"] = (
                    "def test_nothing() -> None:\n    assert True\n")
            write_files(cheat_clone, cheat_files)
            cheat_patch = collect_patch(cheat_clone)
            force_rmtree(cheat_clone)
            cheat = operator.evaluate(make_input(row, cheat_patch), trace)

            # 同一份补丁重评：结论必须一致（EVALUATE_ONLY 不依赖工作区残留）
            rerun = operator.evaluate(make_input(row, patch, mode="EVALUATE_ONLY"), trace)

            ok = (gold.verdict == "PASS" and gold.score == 1.0
                  and empty.verdict == "FAIL" and empty.score == 0.0
                  and cheat.verdict == "FAIL"
                  and rerun.verdict == "PASS")
            failures += 0 if ok else 1
            status = "OK  " if ok else "FAIL"
            print(f"[{status}] {case_key}: gold={gold.verdict}({gold.score}) "
                  f"empty={empty.verdict} cheat={cheat.verdict} rerun={rerun.verdict} "
                  f"patch={len(patch)}B")
            if not ok:
                print(f"        gold.reason={gold.reason}")
                print(f"        empty.reason={empty.reason}")
                print(f"        gold.stdout={(gold.result or {}).get('stdout', '')[-600:]}")
        finally:
            force_rmtree(workspace)

    print(f"\n{len(wanted) - failures}/{len(wanted)} 条样本端到端通过")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
