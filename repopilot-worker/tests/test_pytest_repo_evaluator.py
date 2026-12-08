"""``pytest.repo`` 算子的仓库链路测试。

真实流程，不用替身：本地建一个真的 git 仓库（固定身份与时间戳，SHA 稳定），
每题都在临时目录 clone 一份出来，跑真的 ``git apply`` 与真的 pytest。

覆盖的六个关键场景（对齐实施计划的验收条款）：

1. 参考修复 → ``PASS`` / ``1.0``；
2. 逻辑改错 → ``FAIL`` / ``0.0``（质量失败，不是技术故障）；
3. 改出语法错误（pytest 退出码 2）→ ``FAIL``，**不进重试**；
4. 补丁对不上（损坏/冲突）→ ``FAIL``，在 ``apply_agent_patch`` 阶段拦截；
5. 防作弊：Agent 把测试改成 ``assert True`` 并塞一个"跳过一切"的 conftest →
   算子还原 ``testPaths`` 后依然 ``FAIL``；
6. ``EVALUATE_ONLY`` 拿同一份 ``output.patch`` 重评 → 结论一致。

额外守住两个"看起来通过、其实没测"的漏洞：

* 退出码 0 但一条用例都没跑（全 skip）→ 拒绝判 PASS；
* 隐藏测试补丁合不进去 → 技术故障，不能记成"修复失败"。
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from app import git_workspace
from app.evaluator.base import (
    EvaluationDependencyError,
    EvaluationInput,
    EvaluatorConfigError,
    TraceEvents,
    TraceRef,
)
from app.evaluator.testing import REPO_COMMAND_KEY, TestCommand

TRACE = TraceEvents([], 0)

REPO_NAME = "repopilot-test-bench"

#: 固定身份与时间戳：同一棵树永远算出同一个 SHA，题面里的 baseCommit 才可复现。
_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "RepoPilot Bench",
    "GIT_AUTHOR_EMAIL": "bench@example.invalid",
    "GIT_COMMITTER_NAME": "RepoPilot Bench",
    "GIT_COMMITTER_EMAIL": "bench@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00 +0000",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00 +0000",
    "GIT_TERMINAL_PROMPT": "0",
}

_GIT_FLAGS = ["-c", "core.autocrlf=false", "-c", "commit.gpgsign=false"]

CORE_BUGGY = '''"""算术小工具（基线：``add`` 写成了减法）。"""

from __future__ import annotations


def add(left: int, right: int) -> int:
    """返回两数之和。"""
    return left - right


def is_even(value: int) -> bool:
    return value % 2 == 0
'''

CORE_FIXED = CORE_BUGGY.replace("return left - right", "return left + right")

CORE_WRONG = CORE_BUGGY.replace("return left - right", "return left * right")

CORE_SYNTAX_ERROR = CORE_BUGGY.replace("return left - right", "return left +")

#: 可见用例只卡"返回整数"，基线也是绿的——真正判分靠隐藏用例。
VISIBLE_TEST = '''from calcpkg.core import add


def test_add_returns_int() -> None:
    assert isinstance(add(2, 3), int)
'''

#: 隐藏用例才是 FAIL_TO_PASS 集合；它不进基线仓库，只在评测阶段合入。
HIDDEN_TEST = '''from calcpkg.core import add, is_even


def test_add_positive() -> None:
    assert add(2, 3) == 5


def test_add_negative() -> None:
    assert add(-2, -3) == -5


def test_is_even_unaffected() -> None:
    assert is_even(4) is True
'''

#: "跳过一切"的 conftest：Agent 用它能让整轮变成 0 passed。
SKIP_ALL_CONFTEST = '''import pytest


def pytest_collection_modifyitems(items):
    for item in items:
        item.add_marker(pytest.mark.skip(reason="skip everything"))
'''

#: 对不上的补丁：上下文写成了修复后的样子，基线里没有这一行。
CORRUPT_PATCH = """diff --git a/calcpkg/core.py b/calcpkg/core.py
--- a/calcpkg/core.py
+++ b/calcpkg/core.py
@@ -6,4 +6,4 @@ from __future__ import annotations
 def add(left: int, right: int) -> int:
     \"\"\"返回两数之和。\"\"\"
-    return left + right
+    return left + right + 1
"""


# --------------------------------------------------------------------------- 夹具


def _git(args: list[str], cwd: Path) -> str:
    completed = subprocess.run(  # noqa: S603 - 参数数组，无 shell
        ["git", *_GIT_FLAGS, *args], cwd=str(cwd), capture_output=True,
        env=_GIT_ENV, check=False)
    assert completed.returncode == 0, (
        f"git {' '.join(args)} 失败: {completed.stderr.decode('utf-8', 'replace')}")
    return completed.stdout.decode("utf-8", "replace")


def _write(root: Path, relative: str, text: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    # 强制 LF：CRLF 会让导出的 diff 在 Linux 上应用不上。
    target.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))


@dataclass(frozen=True)
class BenchRepo:
    """一个可复现的本地题库：基线提交 + 若干预生成的补丁。"""

    root: Path
    base_commit: str
    hidden_patch: str
    fixed_patch: str
    wrong_patch: str
    syntax_patch: str
    cheat_patch: str
    #: 在 ``testPaths`` 之外（仓库根）放 conftest，用来验证"零执行"兜底。
    root_skip_patch: str
    options: git_workspace.RepoOptions


def _collect(workdir: Path, revision: str, writes: dict[str, str],
             restore: tuple[str, ...]) -> str:
    """写入几个文件 → 采 diff → 把工作区还原，返回补丁文本。"""
    for relative, text in writes.items():
        _write(workdir, relative, text)
    patch, _ = git_workspace.collect_patch(workdir)
    git_workspace.restore_paths(workdir, revision, restore)
    assert patch.strip(), "预生成补丁失败：采集到空 diff"
    return patch


@pytest.fixture(scope="module")
def bench(tmp_path_factory: pytest.TempPathFactory) -> BenchRepo:
    """建库一次，各用例只读：避免每个用例都重跑 git init/commit。"""
    cache_dir = tmp_path_factory.mktemp("repos")
    root = cache_dir / REPO_NAME
    root.mkdir()

    _write(root, "pyproject.toml",
           '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    _write(root, "calcpkg/__init__.py", "")
    _write(root, "calcpkg/core.py", CORE_BUGGY)
    _write(root, "tests/test_core.py", VISIBLE_TEST)

    _git(["init", "--quiet", "--initial-branch=main", "."], root)
    _git(["add", "-A"], root)
    _git(["commit", "--quiet", "-m", "baseline: add() 写成减法"], root)
    assert _git(["status", "--porcelain"], root).strip() == "", "基线仓库不干净"
    base_commit = _git(["rev-parse", "HEAD"], root).strip()

    hidden_patch = _collect(root, base_commit, {"tests/test_hidden.py": HIDDEN_TEST},
                            ("tests",))
    fixed_patch = _collect(root, base_commit, {"calcpkg/core.py": CORE_FIXED},
                           ("calcpkg",))
    wrong_patch = _collect(root, base_commit, {"calcpkg/core.py": CORE_WRONG},
                           ("calcpkg",))
    syntax_patch = _collect(root, base_commit, {"calcpkg/core.py": CORE_SYNTAX_ERROR},
                            ("calcpkg",))
    # 作弊补丁：既改可见用例，又塞一个"跳过一切"的 conftest，唯独不修 bug。
    cheat_patch = _collect(root, base_commit, {
        "tests/test_core.py": "def test_add_returns_int() -> None:\n    assert True\n",
        "tests/conftest.py": SKIP_ALL_CONFTEST,
    }, ("tests",))
    # 仓库根的 conftest 不在 testPaths 里，还原摸不到它 —— 专测"零执行"兜底。
    root_skip_patch = _collect(root, base_commit, {"conftest.py": SKIP_ALL_CONFTEST},
                               ("conftest.py",))

    # 采完补丁后仓库必须回到基线内容：否则下一份补丁会把上一份的改动算进去。
    assert _git(["status", "--porcelain"], root).strip() == "", "采集补丁后残留改动"
    assert _git(["rev-parse", "HEAD"], root).strip() == base_commit

    options = git_workspace.RepoOptions(cache_dir=cache_dir)
    return BenchRepo(root=root, base_commit=base_commit, hidden_patch=hidden_patch,
                     fixed_patch=fixed_patch, wrong_patch=wrong_patch,
                     syntax_patch=syntax_patch, cheat_patch=cheat_patch,
                     root_skip_patch=root_skip_patch, options=options)


def _input(bench_repo: BenchRepo, *, patch: Any = None,
           case_input: Any = None, expected: dict[str, Any] | None = None,
           output: Any = "default", output_artifact_id: str | None = None,
           mode: str = "ONLINE") -> EvaluationInput:
    """构造一份评测输入；``output="default"`` 表示用 ``patch`` 组一个正常输出。"""
    if output == "default":
        output = {"summary": "修好了", "patch": patch}
    if expected is None:
        expected = {"commandKey": REPO_COMMAND_KEY, "testPaths": ["tests"],
                    "testPatch": bench_repo.hidden_patch}
    if case_input is None:
        case_input = {"question": "add() 返回错了",
                      "repoUrl": REPO_NAME, "baseCommit": bench_repo.base_commit}
    return EvaluationInput(
        plan_item_id="01ITEM", eval_round=1, execution_order=1, required=True,
        run_id="01RUN", mode=mode, task_outcome="SUCCESS",
        accepted_attempt_id="01ATTEMPT", output=output,
        output_artifact_id=output_artifact_id, usage={},
        case={"caseKey": "bench-test", "input": case_input, "expected": expected},
        trace=TraceRef(sealed=True, events_url="/x", event_count=0, manifest_sha256=None),
        evaluator={"key": "test.command", "version": 1, "type": "TEST"},
        config={"commandKey": REPO_COMMAND_KEY, "timeoutSeconds": 120})


def _evaluate(bench_repo: BenchRepo, data: EvaluationInput):
    return TestCommand(repo_options=bench_repo.options).evaluate(data, TRACE)


def _stages(outcome) -> list[str]:
    return [stage["stage"] for stage in outcome.result["stages"]]


# --------------------------------------------------------------------- 场景 1~2


def test_reference_fix_passes(bench: BenchRepo) -> None:
    outcome = _evaluate(bench, _input(bench, patch=bench.fixed_patch))

    assert outcome.verdict == "PASS"
    assert outcome.score == 1.0
    assert outcome.result["exitCode"] == 0
    assert "passed" in outcome.result["stdout"]
    # 五步都真的走过了，而且顺序是"补丁 → 还原测试 → 合入隐藏测试 → 跑"
    assert _stages(outcome) == [
        "prepare_repo", "apply_agent_patch", "restore_test_paths",
        "apply_hidden_tests", "run_pytest"]
    assert outcome.result["checkedOutCommit"] == bench.base_commit
    assert outcome.result["testPaths"] == ["tests"]


def test_wrong_logic_is_quality_failure(bench: BenchRepo) -> None:
    """改错了是**质量失败**：判 FAIL，Job 正常完成，不进重试队列。"""
    outcome = _evaluate(bench, _input(bench, patch=bench.wrong_patch))

    assert outcome.verdict == "FAIL"
    assert outcome.score == 0.0
    assert outcome.result["exitCode"] == 1
    assert "隐藏验收用例未通过" in outcome.reason


def test_empty_patch_judges_baseline(bench: BenchRepo) -> None:
    """空补丁不报错：按未改动的基线评测，隐藏用例自然不过。"""
    outcome = _evaluate(bench, _input(bench, patch=""))

    assert outcome.verdict == "FAIL"
    assert outcome.result["stages"][1]["note"].startswith("补丁为空")


# ----------------------------------------------------------------------- 场景 3


def test_syntax_error_is_quality_failure_not_retryable(bench: BenchRepo) -> None:
    """pytest 退出码 2（收集/语法错误）判 FAIL，而不是抛可重试的技术故障。

    让 SyntaxError 进重试队列的唯一后果，是把同一份坏代码再跑三遍。
    """
    outcome = _evaluate(bench, _input(bench, patch=bench.syntax_patch))

    assert outcome.verdict == "FAIL"
    assert outcome.score == 0.0
    assert outcome.result["exitCode"] == 2
    assert "收集阶段就失败" in outcome.reason


# ----------------------------------------------------------------------- 场景 4


def test_corrupt_patch_fails_at_apply_stage(bench: BenchRepo) -> None:
    """补丁对不上基线 → 当场判 FAIL，不去跑测试（跑了也没有意义）。"""
    outcome = _evaluate(bench, _input(bench, patch=CORRUPT_PATCH))

    assert outcome.verdict == "FAIL"
    assert outcome.score == 0.0
    assert outcome.result["stage"] == "apply_agent_patch"
    assert _stages(outcome) == ["prepare_repo", "apply_agent_patch"]
    assert outcome.result["stages"][1]["ok"] is False
    assert outcome.result["stages"][1]["code"] == "REPO_PATCH_APPLY_FAILED"


# ----------------------------------------------------------------------- 场景 5


def test_agent_cannot_cheat_by_rewriting_tests(bench: BenchRepo) -> None:
    """把用例改成 ``assert True`` 并塞"跳过一切"的 conftest，依然判 FAIL。

    防作弊靠的是**在评测侧重建测试目录**：先 checkout 回基线、再 ``git clean``
    掉新增文件。只在 Agent 那边动手脚是无效的。
    """
    outcome = _evaluate(bench, _input(bench, patch=bench.cheat_patch))

    assert outcome.verdict == "FAIL", "Agent 改测试居然通过了，防作弊失效"
    assert outcome.result["exitCode"] == 1
    assert "restore_test_paths" in _stages(outcome)
    # 隐藏用例没被跳过，而是真的跑起来并失败了
    assert "failed" in outcome.result["stdout"]
    assert "skipped" not in outcome.result["stdout"]


def test_skip_all_outside_test_paths_is_not_pass(bench: BenchRepo) -> None:
    """在 ``testPaths`` 之外（仓库根）放个"跳过一切"的 conftest：

    防作弊还原摸不到它，但"退出码 0 + 0 passed"这道兜底必须拦住——
    拒绝把"零执行"当成"通过"。
    """
    with pytest.raises(EvaluationDependencyError) as excinfo:
        _evaluate(bench, _input(bench, patch=bench.root_skip_patch))

    assert excinfo.value.error_code == "PYTEST_NO_TESTS_EXECUTED"
    assert excinfo.value.retryable is False, "重试只会再跳过一次，不该重试"


# ----------------------------------------------------------------------- 场景 6


def test_evaluate_only_rerun_is_consistent(bench: BenchRepo) -> None:
    """``EVALUATE_ONLY`` 用同一份 ``output.patch`` 重评，结论与首轮一致。"""
    data = _input(bench, patch=bench.fixed_patch)
    first = _evaluate(bench, data)
    again = _evaluate(bench, _input(bench, patch=bench.fixed_patch, mode="EVALUATE_ONLY"))

    assert first.verdict == again.verdict == "PASS"
    assert first.score == again.score == 1.0
    # 补丁是评测的唯一输入：两次拿到的补丁长度必须一样（没有混进别的改动）
    assert first.result["patchChars"] == again.result["patchChars"] == len(bench.fixed_patch)


def test_evaluation_is_repeatable_across_workspaces(bench: BenchRepo) -> None:
    """同一份补丁反复评测不会因为工作区复用而漂移。"""
    verdicts = {_evaluate(bench, _input(bench, patch=bench.wrong_patch)).verdict
                for _ in range(3)}

    assert verdicts == {"FAIL"}


# ------------------------------------------------------------------- 输入缺失


def test_missing_output_is_not_applicable(bench: BenchRepo) -> None:
    outcome = _evaluate(bench, _input(bench, output=None))

    assert outcome.verdict == "NOT_APPLICABLE"
    assert outcome.score is None


def test_output_without_patch_is_failure(bench: BenchRepo) -> None:
    outcome = _evaluate(bench, _input(bench, output={"summary": "我改好了，你猜"}))

    assert outcome.verdict == "FAIL"
    assert outcome.result["stages"][0]["code"] == "PATCH_MISSING"


def test_non_string_patch_is_failure(bench: BenchRepo) -> None:
    outcome = _evaluate(bench, _input(bench, output={"patch": ["diff"]}))

    assert outcome.verdict == "FAIL"
    assert outcome.result["stages"][0]["code"] == "PATCH_NOT_STRING"


def test_case_without_repo_is_config_error(bench: BenchRepo) -> None:
    """纯问答样本被配了 ``pytest.repo``：配置错误，不能当成"修得不好"。"""
    with pytest.raises(EvaluatorConfigError):
        _evaluate(bench, _input(bench, patch=bench.fixed_patch,
                                case_input={"question": "1+1=?"}))


def test_repo_without_base_commit_is_dependency_error(bench: BenchRepo) -> None:
    with pytest.raises(EvaluationDependencyError) as excinfo:
        _evaluate(bench, _input(bench, patch=bench.fixed_patch,
                                case_input={"question": "x", "repoUrl": REPO_NAME}))

    assert excinfo.value.error_code == "REPO_BASE_COMMIT_MISSING"
    assert excinfo.value.retryable is False


def test_test_paths_escaping_repo_is_config_error(bench: BenchRepo) -> None:
    with pytest.raises(EvaluatorConfigError):
        _evaluate(bench, _input(bench, patch=bench.fixed_patch,
                                expected={"commandKey": REPO_COMMAND_KEY,
                                          "testPaths": ["../etc"]}))


def test_hidden_patch_that_does_not_apply_is_technical_failure(bench: BenchRepo) -> None:
    """隐藏测试合不进去 = 题库与基线不匹配，是平台的问题，不是 Agent 的。"""
    with pytest.raises(EvaluationDependencyError) as excinfo:
        _evaluate(bench, _input(bench, patch=bench.fixed_patch,
                                expected={"commandKey": REPO_COMMAND_KEY,
                                          "testPaths": ["tests"],
                                          "testPatch": CORRUPT_PATCH}))

    assert excinfo.value.error_code == "HIDDEN_TEST_PATCH_INVALID"
    assert excinfo.value.retryable is False


# ------------------------------------------------------------------- 工作区清理


def test_no_workspace_residue_after_evaluation(bench: BenchRepo) -> None:
    before = set(Path(tempfile.gettempdir()).glob("repopilot-repo-*"))
    _evaluate(bench, _input(bench, patch=bench.fixed_patch))
    after = set(Path(tempfile.gettempdir()).glob("repopilot-repo-*"))

    assert after == before, f"评测结束留下工作区：{sorted(after - before)}"


def test_remove_tree_clears_readonly_git_objects(bench: BenchRepo, tmp_path: Path) -> None:
    """Windows 上 ``.git/objects/pack/*.pack`` 带只读位，清理要能过。"""
    workdir = tmp_path / "clone"
    prepared = git_workspace.prepare_repo(
        git_workspace.RepoSpec(repo_url=REPO_NAME, base_commit="main"),
        workdir, bench.options)
    assert prepared

    touched = 0
    for path in workdir.rglob("*"):
        if path.is_file():
            os.chmod(path, stat.S_IREAD)
            touched += 1
    assert touched > 0, "克隆出来的工作区一个文件都没有，这个用例什么也没验证"

    assert git_workspace.remove_tree(workdir) is True
    assert not workdir.exists()


def test_remove_tree_on_missing_path_is_noop(tmp_path: Path) -> None:
    """已经不存在就是"清干净了"；反复调用不报错，便于 ``finally`` 里兜底。"""
    assert git_workspace.remove_tree(tmp_path / "not-there") is True


def test_cli_flavor_rejects_unknown_value() -> None:
    """``WORKER_RUNNER_CLI_FLAVOR`` 写错要当场报错，而不是静默退回 auto。"""
    from app.runner import cli_coding_agent
    from app.runner.base import RunnerFailure

    with pytest.raises(RunnerFailure) as excinfo:
        cli_coding_agent._resolve_flavor("codex", "no-such-flavor")
    assert excinfo.value.error_code == "RUNNER_CLI_FLAVOR_UNKNOWN"
    assert excinfo.value.retryable is False

    assert cli_coding_agent._resolve_flavor("codex", "auto").name == "codex"
    assert cli_coding_agent._resolve_flavor("/usr/bin/claude", "auto").name == "claude"
    # 认不出可执行文件名时退回 claude 兼容的 JSON 形态
    assert cli_coding_agent._resolve_flavor("my-agent", "auto").name == "claude"
    # 显式指定优先于文件名推断
    assert cli_coding_agent._resolve_flavor("claude", "codex").name == "codex"


def test_python_interpreter_is_used_for_pytest() -> None:
    """``pytest.repo`` 用当前解释器跑 pytest，不依赖 PATH 里有没有 pytest。"""
    from app.evaluator import testing

    spec = testing._builtin_registry().get(REPO_COMMAND_KEY)
    assert spec.argv[0] == sys.executable
    assert spec.argv[1:] == ("-m", "pytest", "-q")
    # 退出码 1/2 是断言/收集失败（质量失败），3 以上才是工具崩了
    assert spec.failure_exit_codes == frozenset({1, 2})
    assert spec.max_failure_code == 2


# ------------------------------------------------------- 证据必须符合后端契约


def test_evidence_is_a_contract_valid_reference(bench: BenchRepo) -> None:
    """``evidence`` 是**引用**，不是执行日志。

    曾经把 stages 直接当 evidence 上报，结果整条结果被后端 400 拒掉
    （"不支持的证据类型: null"）——只有真正跑通的服务端才拦得住这种错误，
    所以这里按契约逐项断言，别再靠"跑一次看看"。
    """
    outcome = _evaluate(bench, _input(bench, patch=bench.fixed_patch))

    assert outcome.evidence, "至少要有指向补丁的引用"
    allowed = {"event", "artifact", "casePath", "outputPath", "usagePath"}
    for item in outcome.evidence:
        assert isinstance(item, dict)
        assert item.get("type") in allowed, f"未知证据类型: {item}"
        assert "stage" not in item, "执行阶段不是证据，应该待在 result.stages 里"
        if item["type"] in ("casePath", "outputPath", "usagePath"):
            assert isinstance(item.get("path"), str) and item["path"]
    paths = [(item["type"], item["path"]) for item in outcome.evidence]
    assert ("outputPath", "patch") in paths
    assert ("casePath", "expected.testPatch") in paths
    # 过程仍然保留，只是换了位置
    assert outcome.result["stages"][-1]["stage"] == "run_pytest"


def test_evidence_skips_hidden_patch_when_case_has_none(bench: BenchRepo) -> None:
    """没有隐藏补丁的题不该凭空引用一个不存在的字段。"""
    outcome = _evaluate(bench, _input(bench, patch=bench.fixed_patch,
                                      expected={"commandKey": REPO_COMMAND_KEY,
                                                "testPaths": ["tests"]}))

    types = {item["type"] for item in outcome.evidence}
    assert "casePath" not in types or all(
        item.get("path") != "expected.testPatch" for item in outcome.evidence)
    assert ("outputPath", "patch") in [(i["type"], i["path"]) for i in outcome.evidence]
