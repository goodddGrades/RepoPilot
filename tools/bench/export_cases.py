#!/usr/bin/env python
"""构建题库仓库并导出数据集。

```bash
python tools/bench/export_cases.py            # → examples/bench-cases.jsonl
python tools/bench/export_cases.py --check    # 只校验导出结果是否与仓库现状一致
```

导出的每一行都能被 RepoPilot 的 ``DATASET_CASES`` 导入直接接受：
``caseKey`` + ``input`` + ``expected`` 三段，隐藏测试在 ``expected.testPatch`` 里。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import (  # noqa: E402 - 先补 sys.path 再导入同目录模块
    DEFAULT_TARGET,
    EXPORT_PATH,
    BenchError,
    build_dataset,
    build_repo,
    load_cases,
)


def render(records: list[dict[str, object]]) -> str:
    """一行一条记录，字段顺序固定（便于 diff 与 code review）。"""
    return "\n".join(
        json.dumps(record, ensure_ascii=False, sort_keys=False) for record in records
    ) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建题库仓库并导出数据集")
    parser.add_argument("--target", default=str(DEFAULT_TARGET),
                        help="题库仓库检出位置（默认 var/repos/repopilot-bench）")
    parser.add_argument("--out", default=str(EXPORT_PATH),
                        help="导出的 JSONL 路径")
    parser.add_argument("--check", action="store_true",
                        help="不写文件，只比较现有导出是否最新")
    args = parser.parse_args(argv)

    try:
        cases = load_cases()
        sha = build_repo(Path(args.target))
        records = build_dataset(Path(args.target), cases, sha)
    except BenchError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    content = render(records)
    out = Path(args.out)
    if args.check:
        current = out.read_text(encoding="utf-8") if out.is_file() else ""
        if current == content:
            print(f"OK: {out} 已是最新（{len(records)} 题 @ {sha[:12]}）")
            return 0
        print(f"FAIL: {out} 与题库现状不一致，请重跑 export_cases.py", file=sys.stderr)
        return 1

    out.parent.mkdir(parents=True, exist_ok=True)
    # 显式 LF：``write_text`` 在 Windows 上会把 ``\n`` 翻成 ``\r\n``，
    # 于是提交进仓库的是 CRLF、别人 checkout 出来是 LF，`--check` 会莫名其妙地失败。
    out.write_bytes(content.encode("utf-8"))

    by_difficulty: dict[str, int] = {}
    for meta in cases:
        by_difficulty[meta.difficulty] = by_difficulty.get(meta.difficulty, 0) + 1
    print(f"OK: {len(records)} 题 → {out}")
    print(f"    baseCommit = {sha}")
    print(f"    难度分布 = {dict(sorted(by_difficulty.items()))}")
    print(f"    testPatch 总长 = {sum(len(str(r['expected']['testPatch'])) for r in records)} 字符")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
