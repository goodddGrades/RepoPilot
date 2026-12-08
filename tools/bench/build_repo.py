#!/usr/bin/env python
"""只构建题库仓库，不导出数据集。

```bash
python tools/bench/build_repo.py                 # → var/repos/repopilot-bench
python tools/bench/build_repo.py --target /tmp/x
```

什么时候需要它：Worker 要跑代码修复样本，就得有一个 `WORKER_REPO_CACHE_DIR` 里
能按名字找到的仓库。`export_cases.py` 会顺带建这个仓库，但如果你只想让 Worker
能检出代码、暂时不关心数据集导出，单独跑这一条更直接。

构建是**删干净重建**（固定身份与时间戳 + 强制 LF），所以同一棵树永远得到同一个
SHA；重复执行不会漂移，也不会把上一次的残留混进来。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import DEFAULT_TARGET, BenchError, build_repo, load_cases  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 repopilot-bench 本地仓库")
    parser.add_argument("--target", default=str(DEFAULT_TARGET),
                        help="检出位置（默认 var/repos/repopilot-bench）")
    args = parser.parse_args(argv)

    try:
        cases = load_cases()
        sha = build_repo(Path(args.target))
    except BenchError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    print(f"OK: {len(cases)} 题 → {args.target}")
    print(f"    baseCommit = {sha}")
    print(f"    命名仓库名 = {Path(args.target).name}（题面里 input.repoUrl 就写这个）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
