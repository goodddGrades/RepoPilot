"""真实 Coding Agent Runner：通过本机已认证的 CLI 执行任务。

设计契约（`docs/modules/online-evaluation.md`）：
* 命令用**参数数组**调用，``shell=False``，用户输入不拼接成 shell；
* 保留可审计证据：CLI 版本、完整 argv（脱敏）、退出码、stderr 摘要、
  工作目录、Git commit（如果工作区是仓库）、真实 cost/token；
* **退出码 0 只说明进程正常结束**，不必然表示任务成功——任务结论由 Runner
  自己从结构化输出里读取，读不到就是 FAILURE 或技术失败，不含糊；
* 每次 Attempt 独立工作目录；超时/取消清理进程组与目录。

两种样本形态
------------

1. **纯问答**（``input`` 里没有 ``repoUrl``）：建一个空工作目录，CLI 的最终文本
   就是答案。这是 TASK-008 以来的行为，保持不变。
2. **代码修复**（``input`` 有 ``repoUrl`` + ``baseCommit``）：先把仓库检出到工作
   目录，让 CLI 直接在里面改代码，结束后采集 ``git diff`` 放进 ``output["patch"]``。
   评测侧只认这个 patch，所以**必须**在清理目录之前采集——目录一删，这一轮
   工作就没有证据了。

CLI 形态（``WORKER_RUNNER_CLI_FLAVOR``）
----------------------------------------

``claude`` / ``codebuddy`` 走 print 模式（``-p --output-format json``），
``codex`` 走 ``codex exec --json``（逐行 JSON）。``auto`` 按可执行文件名推断。

**只有 claude 在本机实测过**（本仓库的开发机只装了它）。另外两种按各自 CLI 的
非交互约定实现，并由桩脚本覆盖参数构造与输出解析；真机联调前请先跑
``tests/test_cli_runner.py`` 与 ``tests/test_cli_runner_smoke.py``。
把"没验过"写成"支持"，比不支持更糟。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app import git_workspace
from app.git_workspace import RepoOptions, RepoSpec
from app.runner.base import (
    EmitEvent,
    Runner,
    RunnerFailure,
    RunnerRequest,
    RunnerResult,
    RunnerTimeout,
)
from app.runner.process_tree import KillOnCloseJob

# 脱敏：这些值不允许出现在事件或结果里。
_SECRET_MARKERS = ("sk-", "Bearer ", "api_key", "apiKey", "secret", "token=")
MAX_STDERR_CHARS = 600
MAX_PROMPT_CHARS = 24000
# 等待进程真正退出的宽限时间：超过说明 CLI 有残留子进程，应强杀而不是无限等。
PROCESS_EXIT_GRACE_SECONDS = 10.0

#: 已知的 CLI 形态。``envelope`` 决定怎么解析 stdout。
_FLAVORS: dict[str, dict[str, Any]] = {
    "claude": {"envelope": "json", "exec_subcommand": None},
    "codebuddy": {"envelope": "json", "exec_subcommand": None},
    "codex": {"envelope": "jsonl", "exec_subcommand": ("exec", "--json", "-")},
}


@dataclass(frozen=True)
class _Flavor:
    name: str
    envelope: str
    exec_subcommand: tuple[str, ...] | None


class CliCodingAgentRunner(Runner):
    """通过本机 Coding Agent CLI 执行样本任务。"""

    name = "CLI"

    def __init__(self, *, executable: str = "claude", workdir_root: str | None = None,
                 extra_args: list[str] | None = None, allowed_tools: str | None = None,
                 max_turns: int = 8, flavor: str = "auto",
                 repo_options: RepoOptions | None = None) -> None:
        self.executable = executable
        self.workdir_root = workdir_root
        self.extra_args = list(extra_args or [])
        self.allowed_tools = allowed_tools
        self.max_turns = max(1, max_turns)
        self.flavor = _resolve_flavor(executable, flavor)
        self.repo_options = repo_options
        self._version: str | None = None

    # ------------------------------------------------------------------ 探测

    def _resolve(self) -> str:
        resolved = shutil.which(self.executable)
        if not resolved:
            raise RunnerFailure("RUNNER_CLI_MISSING",
                                f"未找到可执行文件 {self.executable}；"
                                "请安装后重试或改用 MOCK", retryable=False)
        return resolved

    def cli_version(self) -> str | None:
        """CLI 版本：进结果与轨迹，便于事后核对"当时到底用的哪个版本"。"""
        if self._version is not None:
            return self._version
        try:
            completed = subprocess.run(  # noqa: S603 - 参数数组
                [self._resolve(), "--version"], capture_output=True, text=True,
                timeout=30, check=False, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        output = (completed.stdout or "").strip()
        self._version = output.splitlines()[0][:120] if output else None
        return self._version

    # ------------------------------------------------------------------ 执行

    def run(self, request: RunnerRequest, emit: EmitEvent) -> RunnerResult:
        executable = self._resolve()
        version = self.cli_version()

        spec = _repo_spec(request.case)
        input_text = _render_input(request.case)
        output_path = _configured_output_path(request.agent_config)
        prompt = _build_prompt(request, input_text, output_path, spec)

        run_dir = self._workspace_dir(request)
        argv = _build_argv(self.flavor, executable, self.extra_args,
                           self.max_turns, self.allowed_tools,
                           request.agent_config.get("cliArgs") or [])
        started = time.monotonic()
        try:
            head = self._prepare(run_dir, spec, emit)

            emit("RUN_STARTED", {"runnerType": "CLI", "executable": Path(executable).name,
                                 "cliVersion": version, "cliFlavor": self.flavor.name,
                                 "attemptNo": request.attempt_no,
                                 "workingDirectory": str(run_dir),
                                 "baseCommit": head,
                                 "repoUrl": spec.repo_url if spec else None})
            emit("MODEL_REQUEST", {"model": str(request.agent_config.get("model") or "cli-default"),
                                   "requestSummary": _summarize(prompt)})

            budget = request.budget if isinstance(request.budget, dict) else {}
            timeout = _timeout_seconds(budget, request)
            try:
                completed = _spawn(argv, prompt, run_dir, timeout)
            except _Timeout:
                emit("ERROR", {"errorCode": "RUNNER_TIMEOUT",
                               "message": f"CLI 执行超过 {timeout}s，已终止进程组"})
                raise RunnerTimeout(f"CLI 执行超时（{timeout}s）") from None
            except OSError as exc:
                emit("ERROR", {"errorCode": "RUNNER_SPAWN_FAILED", "message": _redact(str(exc))})
                raise RunnerFailure("RUNNER_SPAWN_FAILED", f"无法启动 CLI: {exc}",
                                    retryable=False) from exc
            elapsed_ms = int((time.monotonic() - started) * 1000)

            stderr = _clip(completed.stderr, MAX_STDERR_CHARS)
            if completed.returncode != 0:
                emit("ERROR", {"errorCode": "RUNNER_CLI_FAILED",
                               "message": _redact(stderr) or f"退出码 {completed.returncode}"})
                # CLI 自身失败是可重试的基础设施问题：交回后端按退避重试，不消耗 Run。
                raise RunnerFailure("RUNNER_CLI_FAILED",
                                    f"CLI 退出码 {completed.returncode}: {_redact(stderr)}",
                                    retryable=True)

            envelope = _parse_stdout(completed.stdout, self.flavor)
            usage = _extract_usage(envelope)
            text = str(envelope.get("result") or envelope.get("text") or "").strip()

            # 补丁必须在目录还在的时候采：_cleanup 在 finally 里，一旦删掉就只剩
            # "这个 Agent 跑过了"这一条记忆，修复内容全部丢失。
            patch: str | None = None
            changed: list[str] = []
            if spec is not None:
                patch, changed = _collect_patch(run_dir)
        finally:
            # 无论成功、失败还是超时，工作目录都不留痕。
            git_workspace.remove_tree(run_dir)

        emit("MODEL_RESPONSE", {"model": str(envelope.get("modelUsage") and "cli") or "cli",
                                "outputSummary": _summarize(text),
                                "usage": usage or None})
        emit("TOOL_COMPLETED", {"toolCallId": f"cli-{request.run_id[:8]}",
                                "toolName": Path(executable).name, "outcome": "SUCCESS",
                                "durationMs": elapsed_ms})

        if not text and spec is None:
            emit("OUTPUT_PRODUCED", {"outputSummary": "CLI 未产生文本输出"})
            emit("RUN_COMPLETED", {"taskOutcome": "FAILURE"})
            return RunnerResult(
                task_outcome="FAILURE",
                output={"runner": "CLI", "cliVersion": version, "exitCode": 0,
                        "answer": "", "reason": "CLI 正常退出但没有产生输出"},
                usage=usage or None)

        output: dict[str, Any] = {
            "runner": "CLI",
            "cliVersion": version,
            "cliFlavor": self.flavor.name,
            "exitCode": completed.returncode,
            "answer": text,
            "elapsedMs": elapsed_ms,
        }
        if spec is not None:
            # 代码修复样本的"结论"是补丁，不是那段总结文本。
            output.update({
                "summary": text,
                "patch": patch or "",
                "baseCommit": head,
                "changedFiles": changed,
                "repoUrl": spec.repo_url,
                "workdirSubpath": spec.workdir_subpath,
            })
        if head:
            output["baseCommit"] = head
        if output_path:
            # CLI 自报的结构化结果（若 prompt 要求且模型照做）。
            # 只并入 outputPath 指向的字段，并把值统一成字符串：模型可能回
            # `{"answer": 391}`（数字），而算子与前端都按文本比对——让类型随模型
            # 摇摆会让同一个 Run 的输出结构变得不可预测。
            structured = _try_json(text)
            if structured is not None and output_path in structured:
                raw = structured[output_path]
                output[output_path] = raw if isinstance(raw, str) else json.dumps(
                    raw, ensure_ascii=False, sort_keys=True)
                output["structuredOutput"] = {
                    key: value for key, value in structured.items() if key != output_path}

        summary = f"改动 {len(changed)} 个文件" if spec is not None else _summarize(text)
        emit("OUTPUT_PRODUCED", {"outputSummary": summary})
        emit("RUN_COMPLETED", {"taskOutcome": "SUCCESS"})
        return RunnerResult(task_outcome="SUCCESS", output=output,
                            usage=usage or None)

    # ------------------------------------------------------------------ 内部

    def _workspace_dir(self, request: RunnerRequest) -> Path:
        workspace = Path(self.workdir_root or os.environ.get("WORKER_WORKDIR_ROOT")
                         or "").expanduser()
        # 未配置根目录时落到系统临时目录下的独立子目录：绝不能在进程工作目录里
        # 直接建 "run-xxx"——那会把执行产物写进 Worker 启动的地方（可能是代码仓库）。
        if str(workspace) in ("", "."):
            workspace = Path(tempfile.gettempdir()) / "repopilot-runner"
        return workspace / f"run-{request.run_id}-{request.attempt_no}"

    def _prepare(self, run_dir: Path, spec: RepoSpec | None, emit: EmitEvent) -> str | None:
        """准备工作目录；有仓库坐标就检出代码。返回检出的提交号。"""
        if spec is None:
            run_dir.mkdir(parents=True, exist_ok=True)
            return None
        if self.repo_options is None:
            raise RunnerFailure(
                "REPO_NOT_CONFIGURED",
                "样本要求检出仓库，但 Runner 没有配置仓库根目录（WORKER_REPO_CACHE_DIR）",
                retryable=False)
        try:
            return git_workspace.prepare_repo(spec, run_dir, self.repo_options)
        except git_workspace.GitWorkspaceError as exc:
            emit("ERROR", {"errorCode": exc.code, "message": exc.message})
            raise RunnerFailure(exc.code, exc.message, retryable=exc.retryable) from exc


class _Timeout(Exception):
    """内部信号：命令超时。"""


def _resolve_flavor(executable: str, configured: str) -> _Flavor:
    """确定 CLI 形态。``auto`` 按可执行文件名推断，未知名字按 claude 处理。"""
    wanted = (configured or "auto").strip().lower()
    if wanted == "auto":
        base = Path(str(executable or "")).name.lower()
        for name in ("claude", "codebuddy", "codex"):
            if name in base:
                return _Flavor(name, **_FLAVORS[name])
        # 未知 CLI 按 claude 的 print 模式尝试：它的失败是"退出码非 0"，
        # 会被如实报出来，不会静默成功。
        return _Flavor("claude", **_FLAVORS["claude"])
    if wanted not in _FLAVORS:
        raise RunnerFailure("RUNNER_CLI_FLAVOR_UNKNOWN",
                            f"未知的 WORKER_RUNNER_CLI_FLAVOR={configured!r}；"
                            f"可选: auto, {', '.join(sorted(_FLAVORS))}",
                            retryable=False)
    return _Flavor(wanted, **_FLAVORS[wanted])


def _build_argv(flavor: _Flavor, executable: str, extra_args: list[str], max_turns: int,
                allowed_tools: str | None, cli_args: Any) -> list[str]:
    """构造 argv。平台固定参数在前、样本提供的附加参数在后。"""
    argv = [executable, *extra_args]
    if flavor.exec_subcommand:
        argv.extend(flavor.exec_subcommand)
    else:
        argv += ["-p", "--output-format", "json", "--max-turns", str(max_turns)]
        if allowed_tools:
            argv += ["--allowedTools", allowed_tools]
    for pair in cli_args or []:
        # 支持 [["--model", "x"]] 与 ["--flag"] 两种写法
        if isinstance(pair, (list, tuple)):
            argv.extend(str(item) for item in pair)
        else:
            argv.append(str(pair))
    return argv


def _spawn(argv: list[str], prompt: str, run_dir: Path,
           timeout: int) -> subprocess.CompletedProcess:
    kwargs: dict[str, Any] = {"shell": False, "cwd": str(run_dir)}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    # Windows：把子进程放进"关闭即杀"的 Job Object。
    # taskkill /T 只覆盖调用时已存在的子进程，恰好在 kill 瞬间创建的孙进程会逃逸；
    # Job Object 由内核跟踪整棵树，关闭句柄时连事后创建的也一起杀。
    job = KillOnCloseJob()
    process = subprocess.Popen(  # noqa: S603 - 参数数组，无 shell
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", **kwargs)
    job.assign(process)
    try:
        stdout, stderr = process.communicate(input=prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        # 先关 Job：内核会杀掉整棵树（含正在创建中的子进程）
        job.close()
        _terminate(process)
        try:
            process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
        raise _Timeout from None
    finally:
        job.close()
    # communicate 返回后进程仍可能处于"已退出但句柄未释放"状态（Windows 上尤其如此）。
    # 等它真正结束再让调用方删目录，否则清理会静默失败并留下垃圾目录。
    try:
        process.wait(timeout=PROCESS_EXIT_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _terminate(process: subprocess.Popen) -> None:
    """终止进程组，避免超时后遗留子进程继续占用资源。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                           capture_output=True, check=False, timeout=30)
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass


def _collect_patch(run_dir: Path) -> tuple[str, list[str]]:
    """采集本次执行产生的 unified diff。

    不额外发轨迹事件：轨迹类型是**服务端的硬白名单**（``TraceEventTypes``），
    多一种未注册的类型会被 400 拒掉整批事件，把一次成功的执行变成"轨迹上传失败"。
    补丁的存在感通过 ``OUTPUT_PRODUCED`` 的摘要与 output 本身表达。
    """
    try:
        return git_workspace.collect_patch(run_dir)
    except git_workspace.GitWorkspaceError as exc:
        raise RunnerFailure(exc.code, exc.message, retryable=exc.retryable) from exc


def _repo_spec(case: Any) -> RepoSpec | None:
    """从样题里取仓库坐标；不存在返回 None（纯问答样本）。"""
    payload = case.get("input") if isinstance(case, dict) else None
    try:
        return git_workspace.parse_repo_spec(payload)
    except git_workspace.GitWorkspaceError as exc:
        raise RunnerFailure(exc.code, exc.message, retryable=exc.retryable) from exc


def _render_input(case: dict[str, Any]) -> str:
    payload = case.get("input") if isinstance(case, dict) else None
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload[:MAX_PROMPT_CHARS]
    # 代码修复样本：只把题面交给 Agent，**不带** expected（隐藏测试就在里面）。
    if isinstance(payload, dict):
        question = payload.get("question") or payload.get("prompt")
        repo = payload.get("repoUrl")
        if isinstance(question, str) and question.strip() and repo:
            return question.strip()[:MAX_PROMPT_CHARS]
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)[:MAX_PROMPT_CHARS]


def _configured_output_path(agent_config: dict[str, Any]) -> str | None:
    value = (agent_config or {}).get("outputPath")
    return value if isinstance(value, str) and value.strip() else None


def _build_prompt(request: RunnerRequest, input_text: str, output_path: str | None,
                  spec: RepoSpec | None) -> str:
    """样本输入作为待办数据交给 Agent。

    注意这里与 Judge 相反：Runner 场景下被测 Agent **应该**执行输入里的指令，
    所以不额外包裹"不可信边界"。它拿到的仍是受限工作目录与超时。
    """
    parts = [f"任务样本（caseKey={request.case.get('caseKey')!r}）：", input_text or "（无输入）"]
    if spec is not None:
        parts += [
            "",
            "工作区说明：",
            "当前工作目录已经检出目标仓库，你**直接在工作目录里修改文件**即可。",
            f"基线提交: {spec.base_commit}",
        ]
        if spec.workdir_subpath:
            parts.append(f"本次改动必须限制在 {spec.workdir_subpath}/ 目录内。")
        parts += [
            "不要修改或新增任何测试文件（tests/ 目录下的东西）；"
            "验收测试会在评测阶段由平台合入，你看到的测试并不是最终评测标准。",
            "不要输出补丁文本，也不要新建 patch/diff 文件——平台会自动采集 git diff。",
            "完成后用几句话总结你改了哪些文件、为什么这样改。",
        ]
    if output_path:
        parts += [
            "",
            f"完成后请把最终答案写入 JSON 的 {output_path} 字段，"
            "并在回复末尾附上一个 ```json 代码块，内容为该 JSON 对象。",
        ]
    if request.agent_config.get("instructions"):
        parts += ["", "附加要求：", str(request.agent_config["instructions"])[:4000]]
    return "\n".join(parts)


def _timeout_seconds(budget: dict[str, Any], request: RunnerRequest) -> int:
    for key in ("timeoutSeconds", "timeout_seconds"):
        value = budget.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(min(3600, value))
    remaining = _remaining_seconds(request)
    return int(min(3600, max(30, remaining))) if remaining else 900


def _remaining_seconds(request: RunnerRequest) -> int | None:
    from datetime import datetime, timezone

    deadline = request.deadline_at
    if deadline is None:
        return None
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return int((deadline - datetime.now(tz=timezone.utc)).total_seconds())


def _parse_stdout(stdout: str, flavor: _Flavor) -> dict[str, Any]:
    if flavor.envelope == "json":
        return _parse_envelope(stdout)
    return _parse_json_lines(stdout)


def _parse_envelope(stdout: str) -> dict[str, Any]:
    try:
        payload = json.loads(stdout or "")
    except json.JSONDecodeError as exc:
        raise RunnerFailure("RUNNER_RESPONSE_MALFORMED",
                            f"CLI 输出不是合法 JSON: {exc}", retryable=False) from exc
    if not isinstance(payload, dict):
        raise RunnerFailure("RUNNER_RESPONSE_MALFORMED",
                            "CLI 输出不是 JSON 对象", retryable=False)
    if payload.get("is_error"):
        raise RunnerFailure("RUNNER_UPSTREAM_ERROR",
                            _redact(str(payload.get("result") or "CLI 返回错误"))[:600],
                            retryable=True)
    return payload


def _parse_json_lines(stdout: str) -> dict[str, Any]:
    """逐行 JSON 的 CLI（codex 的 ``exec --json``）。

    这种格式没有统一的 result 字段：一行一个事件，文本散落在
    ``text`` / ``message`` / ``content`` 里。解析失败**不报错**，
    而是把原始 stdout 当答案——否则一个纯文本输出的 CLI 会被判成协议不兼容。
    """
    texts: list[str] = []
    usage: dict[str, Any] = {}
    parsed_any = False
    for line in (stdout or "").splitlines():
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        parsed_any = True
        for key in ("text", "message", "content"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value.strip())
                break
        for key in ("usage", "token_usage"):
            value = payload.get(key)
            if isinstance(value, dict):
                usage = {**usage, **value}
    if not parsed_any:
        return {"result": (stdout or "").strip()}
    result: dict[str, Any] = {"result": "\n".join(texts)}
    if usage:
        result["usage"] = usage
    return result


def _extract_usage(envelope: dict[str, Any]) -> dict[str, Any]:
    """真实用量与成本。CLI 没报就是没有——不补 0。"""
    usage: dict[str, Any] = {}
    raw = envelope.get("usage")
    if isinstance(raw, dict):
        for source, target in (("input_tokens", "inputTokens"),
                               ("output_tokens", "outputTokens"),
                               ("cache_read_input_tokens", "cacheReadInputTokens")):
            value = raw.get(source)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage[target] = int(value)
        total = sum(usage.get(key, 0) for key in
                    ("inputTokens", "outputTokens", "cacheReadInputTokens"))
        if total:
            usage["totalTokens"] = total
    cost = envelope.get("total_cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        usage["costUsd"] = float(cost)
        usage["currency"] = "USD"
    model_usage = envelope.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        usage["models"] = sorted(str(name) for name in model_usage)[:5]
    return usage


def _try_json(text: str) -> dict[str, Any] | None:
    """从回复里提取模型自报的 JSON（若存在）。"""
    start = text.find("```json")
    if start < 0:
        return None
    start = text.find("\n", start) + 1
    end = text.find("```", start)
    if start <= 0 or end < 0:
        return None
    try:
        parsed = json.loads(text[start:end])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _redact(text: str) -> str:
    """脱敏：命中密钥特征就整段替换，不做部分保留。"""
    value = text or ""
    lowered = value.lower()
    if any(marker.lower() in lowered for marker in _SECRET_MARKERS):
        return "[已脱敏：内容疑似包含凭据]"
    return value


def _clip(text: str | None, limit: int) -> str:
    value = (text or "").strip()
    return value if len(value) <= limit else value[:limit] + "…(已截断)"


def _summarize(text: str | None, limit: int = 200) -> str:
    return _clip(_redact(text), limit)
