"""受控的 git 工作区：检出代码、采集补丁、还原测试目录、应用补丁。

为什么单独一个模块
------------------

Runner 要"检出仓库 → 让 Agent 改 → 采集 diff"，评测算子要"检出仓库 →
应用 Agent 的 diff → 还原测试 → 合入隐藏测试 → 跑 pytest"。这两条链路里
**每一步的细节都必须完全一致**，否则会出现最难查的一类问题：
Runner 采出来的补丁，评测侧应用不上。

所以 git 调用、路径校验、Windows 清理全部收在这里，两边只调用函数。

安全边界
--------

* 所有 git 调用都是**参数数组** + ``shell=False``，补丁走 stdin，不拼命令行；
* ``baseCommit`` 只接受 7~40 位十六进制或一个保守的引用名，且**不允许以 ``-`` 开头**
  （否则一个构造出来的 "baseCommit" 就能变成 git 的选项）；
* ``repoUrl`` 支持三种形态：``https://``/``http://``（需显式放行）、``file://``、
  以及本地**命名仓库**（相对 ``repo_cache_dir`` 解析）。任何解析结果都必须落在
  ``repo_cache_dir`` 或显式白名单根内——数据集是外部输入，不能让它读任意本地目录；
* 补丁应用与路径还原一律带 ``--`` 分隔符，路径先做相对路径 + 防穿越校验。

错误分类
--------

:class:`GitWorkspaceError` 带 ``retryable``：

* 仓库地址/提交/路径不合法 → ``False``：配置或数据集的问题，重试一百次一样错；
* git 进程本身失败（IO、网络、锁竞争） → ``True``：交给后端的退避重试。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

#: 补丁上限。超过就不截断（截断的补丁 100% 应用不上，还会把"改动太大"伪装成
#: "补丁坏了"），而是让调用方按"改动超限"处理。
MAX_PATCH_CHARS = 512_000

#: 采集补丁 / 检出的默认超时。
DEFAULT_GIT_TIMEOUT = 120.0

#: 命名仓库的默认根目录：仓库根下的 ``var/repos``。
#:
#: 这里定义一次，配置与服务端、评测算子都从这里取——三处各写一个
#: ``parents[n]`` 时，只要有一处层级算错，就会变成"答案在 A 目录、
#: 评测去 B 目录找"，而报出来的错误是 ``REPO_NOT_FOUND``，看不出根因。
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[2] / "var" / "repos"

#: Windows 上文件占用是暂态的：进程刚退出时句柄可能还没释放。
CLEANUP_ATTEMPTS = 6
CLEANUP_BACKOFF_SECONDS = 0.5

_HEX_COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
_REF_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")

#: 与仓库内容无关的全局开关：不弹认证提示、不把非 ASCII 路径转义成 \344\270\255。
_GIT_FLAGS = ["-c", "core.autocrlf=false", "-c", "core.eol=lf",
              "-c", "core.quotepath=false", "-c", "advice.detachedHead=false"]


class GitWorkspaceError(RuntimeError):
    """git 工作区操作失败。``retryable`` 决定这是不是一次"重试就好"的失败。"""

    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class RepoSpec:
    """一条题目的仓库坐标。"""

    repo_url: str
    base_commit: str
    workdir_subpath: str | None = None


@dataclass(frozen=True)
class RepoOptions:
    """本地仓库解析策略。

    ``cache_dir`` 是命名仓库的根（数据集里写 ``repopilot-bench`` 这种名字，
    而不是绝对路径），``extra_roots`` 是额外允许的本地根（例如把题库放在别处）。
    ``allow_remote`` 默认关闭：CI 与本地验证都不该依赖外网。
    """

    cache_dir: Path
    allow_remote: bool = False
    extra_roots: tuple[Path, ...] = ()
    git_timeout: float = DEFAULT_GIT_TIMEOUT


def default_repo_options() -> RepoOptions:
    """未注入配置时的兜底策略。

    与 ``Settings.repo_options()`` 的默认值同源（都用 :data:`DEFAULT_CACHE_DIR`），
    这样单测直接构造算子、与生产走配置，两条路找的是同一个仓库目录。
    """
    return RepoOptions(cache_dir=DEFAULT_CACHE_DIR)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def parse_repo_spec(case_input: Any) -> RepoSpec | None:
    """从样题输入里取仓库坐标；没有仓库信息返回 ``None``（纯问答样本）。"""
    payload = case_input
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if not isinstance(payload, dict):
        return None

    repo_url = payload.get("repoUrl")
    base_commit = payload.get("baseCommit")
    if not isinstance(repo_url, str) or not repo_url.strip():
        return None
    if not isinstance(base_commit, str) or not base_commit.strip():
        raise GitWorkspaceError(
            "REPO_BASE_COMMIT_MISSING",
            f"样本给了 repoUrl={repo_url!r} 却没有 baseCommit；"
            "不知道要检出哪个版本就无法产出可复现的补丁",
            retryable=False)
    workdir = payload.get("workdirSubpath")
    return RepoSpec(
        repo_url=repo_url.strip(),
        base_commit=base_commit.strip(),
        workdir_subpath=workdir.strip() if isinstance(workdir, str) and workdir.strip() else None,
    )


def validate_revision(rev: str) -> str:
    """校验 baseCommit。拒绝选项注入与奇怪字符，但不猜它是否存在。"""
    value = (rev or "").strip()
    if not value:
        raise GitWorkspaceError("REPO_REV_INVALID", "baseCommit 不能为空", retryable=False)
    if value.startswith("-"):
        # 以 - 开头会被 git 当成选项：`--upload-pack=...` 这类注入就从这里进来。
        raise GitWorkspaceError(
            "REPO_REV_INVALID", f"baseCommit 不能以 '-' 开头: {value!r}", retryable=False)
    if ".." in value or " " in value or "\t" in value:
        raise GitWorkspaceError(
            "REPO_REV_INVALID", f"baseCommit 含非法字符: {value!r}", retryable=False)
    if _HEX_COMMIT.match(value) or _REF_NAME.match(value):
        return value
    raise GitWorkspaceError(
        "REPO_REV_INVALID",
        f"baseCommit 既不是 7~40 位十六进制提交号，也不是合法引用名: {value!r}",
        retryable=False)


def validate_relative_path(raw: str, *, label: str = "path") -> str:
    """校验一个"仓库内相对路径"：不允许绝对路径、不允许 ``..`` 穿越。"""
    value = (raw or "").strip().replace("\\", "/")
    if not value:
        raise GitWorkspaceError("REPO_PATH_INVALID", f"{label} 不能为空", retryable=False)
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise GitWorkspaceError(
            "REPO_PATH_INVALID", f"{label} 必须是仓库内相对路径: {raw!r}", retryable=False)
    parts = [part for part in value.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise GitWorkspaceError(
            "REPO_PATH_INVALID", f"{label} 不允许路径穿越: {raw!r}", retryable=False)
    if not parts:
        raise GitWorkspaceError("REPO_PATH_INVALID", f"{label} 规范化后为空: {raw!r}",
                                retryable=False)
    return "/".join(parts)


def resolve_source(repo_url: str, options: RepoOptions) -> str:
    """把 ``repoUrl`` 解析成可以 ``git clone`` 的地址。

    远程地址要 ``allow_remote`` 显式放行；本地路径必须落在允许的根内。
    这个检查放在 clone **之前**，是为了让"数据集写了个越界路径"当场报错，
    而不是等 clone 把半个目录树读出来之后才发现。
    """
    raw = (repo_url or "").strip()
    if not raw:
        raise GitWorkspaceError("REPO_URL_INVALID", "repoUrl 不能为空", retryable=False)

    lowered = raw.lower()
    if lowered.startswith(("http://", "https://")):
        if not options.allow_remote:
            raise GitWorkspaceError(
                "REPO_REMOTE_NOT_ALLOWED",
                f"未放行远程仓库（WORKER_REPO_ALLOW_REMOTE=false），拒绝 clone {raw}",
                retryable=False)
        return raw

    if lowered.startswith("file://"):
        target = Path(raw[len("file://"):])
    else:
        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = options.cache_dir / target

    resolved = _require_allowed(target, options)
    if not resolved.exists():
        raise GitWorkspaceError(
            "REPO_NOT_FOUND",
            f"本地仓库不存在: {resolved}（命名仓库应放在 {options.cache_dir}）",
            retryable=False)
    return str(resolved)


def _require_allowed(target: Path, options: RepoOptions) -> Path:
    resolved = target.resolve()
    roots = [options.cache_dir.resolve(), *(root.resolve() for root in options.extra_roots)]
    for root in roots:
        if resolved == root or root in resolved.parents:
            return resolved
    raise GitWorkspaceError(
        "REPO_PATH_FORBIDDEN",
        f"仓库路径 {resolved} 不在允许的根内（{', '.join(str(root) for root in roots)}）",
        retryable=False)


# ---------------------------------------------------------------------------
# 检出与采集
# ---------------------------------------------------------------------------


def prepare_repo(spec: RepoSpec, workdir: Path, options: RepoOptions) -> str:
    """把 ``spec`` 检出到 ``workdir``，返回实际检出的提交号。

    ``workdir`` 必须是空目录或不存在：调用方每次都新建，若里面已经有东西，
    说明上一次的残留没清干净——直接覆盖会让"补丁里混进了上一题的改动"。
    """
    revision = validate_revision(spec.base_commit)
    source = resolve_source(spec.repo_url, options)

    if workdir.exists() and any(workdir.iterdir()):
        raise GitWorkspaceError(
            "REPO_WORKDIR_NOT_EMPTY",
            f"工作目录非空: {workdir}（应每次新建，避免上一轮残留混进本次补丁）",
            retryable=False)
    workdir.parent.mkdir(parents=True, exist_ok=True)

    _run_git(["clone", "--quiet", "--no-checkout", "--", source, str(workdir)],
             cwd=workdir.parent, timeout=options.git_timeout, code="REPO_CLONE_FAILED")
    _run_git(["checkout", "--quiet", "--detach", revision],
             cwd=workdir, timeout=options.git_timeout, code="REPO_CHECKOUT_FAILED")
    head = _run_git(["rev-parse", "HEAD"], cwd=workdir, timeout=30,
                    code="REPO_HEAD_FAILED").stdout.strip()
    if not head:
        raise GitWorkspaceError("REPO_HEAD_FAILED", "检出后拿不到 HEAD", retryable=True)
    return head


def collect_patch(workdir: Path, *, max_chars: int = MAX_PATCH_CHARS,
                  timeout: float = DEFAULT_GIT_TIMEOUT) -> tuple[str, list[str]]:
    """采集"相对 HEAD 的全部改动"，返回 ``(patch, changed_files)``。

    用 ``git add -N`` 而不是 ``git add``：前者只登记"这个路径我打算加"，
    于是新增文件也会出现在 ``git diff`` 里，而**暂存区内容不会被改动**。
    直接 ``git add`` 会把 Agent 的改动搬进索引，后续任何一次 ``git checkout -- .``
    都会把它当成"已提交内容"而还原不掉。
    """
    _run_git(["add", "-A", "-N", "."], cwd=workdir, timeout=timeout,
             code="REPO_STAGE_FAILED")
    try:
        names_output = _run_git(["diff", "--name-only", "HEAD"], cwd=workdir,
                                timeout=timeout, code="REPO_DIFF_FAILED").stdout
        patch = _run_git(["diff", "--binary", "--no-color", "--no-ext-diff", "HEAD"],
                         cwd=workdir, timeout=timeout, code="REPO_DIFF_FAILED").stdout
    finally:
        # 撤销 intent-to-add，把索引恢复原样
        _run_git(["reset", "--quiet"], cwd=workdir, timeout=timeout,
                 code="REPO_RESET_FAILED", check=False)

    changed = [line.strip() for line in names_output.splitlines() if line.strip()]
    if len(patch) > max_chars:
        raise GitWorkspaceError(
            "REPO_PATCH_TOO_LARGE",
            f"改动补丁 {len(patch)} 字符，超过上限 {max_chars}；"
            "截断的补丁无法应用，因此这条 Run 按'改动超限'处理",
            retryable=False)
    return patch, changed


def apply_patch(workdir: Path, patch: str, *, timeout: float = DEFAULT_GIT_TIMEOUT,
                allow_empty: bool = False) -> bool:
    """把 unified diff 应用到工作区；返回是否真的应用了。

    ``git apply`` 失败**不代表**技术故障：Agent 产出的补丁可能本来就对不上
    （改了上下文、删了不该删的行）。这类失败由调用方判为"修复失败"，
    而不是"平台崩了"，所以这里抛的是普通的 :class:`GitWorkspaceError`
    （``retryable=False``），让调用方自己决定措辞。
    """
    if not patch.strip():
        if allow_empty:
            return False
        raise GitWorkspaceError("REPO_PATCH_EMPTY", "补丁为空", retryable=False)
    _run_git(["apply", "--whitespace=nowarn", "-"], cwd=workdir, timeout=timeout,
             code="REPO_PATCH_APPLY_FAILED", stdin_bytes=patch.encode("utf-8"))
    return True


def restore_paths(workdir: Path, revision: str, paths: Iterable[str], *,
                  timeout: float = DEFAULT_GIT_TIMEOUT) -> None:
    """把 ``paths`` 还原成``revision``里的样子，并删除这些路径下的新增文件。

    防作弊的关键一步：Agent 改测试文件（把断言改成 ``assert True``）在自己那边
    当然能过。评测前把测试目录整体还原，它改的就全部失效了。
    ``git clean`` 是必须的——``git checkout`` 只还原已跟踪文件，
    Agent 新建的 ``conftest.py`` / 额外的测试文件不会被动到。
    """
    checked = [validate_relative_path(path, label="testPaths") for path in paths]
    if not checked:
        return
    rev = validate_revision(revision)
    completed = _run_git(["checkout", "--quiet", rev, "--", *checked], cwd=workdir,
                         timeout=timeout, code="REPO_RESTORE_FAILED", check=False)
    if completed.returncode != 0:
        # 该路径在 base 提交里根本不存在（例如数据集的 testPaths 写错了）：
        # 这时没有"可还原的版本"，保留 clean 就够；但要把情况说清楚，
        # 否则防作弊这一步静默失效，而它失效时评测照样返回 PASS。
        tracked = _run_git(["ls-tree", "-r", "--name-only", rev, "--", *checked],
                           cwd=workdir, timeout=timeout, code="REPO_RESTORE_FAILED")
        if tracked.stdout.strip():
            detail = (completed.stderr or completed.stdout or "").strip()[:400]
            raise GitWorkspaceError(
                "REPO_RESTORE_FAILED",
                f"还原 {', '.join(checked)} 失败: {detail}；"
                "这会把 Agent 改过的测试当成基线，必须当技术故障处理",
                retryable=False)
    _run_git(["clean", "-fdq", "--", *checked], cwd=workdir,
             timeout=timeout, code="REPO_CLEAN_FAILED")


# ---------------------------------------------------------------------------
# 进程与清理
# ---------------------------------------------------------------------------


def _run_git(args: list[str], *, cwd: Path, timeout: float, code: str,
             stdin_bytes: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """执行 git。失败按 ``code`` 抛 :class:`GitWorkspaceError`。

    **一律走字节模式，然后在外面显式解码**。原因不是洁癖：``text=True`` 时
    Windows 会把写入 stdin 的 ``\\n`` 翻译成 ``\\r\\n``，于是喂给 ``git apply``
    的补丁每一行都多一个 CR，报出来的是
    ``patch does not apply``——看起来像补丁坏了，实际是传输层改了内容。
    """
    argv = ["git", *_GIT_FLAGS, *args]
    env = {**os.environ,
           # 绝不能弹交互式认证：Worker 是无人值守进程，卡在那里只会等到超时。
           "GIT_TERMINAL_PROMPT": "0",
           "GIT_ASKPASS": "",
           "GCM_INTERACTIVE": "never"}
    try:
        completed = subprocess.run(  # noqa: S603 - 参数数组，无 shell
            argv, cwd=str(cwd), input=stdin_bytes if stdin_bytes is not None else b"",
            capture_output=True, timeout=timeout, check=False, env=env)
    except subprocess.TimeoutExpired as exc:
        raise GitWorkspaceError(code, f"git {args[0]} 超过 {timeout}s 未结束",
                               retryable=True) from exc
    except OSError as exc:
        raise GitWorkspaceError(code, f"无法执行 git: {exc}", retryable=True) from exc

    stdout = (completed.stdout or b"").decode("utf-8", "replace")
    stderr = (completed.stderr or b"").decode("utf-8", "replace")
    if completed.returncode != 0 and check:
        detail = (stderr or stdout or "").strip()[:800]
        raise GitWorkspaceError(code, f"git {args[0]} 失败: {detail}", retryable=True)
    return subprocess.CompletedProcess(argv, completed.returncode, stdout, stderr)


def remove_tree(path: Path, *, attempts: int = CLEANUP_ATTEMPTS) -> bool:
    """删除工作目录，先清只读位。返回是否删干净。

    Windows 上 ``.git/objects/pack/*.pack`` 常带只读属性，``shutil.rmtree`` 会
    直接抛 ``PermissionError``；而 ``ignore_errors=True`` 会静默留下半个仓库，
    下次 "工作目录非空" 的报错就来了，现场却不在了。所以逐项清位重试，
    最后如实返回结果，不假装清掉了。
    """
    if not path.exists():
        return True

    def _clear(func, target, _exc):  # noqa: ANN001 - shutil 回调签名
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            func(target)
        except OSError:
            if os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=True)
            else:
                Path(target).unlink(missing_ok=True)

    for attempt in range(attempts):
        if not path.exists():
            return True
        try:
            try:
                shutil.rmtree(path, onexc=_clear)
            except TypeError:  # Python 3.11 及更早叫 onerror
                shutil.rmtree(path, onerror=_clear)
        except OSError:
            if attempt + 1 >= attempts:
                break
            time.sleep(CLEANUP_BACKOFF_SECONDS * (attempt + 1))
    return not path.exists()
