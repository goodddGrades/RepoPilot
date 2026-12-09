"""``static.check`` 算子的测试。

和 ``pytest.repo`` 的测试共用同一套本地题库夹具（``bench``）：两把尺子量同一份
补丁，才看得出"静态校验说不行、pytest 也说不行"是一致的，而不是各说各话。

重点守住两条容易退化的性质：

1. **绝不执行被测代码**——语法检查只 ``compile()``，不 import、不 run。
   用例里专门放了一份"一 import 就抛异常"的补丁，它必须 PASS；
   如果哪天有人把实现改成真的导入模块，这条会立刻红。
2. **失败不互相掩盖**——冲突标记、语法错误、越界改动一次全报出来，
   而不是"修一个报一个"。
"""

from __future__ import annotations

import dataclasses

import pytest
from test_pytest_repo_evaluator import (  # noqa: F401 - bench 是夹具，必须导入
    CORRUPT_PATCH,
    CORE_BUGGY,
    REPO_NAME,
    BenchRepo,
    _collect,
    bench,
)

from app import git_workspace
from app.evaluator.base import (
    EvaluationInput,
    EvaluatorConfigError,
    TraceEvents,
    TraceRef,
)
from app.evaluator.staticcheck import KEY, StaticCheck, scope_check

TRACE = TraceEvents([], 0)

#: 顶部直接抛异常的模块：只要实现真的把它 import 或 run，这条测试必炸。
EXPLODES_ON_IMPORT = '''"""一 import 就炸的模块。"""

raise RuntimeError("静态校验不应该执行到这里")


def add(left: int, right: int) -> int:
    return left + right
'''

CONFLICT_MARKED = CORE_BUGGY.replace(
    "    return left - right",
    "<<<<<<< HEAD\n    return left - right\n=======\n    return left + right\n>>>>>>> fix",
)


def _input(bench_repo: BenchRepo, *, patch: str | None,
           config: dict | None = None, case_input: dict | None = None) -> EvaluationInput:
    if case_input is None:
        case_input = {"question": "add() 返回错了",
                      "repoUrl": REPO_NAME, "baseCommit": bench_repo.base_commit}
    return EvaluationInput(
        plan_item_id="01ITEM", eval_round=1, execution_order=1, required=True,
        run_id="01RUN", mode="ONLINE", task_outcome="SUCCESS",
        accepted_attempt_id="01ATTEMPT", output={"summary": "修好了", "patch": patch},
        output_artifact_id=None, usage={},
        case={"caseKey": "bench-test", "input": case_input, "expected": {}},
        trace=TraceRef(sealed=True, events_url="/x", event_count=0, manifest_sha256=None),
        evaluator={"key": KEY, "version": 1, "type": "TEST"},
        config=config if config is not None else {})


def _evaluate(bench_repo: BenchRepo, data: EvaluationInput):
    return StaticCheck(repo_options=bench_repo.options).evaluate(data, TRACE)


def _checks(outcome) -> dict[str, dict]:
    return {item["name"]: item for item in outcome.result["checks"]}


# --------------------------------------------------------------------- 通过路径


def test_reference_fix_passes(bench: BenchRepo) -> None:
    outcome = _evaluate(bench, _input(bench, patch=bench.fixed_patch))

    assert outcome.verdict == "PASS"
    assert outcome.score == 1.0
    assert outcome.generated_by == "TEST"
    assert outcome.result["changedFiles"] == ["calcpkg/core.py"]
    assert outcome.result["stages"][0]["commit"] == bench.base_commit
    assert [stage["stage"] for stage in outcome.result["stages"]] == [
        "prepare_repo", "apply_agent_patch", "collect_changes"]
    assert all(item["ok"] for item in _checks(outcome).values())


def test_static_check_never_runs_the_patched_code(bench: BenchRepo) -> None:
    """补丁里写的是"一 import 就抛异常"，静态校验仍然 PASS。

    这条是安全边界：``compile()`` 只解析，不执行。改成 import/exec 会立刻红。
    """
    patch = _collect(bench.root, bench.base_commit,
                     {"calcpkg/core.py": EXPLODES_ON_IMPORT}, ("calcpkg",))

    outcome = _evaluate(bench, _input(bench, patch=patch))

    assert outcome.verdict == "PASS"
    assert _checks(outcome)["python_syntax"]["ok"] is True


# --------------------------------------------------------------------- 失败路径


def test_syntax_error_fails(bench: BenchRepo) -> None:
    outcome = _evaluate(bench, _input(bench, patch=bench.syntax_patch))

    assert outcome.verdict == "FAIL"
    assert outcome.score == 0.0
    assert _checks(outcome)["python_syntax"]["ok"] is False
    assert "语法错误" in outcome.reason
    assert "core.py" in outcome.reason


def test_conflict_markers_fail(bench: BenchRepo) -> None:
    patch = _collect(bench.root, bench.base_commit,
                     {"calcpkg/core.py": CONFLICT_MARKED}, ("calcpkg",))

    outcome = _evaluate(bench, _input(bench, patch=patch))

    assert outcome.verdict == "FAIL"
    assert _checks(outcome)["conflict_markers"]["ok"] is False
    assert "冲突标记残留" in _checks(outcome)["conflict_markers"]["detail"]


def test_patch_mismatch_is_quality_failure(bench: BenchRepo) -> None:
    """补丁对不上基线：判 FAIL 而不是技术故障——重试三次也还是对不上。"""
    outcome = _evaluate(bench, _input(bench, patch=CORRUPT_PATCH))

    assert outcome.verdict == "FAIL"
    assert outcome.score == 0.0
    assert outcome.result["stages"][-1]["stage"] == "apply_agent_patch"
    assert outcome.result["stages"][-1]["ok"] is False


def test_denied_paths_fail(bench: BenchRepo) -> None:
    """改了测试目录：静态校验直接拦下，不用等 pytest 那边的防作弊兜底。"""
    outcome = _evaluate(bench, _input(bench, patch=bench.cheat_patch,
                                      config={"denyPaths": ["tests"]}))

    assert outcome.verdict == "FAIL"
    assert _checks(outcome)["scope"]["ok"] is False
    assert "禁止路径" in _checks(outcome)["scope"]["detail"]


def test_allowed_paths_outside_fails(bench: BenchRepo) -> None:
    outcome = _evaluate(bench, _input(bench, patch=bench.fixed_patch,
                                      config={"allowedPaths": ["src"]}))

    assert outcome.verdict == "FAIL"
    assert "超出允许范围" in _checks(outcome)["scope"]["detail"]


def test_multiple_problems_are_reported_together(bench: BenchRepo) -> None:
    """冲突标记 + 语法错误 + 越界，一次报全。"""
    broken = CONFLICT_MARKED.replace("    return left - right", "    return left +")
    patch = _collect(bench.root, bench.base_commit,
                     {"calcpkg/core.py": broken}, ("calcpkg",))

    outcome = _evaluate(bench, _input(bench, patch=patch,
                                      config={"allowedPaths": ["src"]}))

    failed = {name for name, item in _checks(outcome).items() if not item["ok"]}
    assert failed == {"conflict_markers", "python_syntax", "scope"}


# --------------------------------------------------------------------- 边界


def test_empty_patch_is_not_applicable(bench: BenchRepo) -> None:
    """空补丁不是"改得很干净"，是"没改"——判 PASS 会让什么都不做拿满分。"""
    outcome = _evaluate(bench, _input(bench, patch="   \n"))

    assert outcome.verdict == "NOT_APPLICABLE"
    assert outcome.score is None
    assert outcome.result["changedFiles"] == []


def test_missing_patch_is_quality_failure(bench: BenchRepo) -> None:
    """输出里**没有 patch 字段**与 patch 是 null 要分开报。

    两者都是"Agent 没交改动"，但排障含义不同：前者是没产出补丁，
    后者是产出了个 null（多见于 Agent 自己写了空字段）。
    """
    absent = dataclasses.replace(_input(bench, patch=None),
                                 output={"summary": "只说了话，没改代码"})
    outcome = _evaluate(bench, absent)

    assert outcome.verdict == "FAIL"
    assert outcome.result["stages"][0]["code"] == "PATCH_MISSING"

    nulled = _evaluate(bench, _input(bench, patch=None))
    assert nulled.verdict == "FAIL"
    assert nulled.result["stages"][0]["code"] == "PATCH_NOT_STRING"


def test_pure_question_case_is_config_error(bench: BenchRepo) -> None:
    data = _input(bench, patch=bench.fixed_patch,
                  case_input={"question": "1+1?"})

    with pytest.raises(EvaluatorConfigError):
        _evaluate(bench, data)


def test_bad_config_types_are_config_errors(bench: BenchRepo) -> None:
    with pytest.raises(EvaluatorConfigError):
        _evaluate(bench, _input(bench, patch=bench.fixed_patch,
                                config={"allowedPaths": "src"}))
    with pytest.raises(EvaluatorConfigError):
        _evaluate(bench, _input(bench, patch=bench.fixed_patch,
                                config={"timeoutSeconds": 0}))


def test_scope_check_prefix_semantics() -> None:
    """前缀必须按"目录边界"匹配：``src/pathmatch`` 不能盖住 ``src/pathmatch2``。"""
    assert scope_check(["src/pathmatch/matcher.py"], ["src/pathmatch"], []).ok
    assert not scope_check(["src/pathmatch2/x.py"], ["src/pathmatch"], []).ok
    assert not scope_check(["tests/test_x.py"], [], ["tests"]).ok
    assert scope_check(["calcpkg/core.py"], [], []).detail == "未限定改动范围"


def test_registry_builds_static_check() -> None:
    from app.evaluator import registry

    evaluator = registry.build(KEY)
    assert evaluator.key == KEY
    assert evaluator.generated_by == "TEST"


def test_repo_options_default_is_shared_with_runner() -> None:
    """评测算子与 Runner 必须找同一个仓库根，否则"答案在 A、评测去 B 找"。"""
    from app.git_workspace import DEFAULT_CACHE_DIR, default_repo_options

    assert default_repo_options().cache_dir == DEFAULT_CACHE_DIR
    assert git_workspace.RepoOptions(cache_dir=DEFAULT_CACHE_DIR) == default_repo_options()
