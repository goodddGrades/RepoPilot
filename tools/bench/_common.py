"""题库构建与自检的公共工具。

三条硬约定，后面每个脚本都依赖它们：

1. **确定性**：同一个 ``bench/`` 目录树在任何机器上构建出**同一个** commit SHA。
   做法是固定 author / committer / 时间戳，并且强制 LF 行尾、``core.autocrlf=false``。
   不这么做的话 `baseCommit` 就成了"只在我的机器上成立"的常量，
   导出的数据集换台机器全部 applied 失败。
2. **不做隐式推断**：题目元信息全部来自 ``cases/<id>/case.json``，
   路径映射规则由 :func:`case_file_map` 一处定义，三个脚本共用。
3. **git 调用一律参数数组 + ``shell=False``**，并显式带 ``core.autocrlf=false``。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

#: 仓库根（tools/bench/_common.py → 上两级）
REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_DIR = REPO_ROOT / "bench"
CASES_DIR = BENCH_DIR / "cases"
ROOT_DIR = BENCH_DIR / "root"
DEFAULT_TARGET = REPO_ROOT / "var" / "repos" / "repopilot-bench"
EXPORT_PATH = REPO_ROOT / "examples" / "bench-cases.jsonl"

#: 题库仓库在数据集里的名字。Worker 按这个名字到 ``WORKER_REPO_CACHE_DIR`` 下找，
#: 因此 JSONL 里不出现任何绝对路径——换机器、换工作目录都不用改数据集。
BENCH_REPO_NAME = "repopilot-bench"

#: 提交身份与时间戳固定，保证同一棵树永远得到同一个 SHA。
_COMMIT_DATE = "2026-01-01T00:00:00 +0000"
_COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "RepoPilot Bench",
    "GIT_AUTHOR_EMAIL": "bench@repopilot.invalid",
    "GIT_COMMITTER_NAME": "RepoPilot Bench",
    "GIT_COMMITTER_EMAIL": "bench@repopilot.invalid",
    "GIT_AUTHOR_DATE": _COMMIT_DATE,
    "GIT_COMMITTER_DATE": _COMMIT_DATE,
}

_GIT_FLAGS = ["-c", "core.autocrlf=false", "-c", "core.eol=lf",
              "-c", "core.safecrlf=false", "-c", "commit.gpgsign=false",
              "-c", "advice.detachedHead=false"]


class BenchError(RuntimeError):
    """题库自身的问题（缺文件、元信息不合法、git 失败）。"""


@dataclass(frozen=True)
class CaseMeta:
    """``cases/<case_id>/case.json`` 的内容。"""

    case_id: str
    question: str
    difficulty: str
    timeout_seconds: int
    test_paths: tuple[str, ...]
    tags: tuple[str, ...]

    @property
    def case_key(self) -> str:
        return "bench-" + self.case_id.replace("_", "-")


def git(args: Iterable[str], *, cwd: Path, env: dict[str, str] | None = None,
        check: bool = True) -> subprocess.CompletedProcess:
    """执行 git 命令（参数数组、无 shell、固定 autocrlf）。"""
    argv = ["git", *_GIT_FLAGS, *args]
    merged = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
              "GIT_CONFIG_GLOBAL": os.devnull}
    if env:
        merged.update(env)
    completed = subprocess.run(  # noqa: S603 - 参数数组
        argv, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False, env=merged, stdin=subprocess.DEVNULL)
    if check and completed.returncode != 0:
        raise BenchError(
            f"git {' '.join(args)} 失败（exit={completed.returncode}）: "
            f"{(completed.stderr or completed.stdout).strip()[:800]}")
    return completed


def read_text(path: Path) -> str:
    """按 UTF-8 读文本并把行尾统一成 LF。"""
    return path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")


def iter_files(root: Path) -> Iterator[tuple[str, Path]]:
    """递归列出 ``root`` 下的文件，返回 (相对路径, 绝对路径)，跳过 __pycache__。"""
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        yield path.relative_to(root).as_posix(), path


def repo_files() -> dict[str, str]:
    """基线仓库的全部文件：``<仓库相对路径> -> 文本内容``。

    ``bench/root/**`` 落在仓库根；``bench/cases/<id>/repo/**`` 落在
    ``cases/<id>/`` 下。两边都不允许出现同一路径（静默覆盖会让"这文件哪来的"
    变成悬案）。
    """
    files: dict[str, str] = {}
    for relative, absolute in iter_files(ROOT_DIR):
        files[relative] = read_text(absolute)
    for case_dir in sorted(CASES_DIR.iterdir()):
        if not case_dir.is_dir():
            continue
        repo = case_dir / "repo"
        if not repo.is_dir():
            raise BenchError(f"{case_dir.name} 缺少 repo/ 目录")
        for relative, absolute in iter_files(repo):
            target = f"cases/{case_dir.name}/{relative}"
            if target in files:
                raise BenchError(f"题库路径冲突: {target}")
            files[target] = read_text(absolute)
    return files


def case_file_map(case_id: str, kind: str) -> dict[str, str]:
    """``cases/<id>/{hidden,gold}/**`` → 仓库相对路径。"""
    base = CASES_DIR / case_id / kind
    if not base.is_dir():
        raise BenchError(f"{case_id} 缺少 {kind}/ 目录")
    mapping: dict[str, str] = {}
    for relative, absolute in iter_files(base):
        mapping[f"cases/{case_id}/{relative}"] = read_text(absolute)
    if not mapping:
        raise BenchError(f"{case_id}/{kind}/ 是空目录")
    return mapping


def load_cases() -> list[CaseMeta]:
    """读取并校验全部题目元信息。"""
    cases: list[CaseMeta] = []
    for case_dir in sorted(CASES_DIR.iterdir()):
        if not case_dir.is_dir():
            continue
        meta_path = case_dir / "case.json"
        if not meta_path.is_file():
            raise BenchError(f"{case_dir.name} 缺少 case.json")
        raw = json.loads(read_text(meta_path))
        question = str(raw.get("question") or "").strip()
        if not question:
            raise BenchError(f"{case_dir.name}: question 不能为空")
        timeout = raw.get("timeoutSeconds", 180)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
            raise BenchError(f"{case_dir.name}: timeoutSeconds 必须是正整数")
        test_paths = raw.get("testPaths") or ["tests"]
        if not isinstance(test_paths, list) or not test_paths:
            raise BenchError(f"{case_dir.name}: testPaths 必须是非空数组")
        cases.append(CaseMeta(
            case_id=case_dir.name,
            question=question,
            difficulty=str(raw.get("difficulty") or "medium"),
            timeout_seconds=timeout,
            test_paths=tuple(str(item) for item in test_paths),
            tags=tuple(str(item) for item in (raw.get("tags") or [])),
        ))
    if not cases:
        raise BenchError("bench/cases/ 下没有任何题目")
    return cases


def write_files(target: Path, files: dict[str, str]) -> None:
    """把文本文件写进 ``target``（显式 UTF-8 + LF，不受平台换行影响）。"""
    for relative, content in files.items():
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content.encode("utf-8"))


def force_rmtree(path: Path) -> None:
    """删除目录，**先清掉只读位**。

    Windows 上 ``.git/objects/pack/*.pack`` 常常是只读的，直接 ``rmtree`` 会
    抛 ``PermissionError``；而 ``ignore_errors=True`` 又会静默留下半个仓库，
    下一次构建直接踩到脏目录。所以这里逐个清位再删。
    """
    if not path.exists():
        return

    def _clear(func, target, _exc):  # noqa: ANN001 - shutil 回调签名
        try:
            os.chmod(target, 0o666)
            func(target)
        except OSError:
            if os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=True)
            else:
                Path(target).unlink(missing_ok=True)

    # `onexc` 是 3.12 才有的参数名（3.11 叫 onerror，签名同样三个位置参数）。
    # 两个都试一遍比"要求解释器版本"更省事——这个脚本会被不同环境调用。
    try:
        shutil.rmtree(path, onexc=_clear)
    except TypeError:
        shutil.rmtree(path, onerror=_clear)


def reset_worktree(repo: Path) -> None:
    """把工作区恢复到 HEAD：撤掉暂存、还原已跟踪文件、删除新增文件。"""
    git(["reset", "--quiet"], cwd=repo)
    git(["checkout", "--quiet", "--", "."], cwd=repo)
    git(["clean", "-fdq"], cwd=repo)


def collect_patch(repo: Path) -> str:
    """采集"相对 HEAD 的全部改动"成 unified diff（含新增文件）。"""
    git(["add", "-A", "-N", "."], cwd=repo)
    try:
        completed = git(["diff", "--binary", "--no-color", "--no-ext-diff", "HEAD"],
                        cwd=repo)
        return completed.stdout
    finally:
        # 只撤销 intent-to-add：调用方接下来可能还要继续改工作区。
        git(["reset", "--quiet"], cwd=repo)


def build_repo(target: Path = DEFAULT_TARGET, *, quiet: bool = False) -> str:
    """在 ``target`` 重建题库仓库，返回 baseCommit SHA。

    每次都是**删干净重建**：增量构建会让"上次残留的某道题"混进新提交，
    而 baseCommit 一变，所有已导出的数据集就全部失效——这类问题查起来极慢，
    不如每次多花一秒。
    """
    force_rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True)

    git(["init", "--quiet", "--initial-branch=main"], cwd=target)
    git(["config", "core.autocrlf", "false"], cwd=target)
    git(["config", "core.eol", "lf"], cwd=target)
    write_files(target, repo_files())
    git(["add", "-A"], cwd=target)
    git(["-c", "user.name=RepoPilot Bench", "-c", "user.email=bench@repopilot.invalid",
         "commit", "--quiet", "--no-verify", "-m", "bench: baseline"],
        cwd=target, env=_COMMIT_ENV)
    sha = git(["rev-parse", "HEAD"], cwd=target).stdout.strip()
    status = git(["status", "--porcelain"], cwd=target).stdout.strip()
    if status:
        raise BenchError(f"构建后工作区不干净，题库不可复现:\n{status}")
    if not quiet:
        print(f"built {target} @ {sha}")
    return sha


def clone_at(source: Path, sha: str, destination: Path) -> None:
    """把 ``source`` 检出到 ``destination`` 并 detached 到 ``sha``。"""
    force_rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    git(["clone", "--quiet", "--no-checkout", str(source), str(destination)],
        cwd=destination.parent)
    git(["checkout", "--quiet", "--detach", sha], cwd=destination)


def apply_patch(repo: Path, patch: str, *, label: str) -> None:
    """把 unified diff 应用到工作区；失败时抛 :class:`BenchError`。"""
    if not patch.strip():
        raise BenchError(f"{label}: 补丁为空")
    completed = subprocess.run(  # noqa: S603 - 参数数组，补丁走 stdin
        ["git", *_GIT_FLAGS, "apply", "--whitespace=nowarn", "-"],
        cwd=str(repo), input=patch, capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False)
    if completed.returncode != 0:
        raise BenchError(f"{label}: git apply 失败: "
                         f"{(completed.stderr or completed.stdout).strip()[:800]}")


def run_pytest(repo: Path, paths: Iterable[str], timeout: int) -> subprocess.CompletedProcess:
    """在 ``repo`` 里跑 pytest（与 Worker 的 pytest.repo 同一组参数）。"""
    argv = [sys.executable, "-m", "pytest", "-q", *paths]
    return subprocess.run(  # noqa: S603 - 参数数组
        argv, cwd=str(repo), capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False, timeout=timeout,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})


def require_inside(path: Path, root: Path, label: str) -> Path:
    """确认 ``path`` 落在 ``root`` 内（防止把构建产物写到仓库外）。"""
    resolved = path.resolve()
    base = root.resolve()
    if resolved != base and base not in resolved.parents:
        raise BenchError(f"{label} 必须位于 {base} 内，收到 {resolved}")
    return resolved


def build_dataset(repo: Path, cases: list[CaseMeta], sha: str) -> list[dict[str, object]]:
    """生成数据集的每行记录（不含 gold，gold 只用于自检）。

    ``testPatch`` 的生成方式：把 ``hidden/`` 的文件写进工作区，采集"相对 HEAD
    的完整改动"，再还原工作区。采完立刻还原是必须的——静默残留会让下一道题的
    补丁里混进上一道题的文件，而 ``git apply`` 依然成功，结果就是"题做对了但
    判的是别的题"。
    """
    records: list[dict[str, object]] = []
    for meta in cases:
        hidden = case_file_map(meta.case_id, "hidden")
        write_files(repo, hidden)
        try:
            test_patch = collect_patch(repo)
        finally:
            reset_worktree(repo)
        if not test_patch.strip():
            raise BenchError(f"{meta.case_id}: hidden/ 没有产生任何 diff")
        touched = sorted(path for path in hidden)
        records.append({
            "schemaVersion": 1,
            "caseKey": meta.case_key,
            "taskType": "AGENT_TASK",
            "input": {
                "question": meta.question,
                "repoUrl": BENCH_REPO_NAME,
                "baseCommit": sha,
                "workdirSubpath": f"cases/{meta.case_id}",
                "testDir": f"cases/{meta.case_id}/{meta.test_paths[0]}",
            },
            "expected": {
                "commandKey": "pytest.repo",
                "testPaths": [f"cases/{meta.case_id}/{item}" for item in meta.test_paths],
                "testPatch": test_patch,
                "timeoutSeconds": meta.timeout_seconds,
            },
            "metadata": {
                "difficulty": meta.difficulty,
                "tags": list(meta.tags),
                "hiddenFiles": touched,
            },
        })
    return records

