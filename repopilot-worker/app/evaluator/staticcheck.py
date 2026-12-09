"""static.check：对 Agent 交上来的补丁做静态校验。

它回答的问题和 ``pytest.repo`` 不同，两者**不能互相替代**：

* ``pytest.repo`` 问"行为对不对"——跑隐藏用例，过了才算修好；
* ``static.check`` 问"这份改动本身有没有硬伤"——冲突标记没清、Python 语法
  写坏了、改了不该改的目录、补丁根本对不上基线。

**绝不执行被改的代码。** 语法检查用 ``compile()``，它只解析不运行；
连 ``import`` 都不做（导入会执行模块顶层语句，等于把被测代码跑起来）。
这一条是这个算子的安全边界，改动它之前先想清楚：静态校验一旦执行代码，
它就和 pytest.repo 一样需要沙箱，而它本来是用来"在跑测试之前先拦一道"的。

判定语义（与其它算子一致）：

======================================  ==============================
情况                                    结论
======================================  ==============================
补丁为空                                 NOT_APPLICABLE（没有可校验的改动）
补丁对不上基线                           FAIL + 0（Agent 交的改动坏了）
冲突标记残留 / 语法错误 / 越界改动       FAIL + 0，逐项写进 result.checks
全部通过                                 PASS + 1
仓库检出失败、git 超时                   技术错误（可重试）
配置写错（路径非法、类型错）             技术错误（不重试）
======================================  ==============================

为什么把"补丁对不上基线"也放在这里判 FAIL：``pytest.repo`` 会先应用补丁，
它对不上时那里同样判 FAIL；两个算子对同一份补丁给出**不同**结论才是问题。
这里重判一次不是浪费——静态校验是更便宜的关卡，先跑它能把"补丁坏了"
和"补丁能用但改错了"分开，报告里才看得出失败发生在哪一层。
"""

from __future__ import annotations

import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app import git_workspace
from app.evaluator.base import (
    EvaluationDependencyError,
    EvaluationInput,
    EvaluationOutcome,
    EvaluatorConfigError,
    TraceEvents,
    agent_patch,
)

KEY = "static.check"
DEFAULT_TIMEOUT_SECONDS = 120

#: 超过这个大小的文件不做内容级检查（读进来只是为了找冲突标记与语法错误，
#: 超大文件多半是数据或产物，读它既慢又没有意义）。跳过要写进 checks，
#: 否则"检查过了"和"没检查"在报告里长得一样。
MAX_FILE_BYTES = 2 * 1024 * 1024

#: git 冲突标记只在这几个前缀**行首**出现才算残留。不匹配正文里的同名文本：
#: 补丁里新增一行解释 "<<<<<<< 是冲突标记" 是合法内容。
_CONFLICT_PREFIXES = ("<<<<<<< ", "=======", ">>>>>>> ")

#: 参与"整行等于标记"判断的只有分隔线：它没有空格可依附，必须精确匹配。
_CONFLICT_EXACT = ("=======",)


@dataclass(frozen=True)
class CheckResult:
    """单项检查的结论。``name`` 会出现在报告里，改名字等于改报告口径。"""

    name: str
    ok: bool
    detail: str = ""


class StaticCheck:
    """``static.check`` 算子。"""

    __test__ = False  # 这是算子实现，不是 pytest 测试类

    key = KEY
    #: 后端按 evaluator_type=TEST 校验 generated_by，写别的会被拒。
    generated_by = "TEST"

    def __init__(self, repo_options: git_workspace.RepoOptions | None = None) -> None:
        self.repo_options = repo_options

    def evaluate(self, data: EvaluationInput, trace: TraceEvents) -> EvaluationOutcome:
        # 所有配置项都是可选的：不配就是"不限定改动范围 + 默认超时 + 检查语法"。
        # 这一点与 test.command / judge.rubric 不同——它们必须拿到 commandKey /
        # rubricKey 才有意义，缺了是配置错误；这里缺了只是"少一道限制"。
        config = data.config if isinstance(data.config, dict) else {}
        timeout = _int_in_range(config, "timeoutSeconds", 1, 3600, DEFAULT_TIMEOUT_SECONDS)
        check_syntax = _bool(config, "checkSyntax", True)
        allowed = _path_list(config, "allowedPaths")
        denied = _path_list(config, "denyPaths")

        spec = self._repo_spec(data)
        patch = agent_patch(data, context_key=KEY)
        if isinstance(patch, EvaluationOutcome):
            return patch
        if not patch.strip():
            # 空补丁不是"改得很干净"，是"没改"。判 PASS 会让"什么都没做"
            # 在静态校验这一项上拿满分，而 pytest.repo 那边一定过不了——
            # 同一份 Run 在两项上自相矛盾，报告就不可读了。
            return EvaluationOutcome(
                verdict="NOT_APPLICABLE", score=None,
                reason="补丁为空，没有可静态校验的改动",
                evidence=[{"type": "outputPath", "path": "patch"}],
                result={"commandKey": KEY, "changedFiles": []},
                generated_by=self.generated_by)

        options = self.repo_options or git_workspace.default_repo_options()
        root = Path(tempfile.mkdtemp(prefix="repopilot-static-"))
        workdir = root / "repo"
        stages: list[dict[str, Any]] = []
        started = time.monotonic()
        try:
            head = self._prepare(spec, workdir, options)
            stages.append({"stage": "prepare_repo", "ok": True, "commit": head})

            try:
                git_workspace.apply_patch(workdir, patch, timeout=timeout)
            except git_workspace.GitWorkspaceError as exc:
                # 补丁对不上是**质量失败**：Agent 交的改动和基线不匹配。
                # 判技术故障会让它被重试，白烧预算还拿不到结论。
                stages.append({"stage": "apply_agent_patch", "ok": False,
                               "code": exc.code, "detail": _clip(exc.message, 400)})
                return EvaluationOutcome(
                    verdict="FAIL", score=0.0,
                    reason="Agent 补丁无法应用到基线提交，静态校验无从进行",
                    evidence=[{"type": "outputPath", "path": "patch"}],
                    result={"commandKey": KEY, "baseCommit": spec.base_commit,
                            "stages": stages, "checks": [],
                            "elapsedMs": _elapsed_ms(started)},
                    generated_by=self.generated_by)
            stages.append({"stage": "apply_agent_patch", "ok": True})

            # 用 collect_patch 反查"真实改了什么"：它走 git，比解析补丁文本可靠
            # （重命名、二进制、mode 变更都算在内）。
            try:
                _, changed = git_workspace.collect_patch(workdir, timeout=timeout)
            except git_workspace.GitWorkspaceError as exc:
                raise EvaluationDependencyError(exc.code, exc.message,
                                                retryable=exc.retryable) from exc
            stages.append({"stage": "collect_changes", "ok": True,
                           "changedFiles": len(changed)})

            checks = self._run_checks(workdir, changed, check_syntax, allowed, denied)
        finally:
            git_workspace.remove_tree(root)

        failed = [item for item in checks if not item.ok]
        result: dict[str, Any] = {
            "commandKey": KEY,
            "baseCommit": spec.base_commit,
            "changedFiles": changed,
            "checks": [{"name": item.name, "ok": item.ok, "detail": item.detail}
                       for item in checks],
            "stages": stages,
            "elapsedMs": _elapsed_ms(started),
        }
        evidence = [{"type": "outputPath", "path": "patch"}]

        if failed:
            return EvaluationOutcome(
                verdict="FAIL", score=0.0,
                reason=_failure_reason(failed), evidence=evidence, result=result,
                generated_by=self.generated_by)
        return EvaluationOutcome(
            verdict="PASS", score=1.0,
            reason=f"静态校验通过：{len(changed)} 个文件，无冲突标记与语法错误",
            evidence=evidence, result=result, generated_by=self.generated_by)

    # ------------------------------------------------------------------ 各项检查

    def _run_checks(self, workdir: Path, changed: list[str], check_syntax: bool,
                    allowed: list[str], denied: list[str]) -> list[CheckResult]:
        """按顺序跑全部检查，**不在第一个失败处提前返回**。

        一次把问题全列出来比"修一个报一个"省一轮：Agent 改文件时通常会同时
        犯几个错（比如既留了冲突标记又写坏语法），只报第一条等于让人猜。
        """
        return [
            scope_check(changed, allowed, denied),
            self._conflict_markers(workdir, changed),
            self._python_syntax(workdir, changed) if check_syntax
            else CheckResult("python_syntax", True, "按配置跳过（checkSyntax=false）"),
        ]

    def _conflict_markers(self, workdir: Path, changed: list[str]) -> CheckResult:
        hits: list[str] = []
        skipped: list[str] = []
        for relative in changed:
            text = _read_text(workdir / relative)
            if text is None:
                skipped.append(relative)
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                stripped = line.rstrip()
                if any(stripped.startswith(prefix) for prefix in _CONFLICT_PREFIXES) \
                        or stripped in _CONFLICT_EXACT:
                    hits.append(f"{relative}:{number}")
                    break
        detail = "未发现冲突标记"
        if hits:
            detail = "冲突标记残留：" + ", ".join(hits[:10])
        elif skipped:
            # 跳过要写出来：什么都没查和查过没问题是两件事。
            detail = f"未发现冲突标记（跳过 {len(skipped)} 个超大/二进制文件）"
        return CheckResult("conflict_markers", not hits, detail)

    def _python_syntax(self, workdir: Path, changed: list[str]) -> CheckResult:
        """``compile()`` 只解析不执行——这是本算子"绝不运行被测代码"的实现点。"""
        problems: list[str] = []
        checked = 0
        for relative in changed:
            if not relative.endswith(".py"):
                continue
            text = _read_text(workdir / relative)
            if text is None:
                continue
            checked += 1
            try:
                compile(text, relative, "exec")
            except SyntaxError as exc:
                problems.append(f"{relative}:{exc.lineno}: {exc.msg}")
            except ValueError as exc:
                # 源码里出现了 NUL 字节之类的非法内容：同样是"这份文件坏了"。
                problems.append(f"{relative}: {exc}")
        if problems:
            return CheckResult("python_syntax", False,
                               "语法错误：" + "; ".join(problems[:10]))
        return CheckResult("python_syntax", True, f"{checked} 个 Python 文件语法正常")

    # ------------------------------------------------------------------ 仓库

    def _repo_spec(self, data: EvaluationInput) -> git_workspace.RepoSpec:
        case = data.case if isinstance(data.case, dict) else {}
        try:
            spec = git_workspace.parse_repo_spec(case.get("input"))
        except git_workspace.GitWorkspaceError as exc:
            raise EvaluationDependencyError(exc.code, exc.message,
                                            retryable=exc.retryable) from exc
        if spec is None:
            raise EvaluatorConfigError(
                "static.check 需要样本提供 repoUrl 与 baseCommit；"
                f"当前样本 caseKey={case.get('caseKey')!r} 不是代码修复题")
        return spec

    def _prepare(self, spec: git_workspace.RepoSpec, workdir: Path,
                 options: git_workspace.RepoOptions) -> str:
        try:
            return git_workspace.prepare_repo(spec, workdir, options)
        except git_workspace.GitWorkspaceError as exc:
            raise EvaluationDependencyError(exc.code, exc.message,
                                            retryable=exc.retryable) from exc


# ----------------------------------------------------------------------
# 纯函数部分（可单测，不碰 git）
# ----------------------------------------------------------------------


def scope_check(changed: list[str], allowed: list[str], denied: list[str]) -> CheckResult:
    """改动范围检查。

    ``allowedPaths`` 非空时，改动必须全部落在其中之一；
    ``deniedPaths`` 里的任何改动都算越界。两者都按**目录前缀**匹配
    （``src/pathmatch`` 覆盖 ``src/pathmatch/matcher.py``）。

    都不配时只报告"未限定范围"，不判负——范围是题目要求，
    不是每个样本都会写进方案的。
    """
    outside = [path for path in changed if allowed and not _under_any(path, allowed)]
    blocked = [path for path in changed if _under_any(path, denied)]
    problems: list[str] = []
    if outside:
        problems.append("超出允许范围：" + ", ".join(outside[:10]))
    if blocked:
        problems.append("改动了禁止路径：" + ", ".join(blocked[:10]))
    if problems:
        return CheckResult("scope", False, "; ".join(problems))
    if not allowed and not denied:
        return CheckResult("scope", True, "未限定改动范围")
    return CheckResult("scope", True,
                       f"{len(changed)} 个改动文件均在允许范围内")


def _under_any(path: str, prefixes: list[str]) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def _failure_reason(failed: list[CheckResult]) -> str:
    """把多项失败压成一句能读的理由；服务端 reason 上限 4000 字符。"""
    parts = [f"{item.name}（{item.detail}）" for item in failed]
    return _clip("静态校验未通过：" + "；".join(parts), 3800)


def _read_text(path: Path) -> str | None:
    """读取文本文件；二进制、超大、读不了都返回 ``None``（调用方要如实记录）。"""
    try:
        if not path.is_file():
            return None
        with path.open("rb") as handle:
            head = handle.read(8192)
            if b"\x00" in head:
                return None
            if path.stat().st_size > MAX_FILE_BYTES:
                return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _path_list(config: dict[str, Any], key: str) -> list[str]:
    raw = config.get(key)
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise EvaluatorConfigError(f"config.{key} 必须是字符串数组")
    checked: list[str] = []
    for item in raw:
        try:
            checked.append(git_workspace.validate_relative_path(item, label=key))
        except git_workspace.GitWorkspaceError as exc:
            raise EvaluatorConfigError(exc.message) from exc
    return checked


def _int_in_range(config: dict[str, Any], key: str, low: int, high: int,
                  default: int) -> int:
    value = config.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise EvaluatorConfigError(f"config.{key} 必须是 {low}~{high} 的整数")
    return value


def _bool(config: dict[str, Any], key: str, default: bool) -> bool:
    value = config.get(key, default)
    if not isinstance(value, bool):
        raise EvaluatorConfigError(f"config.{key} 必须是布尔值")
    return value


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"
