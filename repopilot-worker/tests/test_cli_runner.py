"""真实 Runner（CLI 适配器）测试。

策略：用**桩 CLI**（``tests/fixtures/stub_coding_agent.py``）代替真实 Coding Agent，
让 CI 可重复、零外部依赖、零费用。测试聚焦适配器自身的正确性——argv 构造、
不经 shell、退出码语义、脱敏、超时与进程组清理、工作区隔离、真实用量透传——
这些正是"接了真实工具"最容易出错的地方。

真实 CLI 冒烟在 ``test_cli_runner_smoke.py``：需要本机已认证的 Coding Agent，
缺失时按 ``skip`` 明确标注为"未验证"，而不是让 CI 假装通过。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app import git_workspace
from app.runner.base import RunnerFailure, RunnerRequest, RunnerTimeout
from app.runner.cli_coding_agent import CliCodingAgentRunner

FIXTURES = Path(__file__).parent / "fixtures"
STUB_CLI = FIXTURES / "stub_coding_agent.py"

pytestmark = pytest.mark.skipif(not STUB_CLI.exists(), reason=f"桩 CLI 不存在: {STUB_CLI}")


def make_request(case_input: Any = "2 + 2 = ?", **overrides: Any) -> RunnerRequest:
    base: dict[str, Any] = {
        "run_id": "01RUN0000000000000000TEST",
        "attempt_id": "01ATT0000000000000000TEST",
        "attempt_no": 1,
        "runner_type": "CLI",
        "agent_config": {},
        "budget": {},
        "case": {"caseKey": "case-001", "input": case_input, "expected": {"answer": "4"}},
        "deadline_at": datetime.now(tz=timezone.utc) + timedelta(minutes=10),
    }
    base.update(overrides)
    return RunnerRequest(**base)


def collect() -> tuple[Any, list[Any]]:
    from app.runner.mock import build_event_collector

    return build_event_collector()


def make_runner(*, workdir_root: str | None = None,
                allowed_tools: str | None = None) -> CliCodingAgentRunner:
    """Runner 的 ``_resolve`` 指向桩脚本，其余全部是生产代码路径。

    桩脚本自己 ``#!/usr/bin/env python``；这里用当前解释器显式启动它，
    避免依赖可执行位在 Windows 上的行为差异。
    """
    runner = CliCodingAgentRunner(executable=sys.executable, extra_args=[],
                                  workdir_root=workdir_root, allowed_tools=allowed_tools)
    runner._resolve = lambda: sys.executable  # type: ignore[method-assign]
    runner.extra_args = [str(STUB_CLI)]
    return runner


def run_stub(emit: Any, *, request: RunnerRequest | None = None,
             workdir_root: str | None = None,
             allowed_tools: str | None = None) -> Any:
    runner = make_runner(workdir_root=workdir_root, allowed_tools=allowed_tools)
    runner.cli_version = lambda: "stub-coding-agent 9.9.9"  # type: ignore[method-assign]
    return runner.run(request or make_request(), emit)


def spy_argv(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """拦截 Popen，记录真实 argv 与关键 kwargs。"""
    recorded: dict[str, Any] = {}
    real_popen = subprocess.Popen

    def spy(argv: Any, **kwargs: Any) -> Any:
        if isinstance(argv, list) and "--output-format" in argv:
            recorded["argv"] = list(argv)
            recorded["shell"] = kwargs.get("shell")
            recorded["stdin"] = kwargs.get("stdin")
        return real_popen(argv, **kwargs)

    monkeypatch.setattr("app.runner.cli_coding_agent.subprocess.Popen", spy)
    return recorded


# ----------------------------------------------------------------- 基础执行


def test_successful_run_returns_output_and_real_usage() -> None:
    emit, _ = collect()

    result = run_stub(emit)

    assert result.task_outcome == "SUCCESS"
    assert result.output is not None
    assert result.output["runner"] == "CLI"
    assert result.output["exitCode"] == 0
    assert "stub answer" in result.output["answer"]
    assert "mock" not in result.output, "真实执行不能带 mock 标记冒充演练数据"


def test_real_cost_and_tokens_are_passed_through() -> None:
    """真实用量必须透传：写 0 会让 cost.budget 假通过。"""
    emit, _ = collect()

    result = run_stub(emit)

    assert result.usage is not None
    assert result.usage["inputTokens"] == 11
    assert result.usage["outputTokens"] == 7
    assert result.usage["totalTokens"] == 18
    assert result.usage["costUsd"] == pytest.approx(0.0021)
    assert result.usage["currency"] == "USD"


def test_run_started_event_records_cli_identity() -> None:
    emit, events = collect()

    run_stub(emit)

    started = [e for e in events if e.event_type == "RUN_STARTED"]
    assert len(started) == 1
    payload = started[0].payload
    assert payload["runnerType"] == "CLI"
    assert payload["cliVersion"] == "stub-coding-agent 9.9.9", "CLI 版本要可审计"


def test_events_cover_full_lifecycle_with_sequential_numbers() -> None:
    emit, events = collect()

    run_stub(emit)

    types = [e.event_type for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] == "RUN_COMPLETED"
    assert {"MODEL_REQUEST", "MODEL_RESPONSE", "OUTPUT_PRODUCED"} <= set(types)
    assert [e.sequence_no for e in events] == list(range(1, len(events) + 1))


def test_event_ids_are_unique() -> None:
    emit, events = collect()

    run_stub(emit)

    ids = [e.event_id for e in events]
    assert len(ids) == len(set(ids)), "事件 ID 重复会被后端判为重放"


# ----------------------------------------------------------------- 失败语义


def test_nonzero_exit_is_retryable_infrastructure_failure(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI 崩溃是可重试问题：不能因此消耗一个 Run。"""
    monkeypatch.setenv("STUB_MODE", "crash")
    emit, _ = collect()

    with pytest.raises(RunnerFailure) as excinfo:
        run_stub(emit)

    assert excinfo.value.error_code == "RUNNER_CLI_FAILED"
    assert excinfo.value.retryable is True


def test_stderr_with_credentials_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUB_MODE", "crash")
    emit, events = collect()

    with pytest.raises(RunnerFailure) as excinfo:
        run_stub(emit)

    assert "SECRET-VALUE" not in str(excinfo.value), "密钥绝不能进错误消息"
    assert "已脱敏" in str(excinfo.value)
    for event in events:
        assert "SECRET-VALUE" not in json.dumps(event.payload, ensure_ascii=False)


def test_malformed_response_is_non_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUB_MODE", "notjson")
    emit, _ = collect()

    with pytest.raises(RunnerFailure) as excinfo:
        run_stub(emit)

    assert excinfo.value.error_code == "RUNNER_RESPONSE_MALFORMED"
    assert excinfo.value.retryable is False, "协议不兼容重试没有意义"


def test_unauthenticated_cli_is_named_not_reported_as_malformed(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """未登录时 CLI 退出码是 0、stdout 为空、错误只在 stderr。

    不单独识别就会被归给"输出不是合法 JSON 对象"：用户看到的是一句莫名其妙的
    技术失败，而真正该做的是"去登录一次"。重试也不会好，所以不可重试。
    """
    monkeypatch.setenv("STUB_MODE", "unauthenticated")
    emit, _ = collect()

    with pytest.raises(RunnerFailure) as excinfo:
        run_stub(emit)

    assert excinfo.value.error_code == "RUNNER_NOT_AUTHENTICATED"
    assert excinfo.value.retryable is False
    # 消息要给"下一步做什么"，而不是照抄 CLI 那句 `Please use /login command`：
    # -p 模式里根本没有 /login 可用，照着敲只会再失败一次。
    assert "`claude`" in str(excinfo.value)


def test_upstream_error_envelope_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUB_MODE", "upstream-error")
    emit, _ = collect()

    with pytest.raises(RunnerFailure) as excinfo:
        run_stub(emit)

    assert excinfo.value.error_code == "RUNNER_UPSTREAM_ERROR"
    assert excinfo.value.retryable is True


def test_empty_output_is_business_failure_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    """退出码 0 但没内容：执行完成、任务失败，仍进入评测。"""
    monkeypatch.setenv("STUB_MODE", "empty")
    emit, _ = collect()

    result = run_stub(emit)

    assert result.task_outcome == "FAILURE"
    assert result.output is not None
    assert result.output["answer"] == ""
    assert "没有产生输出" in result.output["reason"]


def test_missing_cli_is_non_retryable_failure() -> None:
    runner = CliCodingAgentRunner(executable="definitely-not-installed-xyz-123")
    emit, _ = collect()

    with pytest.raises(RunnerFailure) as excinfo:
        runner.run(make_request(), emit)

    assert excinfo.value.error_code == "RUNNER_CLI_MISSING"
    assert excinfo.value.retryable is False


# ----------------------------------------------------------------- 超时与进程组


def test_timeout_raises_and_records_error_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUB_MODE", "hang")
    emit, events = collect()

    with pytest.raises(RunnerTimeout):
        run_stub(emit, request=make_request(budget={"timeoutSeconds": 1}))

    errors = [e for e in events if e.event_type == "ERROR"]
    assert errors and errors[0].payload["errorCode"] == "RUNNER_TIMEOUT"
    assert any(e.event_type == "RUN_STARTED" for e in events), "失败轨迹同样保留"


def test_grandchild_process_does_not_survive_timeout(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """超时杀的是进程组：孙进程不能在父被杀后继续运行。"""
    monkeypatch.setenv("STUB_MODE", "child")
    monkeypatch.setenv("STUB_CHILD_MARKER", str(tmp_path / "survivor.txt"))
    # 孙进程在 CHILD_DELAY 秒后才写标记；测试必须等过这个时间点才能断言"它没活下来"，
    # 否则一个真正幸存的孙进程也可能因为"还没轮到它写"而让用例假通过。
    # 等待窗口取 CHILD_DELAY + 余量：既留足 kill 完成的时间，又保证标记本该出现时一定出现过。
    child_delay = 8.0
    monkeypatch.setenv("STUB_CHILD_DELAY_SECONDS", str(int(child_delay)))
    emit, _ = collect()

    with pytest.raises(RunnerTimeout):
        run_stub(emit, request=make_request(budget={"timeoutSeconds": 1}))

    deadline = time.monotonic() + child_delay + 4.0
    while time.monotonic() < deadline:
        if (tmp_path / "survivor.txt").exists():
            break
        time.sleep(0.25)
    assert not (tmp_path / "survivor.txt").exists(), "超时后孙进程仍在运行"


def test_budget_timeout_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STUB_MODE", "hang")
    emit, _ = collect()

    started = time.monotonic()
    with pytest.raises(RunnerTimeout):
        run_stub(emit, request=make_request(budget={"timeoutSeconds": 2}))
    elapsed = time.monotonic() - started

    assert elapsed < 25, f"应在配置的 2s 附近超时，实际 {elapsed:.1f}s"


# ----------------------------------------------------------------- 工作区隔离


def test_workspace_is_recorded_then_removed(tmp_path: Path) -> None:
    emit, events = collect()

    run_stub(emit, workdir_root=str(tmp_path / "workspaces"))

    workspace = [e for e in events if e.event_type == "RUN_STARTED"][0].payload["workingDirectory"]
    assert workspace, "工作目录必须进轨迹供审计"
    assert not Path(workspace).exists(), "执行结束后必须清理"


def test_each_attempt_uses_a_distinct_workspace(tmp_path: Path) -> None:
    root = str(tmp_path / "workspaces")
    emit1, events1 = collect()
    emit2, events2 = collect()

    run_stub(emit1, request=make_request(attempt_no=1), workdir_root=root)
    run_stub(emit2, request=make_request(attempt_no=2), workdir_root=root)

    first = [e for e in events1 if e.event_type == "RUN_STARTED"][0].payload["workingDirectory"]
    second = [e for e in events2 if e.event_type == "RUN_STARTED"][0].payload["workingDirectory"]
    assert first != second, "不同 Attempt 不得共用工作目录"


def test_without_workdir_root_a_temp_directory_is_used() -> None:
    """未配置根目录时必须落在系统临时目录下，不能在进程工作目录里建 run-xxx。"""
    import tempfile

    emit, events = collect()

    run_stub(emit)

    workspace = [e for e in events if e.event_type == "RUN_STARTED"][0].payload["workingDirectory"]
    assert workspace, "无配置时也要落在临时目录"
    assert not Path(workspace).exists(), "执行完必须清理"
    # 关键：不能是相对路径（那会写进 Worker 启动目录，可能是代码仓库）
    assert Path(workspace).is_absolute()
    assert str(Path(tempfile.gettempdir())) in workspace


# ----------------------------------------------------------------- 安全性


def test_shell_is_never_used_and_argv_is_a_list(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = spy_argv(monkeypatch)
    emit, _ = collect()

    run_stub(emit)

    assert recorded["shell"] is False, "永远不经 shell"
    assert isinstance(recorded["argv"], list)
    assert recorded["stdin"] is subprocess.PIPE, "提示走 stdin，不进命令行"


def test_user_input_travels_through_stdin_not_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    """用户输入（含换行与 shell 元字符）不得出现在 argv 中。"""
    recorded = spy_argv(monkeypatch)
    hostile = "line1\nline2 --max-turns 999 $(whoami) && echo pwned"
    emit, _ = collect()

    run_stub(emit, request=make_request(case_input=hostile))

    assert recorded["argv"], "应记录到 argv"
    assert not any("$(whoami)" in str(arg) for arg in recorded["argv"])
    assert not any("pwned" in str(arg) for arg in recorded["argv"])
    assert "--max-turns" in recorded["argv"], "只有平台自己的固定参数进 argv"


def test_allowed_tools_flag_is_passed_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = spy_argv(monkeypatch)
    emit, _ = collect()

    run_stub(emit, allowed_tools="Read,Grep")

    argv = recorded["argv"]
    assert argv[argv.index("--allowedTools") + 1] == "Read,Grep"


def test_max_turns_flag_is_always_present(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = spy_argv(monkeypatch)
    emit, _ = collect()

    run_stub(emit)

    argv = recorded["argv"]
    assert argv[argv.index("--max-turns") + 1] == "8"


def test_agent_config_cli_args_are_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = spy_argv(monkeypatch)
    request = make_request(agent_config={"cliArgs": [["--model", "some-model"]]})
    emit, _ = collect()

    run_stub(emit, request=request)

    assert recorded["argv"][recorded["argv"].index("--model") + 1] == "some-model"


# ----------------------------------------------------------------- 输出解析


def test_model_reported_json_is_merged_into_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型按要求自报结构化结果时，平台把它并入 output 供算子取字段。"""
    monkeypatch.setenv("STUB_MODE", "structured")
    request = make_request(agent_config={"outputPath": "answer"})
    emit, _ = collect()

    result = run_stub(emit, request=request)

    assert result.output is not None
    assert result.output["answer"] == "4", "outputPath 字段被结构化结果覆盖"
    # 其余字段归入 structuredOutput，不污染顶层 output 的形状
    assert result.output["structuredOutput"]["confidence"] == pytest.approx(0.9)
    assert "confidence" not in {k for k in result.output if k in ("confidence",)}


def test_structured_answer_is_normalised_to_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型回数字时也要变成字符串：输出结构不能随模型摇摆。"""
    monkeypatch.setenv("STUB_MODE", "structured-number")
    request = make_request(agent_config={"outputPath": "answer"})
    emit, _ = collect()

    result = run_stub(emit, request=request)

    assert result.output is not None
    assert isinstance(result.output["answer"], str)
    assert result.output["answer"] == "391"


def test_raw_text_is_preserved_when_model_ignores_structure(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """模型没按格式输出时，保留原始文本，并如实标注未取到结构化字段。"""
    monkeypatch.setenv("STUB_MODE", "ok")
    request = make_request(agent_config={"outputPath": "answer"})
    emit, _ = collect()

    result = run_stub(emit, request=request)

    assert result.output is not None
    assert "stub answer" in result.output["answer"]
    assert "structuredOutput" not in result.output, "没有结构化结果就不该有这个键"


def test_plain_text_answer_is_used_when_no_structure_requested() -> None:
    emit, _ = collect()

    result = run_stub(emit)

    assert result.output is not None
    assert "stub answer" in result.output["answer"]
    assert "structuredOutput" not in result.output


def test_unknown_cost_is_not_invented() -> None:
    """桩报的成本必须原样透传，不能被改写或补 0。"""
    emit, _ = collect()

    result = run_stub(emit)

    assert result.usage is not None
    assert result.usage.get("costUsd") == pytest.approx(0.0021)
    assert result.usage.get("costUsd", 0) > 0

# --------------------------------------------------------------- 代码修复模式


_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "RepoPilot Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "RepoPilot Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00 +0000",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00 +0000",
}

BUGGY_SOURCE = '''def add(left, right):
    """返回两数之和。"""
    return left - right
'''

FIXED_SOURCE = BUGGY_SOURCE.replace("left - right", "left + right")


@pytest.fixture()
def repo_root(tmp_path: Path) -> Path:
    """一个只有一次提交的小仓库，用来验证"检出 → 改 → 采补丁"这条链路。"""
    root = tmp_path / "repos" / "cli-runner-repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "core.py").write_bytes(BUGGY_SOURCE.encode("utf-8"))
    for args in (["init", "--quiet", "--initial-branch=main", "."],
                 ["add", "-A"],
                 ["commit", "--quiet", "-m", "baseline"]):
        completed = subprocess.run(["git", "-c", "core.autocrlf=false", *args],
                                   cwd=str(root), capture_output=True, env=_GIT_ENV)
        assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")
    return root


def _run_in_repo(root: Path, monkeypatch: pytest.MonkeyPatch, *, subpath: str | None = None,
                 workdir_root: Path | None = None) -> Any:
    """以代码修复模式跑一次桩 CLI，返回 ``(result, events)``。"""
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(root),
                          capture_output=True, env=_GIT_ENV).stdout.decode().strip()
    case_input: dict[str, Any] = {
        "question": "add() 返回错了，请修复。",
        "repoUrl": "cli-runner-repo",
        "baseCommit": head,
    }
    if subpath:
        case_input["workdirSubpath"] = subpath

    monkeypatch.setenv("STUB_MODE", "coder")
    monkeypatch.setenv("STUB_EDIT_FILE", "pkg/core.py")
    monkeypatch.setenv("STUB_EDIT_TEXT", FIXED_SOURCE)
    emit, events = collect()
    runner = make_runner(workdir_root=str(workdir_root or (root.parent / "workspaces")))
    runner.repo_options = git_workspace.RepoOptions(cache_dir=root.parent)
    result = runner.run(make_request(case_input), emit)
    return result, events, head


def test_repo_mode_collects_patch_and_records_commit(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """代码修复模式：输出里必须有可应用的 patch，而不是一段"我修好了"的文本。"""
    result, events, head = _run_in_repo(repo_root, monkeypatch)

    assert result.task_outcome == "SUCCESS"
    output = result.output or {}
    assert output["baseCommit"] == head, "必须记录真正检出的提交，而不是题面里抄来的"
    assert output["changedFiles"] == ["pkg/core.py"]
    assert "return left + right" in output["patch"]
    assert output["patch"].startswith("diff --git"), "补丁必须是 unified diff"

    started = [event for event in events if event.event_type == "RUN_STARTED"][0]
    assert started.payload["baseCommit"] == head
    assert started.payload["cliFlavor"], "CLI 形态要进轨迹，便于事后核对参数构造"


def test_repo_mode_patch_applies_to_a_fresh_clone(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """采到的补丁能应用回干净副本——采和用两端共用 git_workspace，必须一致。"""
    result, _, head = _run_in_repo(repo_root, monkeypatch)

    fresh = tmp_path / "verify" / "clone"
    git_workspace.prepare_repo(
        git_workspace.RepoSpec(repo_url="cli-runner-repo", base_commit=head),
        fresh, git_workspace.RepoOptions(cache_dir=repo_root.parent))
    git_workspace.apply_patch(fresh, (result.output or {})["patch"])

    assert (fresh / "pkg" / "core.py").read_text(encoding="utf-8") == FIXED_SOURCE
    assert git_workspace.remove_tree(fresh)


def test_repo_mode_new_file_appears_in_patch(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """新增文件也要进补丁：``git add -N`` 而不是 ``git add``，索引不被污染。"""
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_root),
                          capture_output=True, env=_GIT_ENV).stdout.decode().strip()
    monkeypatch.setenv("STUB_MODE", "coder")
    monkeypatch.setenv("STUB_EDIT_FILE", "pkg/helper.py")
    monkeypatch.setenv("STUB_EDIT_TEXT", "def noop():\n    return None\n")
    emit, events = collect()
    runner = make_runner(workdir_root=str(repo_root.parent / "workspaces"))
    runner.repo_options = git_workspace.RepoOptions(cache_dir=repo_root.parent)

    result = runner.run(make_request({"question": "加个 helper", "repoUrl": "cli-runner-repo",
                                      "baseCommit": head}), emit)

    assert "pkg/helper.py" in (result.output or {})["patch"]
    assert "new file mode" in (result.output or {})["patch"]
    # 工作区仍然被清干净：补丁在删除之前就采完了
    workspace = [e for e in events if e.event_type == "RUN_STARTED"][0].payload["workingDirectory"]
    assert not Path(workspace).exists()


def test_repo_mode_hides_expected_from_the_agent(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """隐藏测试就在 ``expected`` 里，绝不能出现在交给 Agent 的提示里。

    提示里一旦带上 ``testPatch``，Agent 就能照着隐藏用例写死返回值——
    那样 PASS 说明不了任何事。
    """
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_root),
                          capture_output=True, env=_GIT_ENV).stdout.decode().strip()
    request = RunnerRequest(
        run_id="01RUN0000000000000000TEST", attempt_id="01ATT0000000000000000TEST",
        attempt_no=1, runner_type="CLI", agent_config={}, budget={},
        case={"caseKey": "case-repo",
              "input": {"question": "add() 返回错了", "repoUrl": "cli-runner-repo",
                        "baseCommit": head, "workdirSubpath": "pkg"},
              "expected": {"commandKey": "pytest.repo",
                           "testPatch": "SECRET-HIDDEN-TEST-PATCH",
                           "testPaths": ["tests"]}},
        deadline_at=datetime.now(tz=timezone.utc) + timedelta(minutes=10))

    from app.runner.cli_coding_agent import _build_prompt, _render_input

    input_text = _render_input(request.case)
    spec = git_workspace.parse_repo_spec(request.case["input"])
    prompt = _build_prompt(request, input_text, None, spec)

    assert "SECRET-HIDDEN-TEST-PATCH" not in prompt, "隐藏测试泄漏进提示词，题目就废了"
    assert "pytest.repo" not in prompt
    assert "add() 返回错了" in prompt, "题目本身必须交给 Agent"
    assert f"基线提交: {head}" in prompt
    assert "pkg/" in prompt, "限定改动范围要写进提示"
    assert "不要修改或新增任何测试文件" in prompt

    # 同一份 case 走完整链路：Agent 照常改代码，采补丁不受影响
    monkeypatch.setenv("STUB_MODE", "coder")
    monkeypatch.setenv("STUB_EDIT_FILE", "pkg/core.py")
    monkeypatch.setenv("STUB_EDIT_TEXT", FIXED_SOURCE)
    emit, _ = collect()
    runner = make_runner(workdir_root=str(repo_root.parent / "workspaces"))
    runner.repo_options = git_workspace.RepoOptions(cache_dir=repo_root.parent)

    result = runner.run(request, emit)
    assert result.task_outcome == "SUCCESS"

    # 题面只交 question：其余输入字段（如果有别的期望值）都不该漏进去
    assert _render_input(request.case) == "add() 返回错了"


def test_repo_mode_without_repo_options_is_non_retryable(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """样本要检出仓库，但 Runner 没配置仓库根：配置问题，重试也没用。"""
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_root),
                          capture_output=True, env=_GIT_ENV).stdout.decode().strip()
    monkeypatch.setenv("STUB_MODE", "coder")
    emit, _ = collect()
    runner = make_runner(workdir_root=str(repo_root.parent / "workspaces"))
    runner.repo_options = None

    with pytest.raises(RunnerFailure) as excinfo:
        runner.run(make_request({"question": "修", "repoUrl": "cli-runner-repo",
                                 "baseCommit": head}), emit)

    assert excinfo.value.error_code == "REPO_NOT_CONFIGURED"
    assert excinfo.value.retryable is False


def test_repo_mode_without_base_commit_is_rejected(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """有 repoUrl 没 baseCommit：不能"随便检出一个版本"，那样补丁不可复现。"""
    monkeypatch.setenv("STUB_MODE", "coder")
    emit, _ = collect()
    runner = make_runner(workdir_root=str(repo_root.parent / "workspaces"))
    runner.repo_options = git_workspace.RepoOptions(cache_dir=repo_root.parent)

    with pytest.raises(RunnerFailure) as excinfo:
        runner.run(make_request({"question": "修", "repoUrl": "cli-runner-repo"}), emit)

    assert excinfo.value.error_code == "REPO_BASE_COMMIT_MISSING"
    assert excinfo.value.retryable is False


def test_plain_qa_mode_output_has_no_patch_key() -> None:
    """纯问答样本保持原样：多出来的 ``patch`` 会让下游误以为这是代码修复题。"""
    emit, _ = collect()

    result = run_stub(emit)

    output = result.output or {}
    assert "patch" not in output
    assert "changedFiles" not in output
    assert "baseCommit" not in output


def test_codex_flavor_builds_exec_json_argv() -> None:
    """codex 走 ``exec --json -``，不是 claude 的 print 模式。"""
    from app.runner.cli_coding_agent import _build_argv, _resolve_flavor

    argv = _build_argv(_resolve_flavor("codex", "auto"), "/usr/bin/codex", [],
                       8, None, [])
    assert argv == ["/usr/bin/codex", "exec", "--json", "-"]
    # codex 用 sandbox 策略而不是权限模式：不认的参数会让它直接退出，
    # 所以这里刻意不下发 --permission-mode。
    assert "--permission-mode" not in _build_argv(
        _resolve_flavor("codex", "auto"), "/usr/bin/codex", [], 8, None, [], "acceptEdits")

    claude = _build_argv(_resolve_flavor("claude", "auto"), "/usr/bin/claude", [],
                         8, "Read,Write", [])
    assert claude[1:5] == ["-p", "--output-format", "json", "--max-turns"]
    assert "--allowedTools" in claude

    with_mode = _build_argv(_resolve_flavor("claude", "auto"), "/usr/bin/claude", [],
                            8, "Read,Write", [], "acceptEdits")
    assert with_mode[with_mode.index("--permission-mode") + 1] == "acceptEdits"
    # 权限模式必须排在工具白名单之前：参数按顺序生效，
    # "先声明放行 -> 再收窄到白名单" 与 "先收窄 -> 再全局放行" 行为不同。
    assert with_mode.index("--permission-mode") < with_mode.index("--allowedTools")


# ---------------------------------------------------------- 无头权限与用量兼容


def _argv_of(monkeypatch: pytest.MonkeyPatch, **runner_kwargs: Any) -> list[str]:
    """跑一次桩 CLI，返回它真实拿到的 argv。"""
    recorded = spy_argv(monkeypatch)
    emit, _ = collect()
    runner = CliCodingAgentRunner(executable=sys.executable, extra_args=[str(STUB_CLI)],
                                  workdir_root=None, **runner_kwargs)
    runner._resolve = lambda: sys.executable  # type: ignore[method-assign]
    runner.cli_version = lambda: "stub-coding-agent 9.9.9"  # type: ignore[method-assign]
    runner.run(make_request(), emit)
    return recorded["argv"]


def test_permission_mode_is_passed_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """无头 ``-p`` 没有 TTY：不放行文件编辑，Agent 只能读不能写。

    这个参数缺了会表现成"Agent 说不用改、补丁为空、退出码 0"——
    稳定 0 分但没有任何报错，是最难查的一类。
    """
    argv = _argv_of(monkeypatch)

    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"


def test_permission_mode_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI 不认这个参数时能被显式关掉，而不是只能改代码。"""
    argv = _argv_of(monkeypatch, permission_mode=None)

    assert "--permission-mode" not in argv


def test_codebuddy_gets_an_explicit_server_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """codebuddy 每次启动都要起一个本地 server，不给端口就固定抢 49813。

    同机若还跑着别的 codebuddy 内核进程（WorkBuddy 自己就是），它正占着 49813，
    于是每次都在"连模型之前"就失败：``Failed to start server. Is port 49813
    in use?``——看起来像模型/网络问题，实际是端口冲突。
    """
    argv = _argv_of(monkeypatch, flavor="codebuddy")

    assert argv[argv.index("--port") + 1] == "0"


def test_claude_is_not_given_a_port_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """claude 没有这个参数，下发了会让它直接退出。"""
    argv = _argv_of(monkeypatch)

    assert "--port" not in argv


def test_server_port_can_be_pinned_or_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """要固定端口便于排查时可以指定；CLI 不认时也可以关掉。"""
    pinned = _argv_of(monkeypatch, flavor="codebuddy", server_port="18099")
    assert pinned[pinned.index("--port") + 1] == "18099"

    off = _argv_of(monkeypatch, flavor="codebuddy", server_port=None)
    assert "--port" not in off


# ------------------------------------------- 宿主 IDE 注入的身份变量不能传给 CLI


def _host_injected(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """模拟在 WorkBuddy 里跑 Worker 时，子进程会继承到的那些变量。"""
    injected = {
        "CODEBUDDY_CONFIG_DIR": r"C:\Users\x\.workbuddy",
        "CODEBUDDY_HOST": "workbuddy-desktop",
        "CLIENT_INFO_PLUGIN_NAME": "workbuddy-desktop",
        "WORKBUDDY_APP_VERSION": "5.8.1",
        "ACC_PRODUCT_CONFIG_PATH": r"C:\Temp\spill\product.json",
        "NODE_OPTIONS": '--require="D:/WorkBuddy/resources/app.asar.unpacked/shim/x.cjs"',
        "BASH_ENV": "D:/WorkBuddy/resources/app.asar.unpacked/shim/shell.sh",
        "PYTHONPATH": "D:/WorkBuddy/resources/app.asar.unpacked/shim",
    }
    for key, value in injected.items():
        monkeypatch.setenv(key, value)
    return injected


def test_child_process_does_not_inherit_host_identity(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """宿主 IDE 的身份变量必须挡在 CLI 外面。

    带着 ``CLIENT_INFO_PLUGIN_NAME=workbuddy-desktop`` / ``NODE_OPTIONS=--require=shim``
    时，codebuddy 会以桌面端身份去读**加密**凭据（``AtRestEncryption missing-key``），
    拿到 ``hasAccessToken=false``，于是每次请求都 401 "Authentication required"——
    用户明明登录过，却怎么都跑不起来。系统变量则必须保留，否则 CLI 起不来。
    """
    from app.runner import cli_coding_agent

    injected = _host_injected(monkeypatch)
    monkeypatch.setenv("STUB_MODE", "env-probe")

    completed = cli_coding_agent._spawn(
        [sys.executable, str(STUB_CLI)], "", tmp_path, 60)

    probe = json.loads(completed.stdout)["env"]
    for key in injected:
        assert probe[key] is False, f"{key} 不该出现在 CLI 子进程里"
    assert probe["PATH"] is True, "PATH 必须保留，否则 CLI 根本起不来"


def test_clean_env_keeps_system_and_network_variables(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """清洗只针对身份变量：代理、证书、PATH 这些还得原样传下去。"""
    from app.runner import cli_coding_agent

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", r"C:\certs\bundle.pem")
    monkeypatch.setenv("CODEBUDDY_MCP_CONFIG", "{}")

    env = cli_coding_agent._clean_env()

    assert env.get("HTTP_PROXY") == "http://127.0.0.1:7890"
    assert env.get("NODE_EXTRA_CA_CERTS") == r"C:\certs\bundle.pem"
    assert "CODEBUDDY_MCP_CONFIG" not in env


def test_openai_style_usage_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一个数字在不同 CLI 里叫法不同：只认 Anthropic 命名会把用量记成"没有"。"""
    monkeypatch.setenv("STUB_MODE", "usage-openai")
    emit, _ = collect()

    result = run_stub(emit)

    usage = result.usage or {}
    assert usage["inputTokens"] == 120
    assert usage["outputTokens"] == 30
    assert usage["cacheReadInputTokens"] == 64
    # 显式 total 优先：prompt+completion 已经把缓存命中包含在内，再相加会算两遍
    assert usage["totalTokens"] == 150
    assert usage["costUsd"] == 0.004


# ------------------------------------ codebuddy 的 json 是"会话数组"而不是"单个对象"


def test_codebuddy_session_array_is_unwrapped() -> None:
    """``--output-format json`` 在 codebuddy 上是整个会话数组。

    数组里依次是 user message / reasoning / assistant message，最后才是
    ``{"type": "result"}``。把它当单个对象解析会直接判
    ``RUNNER_RESPONSE_MALFORMED``——明明跑成功了却记成协议错误。
    """
    from app.runner.cli_coding_agent import _load_object, _resolve_flavor

    stdout = json.dumps([
        {"type": "message", "role": "user", "content": []},
        {"type": "reasoning", "content": "thinking"},
        {"type": "result", "type_check": True, "subtype": "success",
         "is_error": False, "result": "PONG",
         "usage": {"input_tokens": 7, "output_tokens": 2}},
    ])

    payload = _load_object(stdout, _resolve_flavor("codebuddy", "codebuddy"))

    assert payload is not None, "数组不能被判成'读不懂'"
    assert payload["type"] == "result"
    assert payload["result"] == "PONG"


def test_unwrap_falls_back_to_last_object_for_unknown_shapes() -> None:
    """没有 ``type=result`` 时退化成最后一个对象，而不是整条丢弃。"""
    from app.runner.cli_coding_agent import _unwrap_envelope

    assert _unwrap_envelope([{"a": 1}, {"b": 2}]) == {"b": 2}
    assert _unwrap_envelope({"x": 1}) == {"x": 1}
    assert _unwrap_envelope("not a payload") is None
    assert _unwrap_envelope([]) is None


def test_codebuddy_array_run_records_real_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """走完整 Runner 路径：数组信封拆开后，结论与用量都要正确落账。"""
    monkeypatch.setenv("STUB_MODE", "codebuddy-array")
    emit, _ = collect()

    result = run_stub(emit)

    assert result.task_outcome == "SUCCESS"
    usage = result.usage or {}
    assert usage["inputTokens"] == 100
    assert usage["outputTokens"] == 20
    assert usage["cacheReadInputTokens"] == 40
    assert usage["costUsd"] == 0.01


def test_max_turns_is_a_failure_but_not_a_retry(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """撞上 max-turns 是"没做完"，不是"环境坏了"。

    当成可重试技术失败会每轮再花一次钱、再停在同一处；当成 SUCCESS 又会把
    半成品伪装成完成。所以：结论 FAILURE、补丁照采、usage 照记。
    """
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_root),
                          capture_output=True, env=_GIT_ENV).stdout.decode().strip()
    monkeypatch.setenv("STUB_MODE", "max-turns")
    monkeypatch.setenv("STUB_EDIT_FILE", "pkg/core.py")
    monkeypatch.setenv("STUB_EDIT_TEXT", FIXED_SOURCE)
    emit, _ = collect()
    runner = make_runner(workdir_root=str(repo_root.parent / "workspaces"))
    runner.repo_options = git_workspace.RepoOptions(cache_dir=repo_root.parent)

    result = runner.run(make_request({"question": "修 add()", "repoUrl": "cli-runner-repo",
                                      "baseCommit": head}), emit)

    assert result.task_outcome == "FAILURE", "半成品不能记成完成"
    output = result.output or {}
    assert "return left + right" in output["patch"], "已写进去的改动仍要作为证据保留"
    assert "max-turns" in output["reason"]
    assert output["numTurns"] == 9
    # 花钱了就要记账：失败的重试也要能算出成本
    assert (result.usage or {}).get("costUsd") == 0.03


def test_silent_max_turns_is_not_a_protocol_error(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """codebuddy 撞轮次上限的表现比 claude 隐蔽：退出码 0、stdout 全空。

    错误只在 stderr 里留一行 ``Max turns (8) exceeded``。不单独识别就会落到
    "输出不是合法 JSON 对象"——把"任务没做完"伪装成"协议不兼容"，
    排查方向整个跑偏，而且真正的问题（轮次给少了）永远不会浮出来。
    """
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_root),
                          capture_output=True, env=_GIT_ENV).stdout.decode().strip()
    monkeypatch.setenv("STUB_MODE", "max-turns-silent")
    monkeypatch.setenv("STUB_EDIT_FILE", "pkg/core.py")
    monkeypatch.setenv("STUB_EDIT_TEXT", FIXED_SOURCE)
    emit, _ = collect()
    runner = make_runner(workdir_root=str(repo_root.parent / "workspaces"))
    runner.repo_options = git_workspace.RepoOptions(cache_dir=repo_root.parent)

    result = runner.run(make_request({"question": "修 add()", "repoUrl": "cli-runner-repo",
                                      "baseCommit": head}), emit)

    assert result.task_outcome == "FAILURE", "轮次用完是任务结论，不是成功"
    output = result.output or {}
    assert "max-turns" in output["reason"], "理由要说清是轮次用完了"
    assert "return left + right" in output["patch"], "已经写进去的改动照采，交给评测判"


def test_max_turns_marker_is_recognised_in_stderr() -> None:
    """只认"轮次"字样，不要把别的 stderr 也算进来。"""
    from app.runner.cli_coding_agent import _looks_max_turns

    assert _looks_max_turns("Max turns (8) exceeded")
    assert _looks_max_turns("error: maximum number of turns reached")
    assert not _looks_max_turns("Authentication required")
    assert not _looks_max_turns("")


def test_empty_patch_names_the_blocked_tool(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """空补丁要能区分"被拦住"与"没看懂题"：前者是配置问题，后者是能力问题。"""
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_root),
                          capture_output=True, env=_GIT_ENV).stdout.decode().strip()
    monkeypatch.setenv("STUB_MODE", "denied-write")
    emit, events = collect()
    runner = make_runner(workdir_root=str(repo_root.parent / "workspaces"))
    runner.repo_options = git_workspace.RepoOptions(cache_dir=repo_root.parent)

    result = runner.run(make_request({"question": "修 add()", "repoUrl": "cli-runner-repo",
                                      "baseCommit": head}), emit)

    output = result.output or {}
    assert output["changedFiles"] == []
    assert output["permissionDenials"] == [{"tool": "Edit"}]
    summary = [e for e in events if e.event_type == "OUTPUT_PRODUCED"][0].payload["outputSummary"]
    assert "Edit" in summary and "PERMISSION_MODE" in summary


def test_repo_mode_defaults_to_file_tools_without_bash(
        repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """代码修复默认放行文件工具；Bash 不在默认白名单里。

    评测阶段由平台跑 pytest，Agent 不需要执行任意命令——想让它自测就显式配置。
    """
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_root),
                          capture_output=True, env=_GIT_ENV).stdout.decode().strip()
    recorded = spy_argv(monkeypatch)
    monkeypatch.setenv("STUB_MODE", "coder")
    monkeypatch.setenv("STUB_EDIT_FILE", "pkg/core.py")
    monkeypatch.setenv("STUB_EDIT_TEXT", FIXED_SOURCE)
    emit, _ = collect()
    runner = make_runner(workdir_root=str(repo_root.parent / "workspaces"))
    runner.repo_options = git_workspace.RepoOptions(cache_dir=repo_root.parent)

    runner.run(make_request({"question": "修 add()", "repoUrl": "cli-runner-repo",
                             "baseCommit": head}), emit)

    tools = recorded["argv"][recorded["argv"].index("--allowedTools") + 1]
    assert set(tools.split(",")) == {"Read", "Write", "Edit", "Glob", "Grep"}
    assert "Bash" not in tools
