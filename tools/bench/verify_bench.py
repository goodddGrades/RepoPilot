#!/usr/bin/env python
"""题库双态自检：**不修复必 FAIL、参考修复必 PASS**。

这一步是整套题的生命线。一道"删掉断言也能过"的题、或者"参考修复根本不过"的题，
会让后面所有实验结论都失去意义，而且在报告里看不出来——分数就是分数。

```bash
python tools/bench/verify_bench.py           # 全量自检
python tools/bench/verify_bench.py -k ttl    # 只验名字含 ttl 的题
```

两态：

* **基线态** = baseCommit + 隐藏测试（不合参考修复）→ 必须退出码 **1**
  （真实的断言失败）。退出码 2 说明隐藏测试自己就 import 不到东西，
  这是题库坏了，不是题有 Bug；
* **修复态** = baseCommit + 参考修复 + 隐藏测试 → 必须退出码 **0**。

两态都在**全新 clone** 上跑，不复用工作区——否则上一轮的产物会让结果失真。
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import (  # noqa: E402
    DEFAULT_TARGET,
    BenchError,
    apply_patch,
    build_dataset,
    build_repo,
    case_file_map,
    clone_at,
    load_cases,
    run_pytest,
    write_files,
)


def _tail(completed, limit: int = 4) -> str:
    lines = [line for line in (completed.stdout or "").splitlines() if line.strip()]
    return "\n      ".join(lines[-limit:])


def verify_case(meta, sha: str, repo: Path, test_patch: str, workspace: Path) -> tuple[bool, str]:
    """返回 (是否通过, 说明)。"""
    paths = [f"cases/{meta.case_id}/{item}" for item in meta.test_paths]
    timeout = max(60, meta.timeout_seconds)

    # ---- 基线态：必须失败 ----------------------------------------------
    baseline_dir = workspace / f"{meta.case_id}-baseline"
    clone_at(repo, sha, baseline_dir)
    apply_patch(baseline_dir, test_patch, label=f"{meta.case_id}/基线 testPatch")
    baseline = run_pytest(baseline_dir, paths, timeout)
    if baseline.returncode != 1:
        detail = f"基线态退出码 {baseline.returncode}（期望 1）"
        return False, f"{detail}\n      {_tail(baseline)}"

    # ---- 修复态：必须通过 ----------------------------------------------
    fixed_dir = workspace / f"{meta.case_id}-fixed"
    clone_at(repo, sha, fixed_dir)
    gold = case_file_map(meta.case_id, "gold")
    write_files(fixed_dir, gold)
    apply_patch(fixed_dir, test_patch, label=f"{meta.case_id}/修复态 testPatch")
    fixed = run_pytest(fixed_dir, paths, timeout)
    if fixed.returncode != 0:
        return False, (f"修复态退出码 {fixed.returncode}（期望 0）\n      {_tail(fixed)}")

    # ---- 修复态必须真的跑到隐藏用例 -------------------------------------
    # 只看退出码是不够的：隐藏测试被 skip、或压根没被收集到时同样退出 0。
    summary = (fixed.stdout or "").strip().splitlines()[-1] if fixed.stdout else ""
    if "passed" not in summary:
        return False, f"修复态没有真正执行任何用例: {summary!r}"
    return True, f"基线 {_passed(baseline)} → 修复 {summary}"


def _passed(completed) -> str:
    lines = (completed.stdout or "").strip().splitlines()
    return lines[-1] if lines else "（无输出）"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="题库双态自检")
    parser.add_argument("--target", default=str(DEFAULT_TARGET))
    parser.add_argument("-k", dest="keyword", default="",
                        help="只验证 caseKey 含该子串的题")
    parser.add_argument("--keep", action="store_true", help="保留临时工作区便于排查")
    args = parser.parse_args(argv)

    try:
        cases = load_cases()
        if args.keyword:
            cases = [meta for meta in cases if args.keyword in meta.case_id]
            if not cases:
                print(f"FAIL: 没有题目匹配 {args.keyword!r}", file=sys.stderr)
                return 1
        sha = build_repo(Path(args.target))
        records = {str(r["caseKey"]): r for r in build_dataset(Path(args.target), cases, sha)}
    except BenchError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    workspace = Path(tempfile.mkdtemp(prefix="repopilot-bench-"))
    failures = 0
    try:
        print(f"baseCommit = {sha}")
        for meta in cases:
            record = records[meta.case_key]
            test_patch = str(record["expected"]["testPatch"])
            ok, detail = verify_case(meta, sha, Path(args.target), test_patch, workspace)
            mark = "PASS" if ok else "FAIL"
            print(f"[{mark}] {meta.case_id:<20} {meta.difficulty:<7} {detail}")
            if not ok:
                failures += 1
    finally:
        if not args.keep:
            shutil.rmtree(workspace, ignore_errors=True)
        else:
            print(f"工作区保留在 {workspace}")

    total = len(cases)
    if failures:
        print(f"\n{failures}/{total} 题自检失败", file=sys.stderr)
        return 1
    print(f"\n{total}/{total} 题自检通过：基线必 FAIL、参考修复必 PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
