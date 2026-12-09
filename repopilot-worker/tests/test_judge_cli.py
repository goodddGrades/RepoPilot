"""Judge 的 CLI 适配层测试（``app/evaluator/llm.py``）。

这一层最容易出**伪装成别的问题**的故障，所以按故障长相写用例：

* CLI 输出是"整个会话数组"而不是一个对象 → 不能报"输出不是合法 JSON"；
* 退出码 0 但什么都没输出、stderr 写着未登录 → 不能报"模型给了空答案"；
* 宿主注入的 ``CODEBUDDY_*`` / ``NODE_OPTIONS`` 让 CLI 读错凭据 → 必须被剥离，
  但代理变量要留着（剥太干净会让"认证失败"变成"连不上"）；
* codebuddy 形态必须带 ``--port 0``，否则它去抢宿主正占着的端口。

真实调用不在单测里跑：起一个 Python 桩脚本充当 CLI，参数构造与环境剥离
都能被真实断言，唯独模型换成了桩——这一点在 ``describe()`` 里如实标注。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.evaluator.llm import (
    ClaudeCliJudge,
    JudgeCallError,
    JudgeRequest,
    _find_result_envelope,
    _looks_unauthenticated,
    _parse_cli_json,
)

SESSION_ARRAY = json.dumps([
    {"type": "system", "subsystem": "init"},
    {"type": "assistant", "message": {"content": "看补丁……"}},
    {"type": "result", "subtype": "success", "result": '{"verdict":"PASS","score":1.0}',
     "usage": {"input_tokens": 120, "output_tokens": 8}, "total_cost_usd": 0.0021},
], ensure_ascii=False)

SINGLE_OBJECT = json.dumps({
    "type": "result", "result": '{"verdict":"FAIL","score":0.0}',
    "usage": {"input_tokens": 9, "output_tokens": 3},
}, ensure_ascii=False)


def _request(**overrides) -> JudgeRequest:
    base = dict(system_prompt="sys", user_prompt="usr",
                json_schema={"type": "object"}, model="deep-model",
                temperature=0.0, max_tokens=256, timeout_seconds=30.0)
    base.update(overrides)
    return JudgeRequest(**base)


def _stub(tmp_path: Path, body: str, *, exit_code: int = 0, stderr: str = "") -> Path:
    """写一个冒充 CLI 的 Python 脚本；``body`` 里可用 ``_ARGV`` / ``_ENV``。"""
    script = tmp_path / "stub_cli.py"
    script.write_text(
        "import json, os, sys\n"
        "_ARGV = sys.argv[1:]\n"
        "_ENV = dict(os.environ)\n"
        "sys.stdin.read()\n"
        + body
        + f"\nsys.stderr.write({stderr!r})\n"
        + f"sys.exit({exit_code})\n",
        encoding="utf-8")
    return script


def _judge(script: Path, **kwargs) -> ClaudeCliJudge:
    return ClaudeCliJudge(sys.executable, extra_args=[str(script)], **kwargs)


# ------------------------------------------------------------------ 参数构造


def test_codebuddy_flavor_adds_port_flag() -> None:
    """codebuddy 形态必须带 ``--port 0``：不给端口它会去抢宿主占着的 49813。"""
    judge = ClaudeCliJudge("codebuddy")
    argv = judge._argv(_request())

    assert argv[1:3] == ["--port", "0"]


def test_port_flag_can_be_pinned_or_disabled() -> None:
    assert ClaudeCliJudge("codebuddy", server_port="18081")._argv(_request())[1:3] == [
        "--port", "18081"]
    assert "--port" not in ClaudeCliJudge("codebuddy", server_port=None)._argv(_request())


def test_claude_flavor_never_gets_port_flag() -> None:
    """claude 不认识 ``--port``，带上就是"未知选项"直接失败。"""
    argv = ClaudeCliJudge("claude")._argv(_request())

    assert "--port" not in argv
    assert argv[1:4] == ["-p", "--output-format", "json"]


def test_prompt_goes_through_stdin_not_argv(tmp_path: Path) -> None:
    """提示词不能进命令行：它会出现在进程列表里，且长文本不可靠。"""
    script = _stub(tmp_path,
                   "print(json.dumps({'type':'result','result':json.dumps(_ARGV)}))")
    judge = _judge(script, server_port=None)

    argv = json.loads(judge.complete(_request(user_prompt="机密提示词" * 100)).text)

    assert all("机密提示词" not in item for item in argv)
    assert "--json-schema" in argv  # 参数本身仍然照常下发


# ------------------------------------------------------------------ 输出解析


def test_session_array_envelope_is_unwrapped() -> None:
    """真实任务返回的是整个会话数组，不是单个对象。"""
    response = _parse_cli_json(SESSION_ARRAY, 42)

    assert response.text == '{"verdict":"PASS","score":1.0}'
    assert response.usage["input_tokens"] == 120
    assert response.usage["output_tokens"] == 8
    assert response.usage["totalTokens"] == 128
    assert response.usage["costUsd"] == pytest.approx(0.0021)
    assert response.usage["elapsedMs"] == 42


def test_single_result_object_is_supported() -> None:
    assert _parse_cli_json(SINGLE_OBJECT, 1).text == '{"verdict":"FAIL","score":0.0}'


def test_missing_result_envelope_is_reported_with_actual_shape() -> None:
    """认不出信封时报"找不到 result"，并带上实际长相——别再让人二分一次。"""
    with pytest.raises(JudgeCallError) as excinfo:
        _parse_cli_json(json.dumps({"type": "assistant", "text": "hi"}), 1)

    assert excinfo.value.error_code == "JUDGE_RESPONSE_MALFORMED"
    assert "type=result" in excinfo.value.message
    assert "assistant" in excinfo.value.message


def test_non_json_output_mentions_what_was_printed() -> None:
    with pytest.raises(JudgeCallError) as excinfo:
        _parse_cli_json("这不是 JSON", 1)

    assert "这不是 JSON" in excinfo.value.message


def test_upstream_error_flag_is_surfaced() -> None:
    payload = json.dumps({"type": "result", "is_error": True, "result": "overloaded"})

    with pytest.raises(JudgeCallError) as excinfo:
        _parse_cli_json(payload, 1)

    assert excinfo.value.error_code == "JUDGE_UPSTREAM_ERROR"
    assert excinfo.value.retryable is True


def test_find_result_envelope_returns_none_for_unknown_shapes() -> None:
    assert _find_result_envelope([{"type": "assistant"}]) is None
    assert _find_result_envelope("text") is None
    assert _find_result_envelope({"type": "result"}) == {"type": "result"}


# ------------------------------------------------------------------ 认证失败


def test_auth_failure_on_nonzero_exit_is_not_retryable(tmp_path: Path) -> None:
    script = _stub(tmp_path, "pass", exit_code=1, stderr="Authentication required")
    judge = _judge(script, server_port=None)

    with pytest.raises(JudgeCallError) as excinfo:
        judge.complete(_request())

    assert excinfo.value.error_code == "JUDGE_NOT_AUTHENTICATED"
    assert excinfo.value.retryable is False
    # 只说"认证失败"没用，必须给可执行指令
    assert "交互式登录" in excinfo.value.message


def test_silent_zero_exit_with_auth_hint_is_not_empty_response(tmp_path: Path) -> None:
    """退出码 0 + stdout 空 + stderr 说未登录：这是没认证，不是模型给了空答案。"""
    script = _stub(tmp_path, "pass", exit_code=0, stderr="not logged in, run /login")
    judge = _judge(script, server_port=None)

    with pytest.raises(JudgeCallError) as excinfo:
        judge.complete(_request())

    assert excinfo.value.error_code == "JUDGE_NOT_AUTHENTICATED"


def test_normal_output_mentioning_auth_is_not_treated_as_auth_failure() -> None:
    """正常结果里提到 authentication 不能误判——只在读不出结构化输出时才看文案。"""
    stdout = json.dumps({"type": "result",
                         "result": '{"verdict":"PASS","reason":"no authentication issue"}'})
    assert _looks_unauthenticated(stdout, "Authentication required") is False


# ------------------------------------------------------------------ 环境剥离


def test_host_identity_vars_are_stripped_but_proxy_survives(tmp_path: Path,
                                                           monkeypatch) -> None:
    """宿主注入的身份变量必须剥离；代理要留着，否则失败从"认证"变成"连不上"。"""
    monkeypatch.setenv("CODEBUDDY_CONFIG_DIR", "C:/host/config")
    monkeypatch.setenv("CODEBUDDY_HOST", "desktop")
    monkeypatch.setenv("CLIENT_INFO_PLUGIN_NAME", "workbuddy-desktop")
    monkeypatch.setenv("NODE_OPTIONS", "--require=shim.js")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:49860")

    script = _stub(tmp_path,
                   "print(json.dumps({'type':'result','result':json.dumps(sorted(_ENV))}))")
    judge = _judge(script, server_port=None)

    keys = set(json.loads(judge.complete(_request()).text))

    assert "CODEBUDDY_CONFIG_DIR" not in keys
    assert "CODEBUDDY_HOST" not in keys
    assert "CLIENT_INFO_PLUGIN_NAME" not in keys
    assert "NODE_OPTIONS" not in keys
    assert "ANTHROPIC_API_KEY" not in keys
    assert "HTTPS_PROXY" in keys
    assert "PATH" in keys


def test_custom_cli_path_is_passed_through(tmp_path: Path) -> None:
    """``WORKER_JUDGE_CLI`` 给的是绝对路径时，不能被 ``which`` 逻辑吃掉。"""
    executable = tmp_path / "codebuddy.exe"
    executable.write_bytes(b"stub")
    judge = ClaudeCliJudge(str(executable), server_port=None)

    assert judge._resolve() == str(executable)
    # 名字以 codebuddy 开头就要带端口，不管它是从哪来的
    assert ClaudeCliJudge(str(tmp_path / "codebuddy.bat"))._argv(_request())[1:3] == [
        "--port", "0"]


# ------------------------------------------------------------------ 可审计信息


def test_describe_is_implemented_for_every_client() -> None:
    """``JudgeClient`` 协议声明了 ``describe()``；漏实现会让 ``/worker/status`` 500。

    这不是理论风险：``ClaudeCliJudge`` 曾经就没实现它，而唯一的真实调用点
    （``judge.rubric`` 写结论时调用 ``client.describe()``）从来没被真正跑过，
    于是这个洞一直藏着——一到真机上就变成"状态接口 500"。
    """
    from app.evaluator.llm import HttpJsonJudge, StubJudge

    clients = [
        ClaudeCliJudge(sys.executable, version="9.9.9"),
        StubJudge(),
        HttpJsonJudge("http://127.0.0.1:9"),
    ]
    for client in clients:
        detail = client.describe()
        assert isinstance(detail, dict)
        assert detail.get("provider")
        json.dumps(detail)  # 必须可序列化：它会直接进 HTTP 响应


def test_describe_reports_flavor_and_caches_version_probe(tmp_path: Path) -> None:
    script = tmp_path / "codebuddy-stub.exe"
    script.write_bytes(b"stub")
    judge = ClaudeCliJudge(str(script), version="2.190.0")

    first = judge.describe()
    assert first["flavor"] == "codebuddy"
    assert first["version"] == "2.190.0"
    assert first["verified"] is True
    # 探测过就不该再起子进程：状态接口是高频调用
    assert judge._described_version() == "2.190.0"


def test_codebuddy_gets_no_json_schema_and_no_tools() -> None:
    """codebuddy 的两个"必须不带/必须带"。

    * ``--json-schema``：它把结构化输出交给内部 ``StructuredOutput`` 工具，
      非交互下走不通，结果是 ``result: ""`` 而退出码 0——报出来像"模型返回空内容"。
    * ``--tools ""``：不限制工具时，一次评分会真的去读写文件、写记忆，
      简单判定能跑十几轮，又慢又容易撞轮次上限交白卷。
    """
    argv = ClaudeCliJudge("codebuddy")._argv(_request())

    assert "--json-schema" not in argv
    assert argv[-2:] == ["--tools", ""]


def test_claude_keeps_json_schema_and_does_not_touch_tools() -> None:
    argv = ClaudeCliJudge("claude")._argv(_request())

    assert "--json-schema" in argv
    assert "--tools" not in argv


def test_provider_name_follows_actual_flavor(tmp_path: Path) -> None:
    """报告里写 claude、实际调 codebuddy，是最难查的一类不一致。"""
    (tmp_path / "codebuddy.exe").write_bytes(b"stub")
    assert ClaudeCliJudge(str(tmp_path / "codebuddy.exe")).name == "codebuddy-cli"
    assert ClaudeCliJudge("claude").name == "claude-cli"
