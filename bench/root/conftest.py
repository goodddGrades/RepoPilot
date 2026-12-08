"""把每道题的 ``src/`` 加进 ``sys.path``。

放在仓库根而不是每道题里，是为了让"新增一道题"只需要建目录、不用再抄一份
conftest——抄出来的第二份迟早会和第一份不一样。

题目包名互不重复（semverlite / pathmatch / ttlcache / toposort / minitpl /
queryexpr / leaseflow / cfgmerge），所以全部加进来不会互相遮蔽。
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
for _src in sorted((_ROOT / "cases").glob("*/src")):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
