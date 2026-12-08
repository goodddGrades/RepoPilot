"""test.command：在受控工作区里执行可信测试命令。

安全边界（对齐 `docs/modules/online-evaluation.md` 与任务边界）：

* **只认白名单键**：config 给的是 ``commandKey``，不是命令行字符串。
  命令与参数由 Worker 侧注册表固定，用户输入无法拼接成 shell；
* **参数数组、不经 shell**：``subprocess`` 传列表，``shell=False``；
* **进程组清理**：超时或取消时杀掉整个进程组，避免遗留孤儿进程占住工作区；
* **每次执行独立工作目录**：用完删除，不污染也不复用；
* **超时是技术错误，断言失败是质量失败**：进程超时 → :class:`EvaluationDependencyError`
  （可重试）；进程正常退出但退出码非零 → ``FAIL``，Job 正常完成。

两种命令形态
------------

1. **冒烟命令**（``smoke.*``）：在空临时目录里跑一段固定脚本，验证退出码语义、
   超时分离、进程组清理与输出截断。不需要仓库，也不需要网络。
2. **仓库补丁评测**（``pytest.repo``）：读 ``output.patch``，在干净副本上
   ``git apply`` → 还原测试目录（防作弊） → 合入隐藏测试 → 跑 pytest。
   这是"代码修复类样本"的评分入口，细节见 :meth:`TestCommand._evaluate_repo`。

不做的事：不声称这就是生产级沙箱。工具/网络白名单与资源限制依赖宿主机配置；
``pytest.repo`` 会把**被测代码**跑起来（它就是被测对象），真正的隔离要靠容器。
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from app import git_workspace
from app.evaluator.base import (
    MISSING,
    EvaluationDependencyError,
    EvaluationInput,
    EvaluationOutcome,
    EvaluatorConfigError,
    TraceEvents,
    resolve_path,
)

MAX_OUTPUT_CHARS = 4000
DEFAULT_TIMEOUT_SECONDS = 120

#: 仓库补丁评测的命令键。
REPO_COMMAND_KEY = "pytest.repo"

#: pytest 的退出码语义（官方文档）：
#: 0=全部通过 1=有用例失败 2=被中断/收集错误 3=内部错误 4=用法错误 5=没收集到用例。
EXIT_OK = 0
EXIT_TESTS_FAILED = 1
EXIT_INTERRUPTED = 2
EXIT_INTERNAL_ERROR = 3
EXIT_USAGE_ERROR = 4
EXIT_NO_TESTS = 5

_PASSED = re.compile(r"(\d+)\s+passed")


@dataclass(frozen=True)
class CommandSpec:
    """白名单里的一条命令。"""

    key: str
    argv: tuple[str, ...]
    description: str
    #: 退出码是否算"断言失败"。有些测试工具用 1 表示测试失败、5 表示内部错误。
    failure_exit_codes: frozenset[int] = frozenset({1})
    #: 超过这个退出码上限视为工具自身崩溃（技术问题），不是断言失败。
    max_failure_code: int = 1


@dataclass
class CommandRegistry:
    """可信命令白名单。

    内置的冒烟命令全部基于标准库、确定性、无网络、不写仓库外文件：
    它们足以验证"退出码语义、超时分离、进程组清理、输出脱敏"这条链路，
    而不需要在本机安装语言工具链。
    """

    specs: dict[str, CommandSpec] = field(default_factory=dict)

    def register(self, spec: CommandSpec) -> None:
        self.specs[spec.key] = spec

    def get(self, key: str) -> CommandSpec:
        spec = self.specs.get(key)
        if spec is None:
            raise EvaluatorConfigError(
                f"未注册的 commandKey: {key}；已注册: {', '.join(sorted(self.specs)) or '（空）'}")
        return spec


def _builtin_registry() -> CommandRegistry:
    """内置白名单。

    ``smoke.*`` 用 ``sys.executable`` 而不是 ``echo``：这样不依赖 shell 内建命令，
    也不受 PATH 劫持影响（路径在构造时固定为解释器绝对路径）。
    """
    import sys

    registry = CommandRegistry()
    interpreter = sys.executable
    registry.register(CommandSpec(
        key="smoke.pass",
        argv=(interpreter, "-c", "print('all assertions passed')"),
        description="冒烟：始终成功"))
    registry.register(CommandSpec(
        key="smoke.fail",
        argv=(interpreter, "-c",
               "import sys; print('3 passed, 1 failed'); sys.exit(1)"),
        description="冒烟：模拟测试断言失败（退出码 1）"))
    registry.register(CommandSpec(
        key="smoke.timeout",
        argv=(interpreter, "-c", "import time; time.sleep(600)"),
        description="冒烟：模拟长时间挂起，用于验证超时是技术错误"))
    registry.register(CommandSpec(
        key="smoke.internal-error",
        argv=(interpreter, "-c", "import sys; print('collection error'); sys.exit(3)"),
        description="冒烟：模拟测试工具自身崩溃（退出码 3，不算断言失败）",
        failure_exit_codes=frozenset(), max_failure_code=3))
    registry.register(CommandSpec(
        key=REPO_COMMAND_KEY,
        # 真实命令行是 `argv + 测试路径`，路径由数据集给出且已做相对路径校验。
        # 刻意不加 `-p no:cacheprovider` 之类的选项：仓库自己的 pytest 配置可能已经
        # 设了 addopts，平台再叠一层容易互相打架；缓存目录随临时工作区一起删掉就行。
        argv=(interpreter, "-m", "pytest", "-q"),
        description="仓库补丁评测：应用 output.patch 后跑 pytest（0=PASS，1/2=FAIL）",
        failure_exit_codes=frozenset({EXIT_TESTS_FAILED, EXIT_INTERRUPTED}),
        max_failure_code=EXIT_INTERRUPTED))
    return registry


class TestCommand:
    """test.command 算子。"""

    __test__ = False  # 这是算子实现，不是 pytest 测试类

    key = "test.command"
    generated_by = "TEST"

    def __init__(self, registry: CommandRegistry | None = None,
                 repo_options: git_workspace.RepoOptions | None = None) -> None:
        self.registry = registry or _builtin_registry()
        self.repo_options = repo_options

    def evaluate(self, data: EvaluationInput, trace: TraceEvents) -> EvaluationOutcome:
        config = data.config if isinstance(data.config, dict) else {}
        if not config:
            raise EvaluatorConfigError("test.command 需要 plan item config")
        command_key = config.get("commandKey")
        if not isinstance(command_key, str) or not command_key.strip():
            raise EvaluatorConfigError("config.commandKey 必须是非空字符串")
        spec = self.registry.get(command_key.strip())

        timeout = config.get("timeoutSeconds", DEFAULT_TIMEOUT_SECONDS)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 3600:
            raise EvaluatorConfigError("config.timeoutSeconds 必须是 1~3600 的整数")

        if spec.key == REPO_COMMAND_KEY:
            return self._evaluate_repo(spec, data, timeout)

        workspace = Path(tempfile.mkdtemp(prefix="repopilot-test-"))
        started = time.monotonic()
        try:
            completed = self._exec(spec, list(spec.argv), workspace, timeout)
        finally:
            # 无论成功、失败还是超时，工作区都不留痕。
            shutil.rmtree(workspace, ignore_errors=True)
        elapsed_ms = int((time.monotonic() - started) * 1000)

        return self._verdict(spec, completed, elapsed_ms)

    # ------------------------------------------------------------------ 仓库评测

    def _evaluate_repo(self, spec: CommandSpec, data: EvaluationInput,
                       timeout: int) -> EvaluationOutcome:
        """代码修复题的评分：补丁应用 → 还原测试 → 合入隐藏测试 → 跑 pytest。

        顺序不能换：

        * 必须先应用补丁、再还原测试目录。反过来会把 Agent 的补丁一起还原掉；
        * 必须先还原测试目录、再合入隐藏测试。反过来会把隐藏测试也还原掉，
          于是"隐藏测试没跑"被当成"通过了"。
        """
        case = data.case if isinstance(data.case, dict) else {}
        try:
            repo_spec = git_workspace.parse_repo_spec(case.get("input"))
        except git_workspace.GitWorkspaceError as exc:
            raise EvaluationDependencyError(exc.code, exc.message,
                                            retryable=exc.retryable) from exc
        if repo_spec is None:
            raise EvaluatorConfigError(
                "pytest.repo 需要样本提供 repoUrl 与 baseCommit；"
                f"当前样本 caseKey={case.get('caseKey')!r} 不是代码修复题")

        expected = case.get("expected") if isinstance(case.get("expected"), dict) else {}
        test_paths = self._test_paths(expected.get("testPaths"))
        test_patch = expected.get("testPatch")
        if test_patch is not None and not isinstance(test_patch, str):
            raise EvaluatorConfigError("expected.testPatch 必须是字符串（unified diff）")

        patch_outcome = self._agent_patch(data)
        if isinstance(patch_outcome, EvaluationOutcome):
            return patch_outcome
        agent_patch = patch_outcome

        options = self.repo_options or _default_repo_options()
        workspace_root = Path(tempfile.mkdtemp(prefix="repopilot-repo-"))
        workdir = workspace_root / "repo"
        stages: list[dict[str, Any]] = []
        # 结论引用的是这两样东西：被判分的补丁，与合进去的隐藏用例。
        # 只有能点回去的引用才配叫证据；执行细节留在 result.stages。
        evidence: list[dict[str, Any]] = [{"type": "outputPath", "path": "patch"}]
        if test_patch:
            evidence.append({"type": "casePath", "path": "expected.testPatch"})
        result: dict[str, Any] = {
            "commandKey": spec.key,
            "baseCommit": repo_spec.base_commit,
            "testPaths": test_paths,
            "patchChars": len(agent_patch),
        }
        started = time.monotonic()
        try:
            try:
                head = git_workspace.prepare_repo(repo_spec, workdir, options)
            except git_workspace.GitWorkspaceError as exc:
                raise EvaluationDependencyError(exc.code, exc.message,
                                                retryable=exc.retryable) from exc
            result["checkedOutCommit"] = head
            stages.append({"stage": "prepare_repo", "ok": True, "commit": head})

            if agent_patch.strip():
                try:
                    git_workspace.apply_patch(workdir, agent_patch)
                except git_workspace.GitWorkspaceError as exc:
                    # 补丁对不上是**质量失败**：Agent 交的修复和基线不匹配。
                    # 判成技术故障会让它被重试三次，白烧预算还拿不到结论。
                    stages.append({"stage": "apply_agent_patch", "ok": False,
                                   "code": exc.code, "detail": exc.message[:400]})
                    return self._outcome(
                        "FAIL", 0.0, "Agent 补丁无法应用到基线提交",
                        stages, {**result, "stage": "apply_agent_patch"},
                        int((time.monotonic() - started) * 1000), evidence)
                stages.append({"stage": "apply_agent_patch", "ok": True})
            else:
                stages.append({"stage": "apply_agent_patch", "ok": True,
                               "note": "补丁为空：按未改动基线评测"})

            try:
                git_workspace.restore_paths(workdir, head, test_paths)
            except git_workspace.GitWorkspaceError as exc:
                raise EvaluationDependencyError(exc.code, exc.message,
                                                retryable=exc.retryable) from exc
            stages.append({"stage": "restore_test_paths", "ok": True,
                           "paths": test_paths})

            if test_patch:
                try:
                    git_workspace.apply_patch(workdir, test_patch)
                except git_workspace.GitWorkspaceError as exc:
                    # 隐藏测试合不进去 = 题库或基线定义错了，不是 Agent 的问题。
                    # 必须当技术故障抛出去，否则会记成"修复失败"。
                    raise EvaluationDependencyError(
                        "HIDDEN_TEST_PATCH_INVALID",
                        f"隐藏测试合入失败（题库定义与基线不匹配）: {exc.message}",
                        retryable=False) from exc
                stages.append({"stage": "apply_hidden_tests", "ok": True})
            else:
                stages.append({"stage": "apply_hidden_tests", "ok": True,
                               "note": "该题没有隐藏测试补丁"})

            argv = [*spec.argv, *test_paths]
            completed = self._exec(spec, argv, workdir, timeout, timeout_code="PYTEST_TIMEOUT")
            stages.append({"stage": "run_pytest", "ok": True,
                           "exitCode": completed.returncode, "argv": argv[1:]})
        finally:
            git_workspace.remove_tree(workspace_root)

        elapsed_ms = int((time.monotonic() - started) * 1000)
        result.update({
            "exitCode": completed.returncode,
            "elapsedMs": elapsed_ms,
            "stdout": _clip(completed.stdout),
            "stderr": _clip(completed.stderr),
        })
        return self._repo_verdict(completed, elapsed_ms, stages, result, evidence)

    def _agent_patch(self, data: EvaluationInput) -> str | EvaluationOutcome:
        """取 ``output.patch``；取不到时返回一个结论，取到了返回补丁文本。"""
        if not data.output_present:
            return EvaluationOutcome(
                verdict="NOT_APPLICABLE", score=None,
                reason="来源缺少输出，无法评测代码修复",
                evidence=[], result={"commandKey": REPO_COMMAND_KEY}, generated_by="TEST")

        if data.output is None:
            # 只有制品 id、没有正文：这是"正文没被拉回来"，不是"Agent 没改代码"。
            # 若在这里按未改动基线判分，一份正确的修复会被算成 0 分。
            raise EvaluationDependencyError(
                "OUTPUT_ARTIFACT_NOT_LOADED",
                f"输出正文在制品 {data.output_artifact_id} 里，Worker 未回拉，"
                "无法评测代码修复",
                retryable=False)

        patch = resolve_path(data.output, "patch")
        if patch is MISSING:
            return self._outcome(
                "FAIL", 0.0, "输出里没有 patch 字段：Agent 没有产出可评测的代码改动",
                [{"stage": "read_patch", "ok": False, "code": "PATCH_MISSING"}],
                {"commandKey": REPO_COMMAND_KEY, "stage": "read_patch"}, 0)
        if not isinstance(patch, str):
            return self._outcome(
                "FAIL", 0.0, f"output.patch 必须是字符串，收到 {type(patch).__name__}",
                [{"stage": "read_patch", "ok": False, "code": "PATCH_NOT_STRING"}],
                {"commandKey": REPO_COMMAND_KEY, "stage": "read_patch"}, 0)
        return patch

    @staticmethod
    def _test_paths(raw: Any) -> list[str]:
        if raw is None:
            return []
        if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
            raise EvaluatorConfigError("expected.testPaths 必须是字符串数组")
        checked: list[str] = []
        for item in raw:
            try:
                checked.append(git_workspace.validate_relative_path(item, label="testPaths"))
            except git_workspace.GitWorkspaceError as exc:
                raise EvaluatorConfigError(exc.message) from exc
        return checked

    def _repo_verdict(self, completed: subprocess.CompletedProcess, elapsed_ms: int,
                      stages: list[dict[str, Any]], result: dict[str, Any],
                      evidence: list[dict[str, Any]]) -> EvaluationOutcome:
        """退出码 → 结论。

        ``2``（收集/语法/Import 错误）判 **FAIL** 而不是技术故障：Agent 把代码改出
        SyntaxError 就是"这次修复失败"，让它进重试队列只会把同一份坏代码再跑三遍。
        """
        code = completed.returncode
        if code == EXIT_OK:
            passed = _passed_count(completed.stdout)
            if passed == 0:
                # 退出码 0 但一条都没跑：多半是 Agent 加了全局 skip 或把用例删了。
                # 这种"零执行的成功"绝不能被当成 PASS。
                raise EvaluationDependencyError(
                    "PYTEST_NO_TESTS_EXECUTED",
                    "pytest 正常退出但没有任何用例真正执行（可能被 skip 或未收集）；"
                    "拒绝把它判成通过",
                    retryable=False)
            return self._outcome("PASS", 1.0, f"隐藏验收用例全部通过（{passed} passed）",
                                 stages, result, elapsed_ms, evidence)

        if code == EXIT_TESTS_FAILED:
            return self._outcome("FAIL", 0.0, "隐藏验收用例未通过",
                                 stages, result, elapsed_ms, evidence)
        if code == EXIT_INTERRUPTED:
            return self._outcome("FAIL", 0.0,
                                 "pytest 收集阶段就失败了（语法错误 / Import 失败 / 用例被中断）",
                                 stages, result, elapsed_ms, evidence)
        if code == EXIT_INTERNAL_ERROR:
            raise EvaluationDependencyError(
                "PYTEST_INTERNAL_ERROR", "pytest 自身内部错误（退出码 3），与修复质量无关",
                retryable=True)
        if code == EXIT_USAGE_ERROR:
            raise EvaluationDependencyError(
                "PYTEST_USAGE_ERROR", "pytest 用法错误（退出码 4），检查 testPaths 与参数",
                retryable=False)
        if code == EXIT_NO_TESTS:
            raise EvaluationDependencyError(
                "PYTEST_NO_TESTS_COLLECTED",
                "pytest 没有收集到任何用例（退出码 5）：testPaths 可能指向了空目录",
                retryable=False)
        return self._outcome("INDETERMINATE", None,
                             f"pytest 以非预期退出码 {code} 结束，无法区分断言失败与工具故障",
                             stages, result, elapsed_ms, evidence)

    # ------------------------------------------------------------------ 判定

    def _verdict(self, spec: CommandSpec, completed: subprocess.CompletedProcess,
                 elapsed_ms: int) -> EvaluationOutcome:
        code = completed.returncode
        result: dict[str, Any] = {
            "commandKey": spec.key,
            "exitCode": code,
            "elapsedMs": elapsed_ms,
            "stdout": _clip(completed.stdout),
            "stderr": _clip(completed.stderr),
        }

        if code == 0:
            return EvaluationOutcome(verdict="PASS", score=1.0,
                                     reason=f"测试命令 {spec.key} 全部通过",
                                     evidence=[], result=result, generated_by="TEST")

        if code in spec.failure_exit_codes and code <= spec.max_failure_code:
            # 测试跑完了、有断言失败：这是质量失败，Job 正常完成。
            return EvaluationOutcome(verdict="FAIL", score=0.0,
                                     reason=f"测试命令 {spec.key} 断言失败（退出码 {code}）",
                                     evidence=[], result=result, generated_by="TEST")

        # 退出码超出断言失败范围：测试工具本身崩了，不该记成"代码写错了"。
        return EvaluationOutcome(
            verdict="INDETERMINATE", score=None,
            reason=f"测试命令 {spec.key} 以非预期退出码 {code} 结束，"
                   "无法区分断言失败与工具故障",
            evidence=[], result=result, generated_by="TEST")

    @staticmethod
    def _outcome(verdict: str, score: float | None, reason: str,
                 stages: list[dict[str, Any]], result: dict[str, Any],
                 elapsed_ms: int,
                 evidence: list[dict[str, Any]] | None = None) -> EvaluationOutcome:
        """``stages`` 是给人看的执行过程，**不是**契约里的 evidence。

        服务端的 evidence 是**引用**（event / artifact / casePath / outputPath /
        usagePath），带 ``type`` 与指向字段；把 ``{"stage": ...}`` 直接塞进去会被
        校验拒掉整条结果（400 "不支持的证据类型: null"）。过程放 ``result.stages``，
        evidence 只放"这条结论引用的是哪份补丁、哪份隐藏用例"。
        """
        payload = {**result, "stages": stages, "elapsedMs": elapsed_ms}
        return EvaluationOutcome(verdict=verdict, score=score, reason=reason,
                                 evidence=list(evidence or []), result=payload,
                                 generated_by="TEST")

    # ------------------------------------------------------------------ 进程

    def _exec(self, spec: CommandSpec, argv: Sequence[str], cwd: Path, timeout: int,
              *, timeout_code: str = "TEST_COMMAND_TIMEOUT") -> subprocess.CompletedProcess:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "REPOPILOT_TEST_KEY": spec.key}
        popen_kwargs: dict[str, Any] = {"shell": False, "cwd": str(cwd), "env": env}
        if os.name == "nt":
            # 独立进程组：超时时可以连带杀掉子孙进程。
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            popen_kwargs["creationflags"] = creationflags
        else:
            popen_kwargs["start_new_session"] = True

        process = subprocess.Popen(  # noqa: S603 - 参数数组，无 shell
            list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", **popen_kwargs)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_tree(process)
            stdout, stderr = process.communicate()
            raise EvaluationDependencyError(
                timeout_code,
                f"测试命令 {spec.key} 超过 {timeout}s 未结束，已终止进程组",
                retryable=True) from None
        return subprocess.CompletedProcess(list(argv), process.returncode, stdout, stderr)


def _default_repo_options() -> git_workspace.RepoOptions:
    """未注入配置时的兜底：仓库根下的 ``var/repos``。

    与 ``Settings.repo_options()`` 的默认值一致，方便单测直接构造算子。
    """
    return git_workspace.RepoOptions(
        cache_dir=Path(__file__).resolve().parents[3] / "var" / "repos")


def _passed_count(stdout: str | None) -> int:
    """从 pytest 摘要里读"通过了几条"。

    ``-q`` 的最后一行形如 ``13 passed in 0.12s``；全 skip 时是 ``13 skipped``，
    此时返回 0——这正是"零执行的成功"，必须与"真的通过了"区分开。
    """
    matches = _PASSED.findall(stdout or "")
    return int(matches[-1]) if matches else 0


def _kill_process_tree(process: subprocess.Popen) -> None:
    """终止整个进程组；组已经退出时不抛异常。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                           capture_output=True, check=False, timeout=30)
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        # 清理失败不能掩盖原始结果：进程可能已经自己退出了。
        pass
    try:
        process.kill()
    except OSError:
        pass


def _clip(text: str | None, limit: int = MAX_OUTPUT_CHARS) -> str:
    value = (text or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit] + f"\n…(已截断，原始长度 {len(value)} 字符)"
