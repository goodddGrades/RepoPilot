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

**无头权限**（``WORKER_RUNNER_CLI_PERMISSION_MODE``，默认 ``acceptEdits``）：
``-p`` 没有 TTY，任何"当场问用户批不批"的工具都会被直接拒绝。缺这个参数时
Agent 能读不能写，代码修复样本会稳定产出**空补丁**——而且退出码是 0，
看起来像"Agent 觉得不用改"。所以它是默认开启的，不是可选优化。
CLI 拒绝过的调用会从 ``permission_denials`` 里取出来写进输出，空补丁时能一眼
看出是"没被允许改"还是"没看出要改"。

**实测范围**：claude (2.1.x) 在 Windows 上实跑通过——检出仓库、无头改文件、
``git diff`` 采到补丁、``usage``/``cost`` 正常回传。codebuddy / codex 按各自 CLI
的非交互约定实现，由桩脚本覆盖参数构造与输出解析，**尚未真机联调**；
真机联调前请先跑 ``tests/test_cli_runner.py`` 与 ``tests/test_cli_runner_smoke.py``。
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
from app.common.cli_env import clean_cli_env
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

#: 已知的 CLI 形态。``envelope`` 决定怎么解析 stdout；
#: ``permission_flag`` 是"无头模式自动放行"对应的参数，``None`` 表示该 CLI
#: 的参数体系不同（codex 用 sandbox 策略而不是权限模式），不猜；
#: ``port_flag`` 是该 CLI 的本地 server 端口参数——codebuddy 每次启动都要起
#: 一个本地 server，不给端口就固定去抢 49813，而同机跑着的 WorkBuddy（内核同为
#: codebuddy）正占着它，于是每次都在"连模型之前"就失败。claude 无此参数。
_FLAVORS: dict[str, dict[str, Any]] = {
    "claude": {"envelope": "json", "exec_subcommand": None,
               "permission_flag": "--permission-mode", "port_flag": None},
    "codebuddy": {"envelope": "json", "exec_subcommand": None,
                  "permission_flag": "--permission-mode", "port_flag": "--port"},
    "codex": {"envelope": "jsonl", "exec_subcommand": ("exec", "--json", "-"),
              "permission_flag": None, "port_flag": None},
}

#: 代码修复样本默认放行的工具。
#
# 刻意**不含 Bash**：评测阶段由平台跑 pytest，Agent 不需要执行任意命令；
# 想让它自测就显式配 ``WORKER_RUNNER_CLI_ALLOWED_TOOLS`` 加上 Bash。
DEFAULT_REPO_TOOLS = "Read,Write,Edit,Glob,Grep"


@dataclass(frozen=True)
class _Flavor:
    name: str
    envelope: str
    exec_subcommand: tuple[str, ...] | None
    permission_flag: str | None = None
    port_flag: str | None = None


class CliCodingAgentRunner(Runner):
    """通过本机 Coding Agent CLI 执行样本任务。"""

    name = "CLI"

    def __init__(self, *, executable: str = "claude", workdir_root: str | None = None,
                 extra_args: list[str] | None = None, allowed_tools: str | None = None,
                 max_turns: int = 8, flavor: str = "auto",
                 repo_options: RepoOptions | None = None,
                 permission_mode: str | None = "acceptEdits",
                 server_port: str | None = "0") -> None:
        self.executable = executable
        self.workdir_root = workdir_root
        self.extra_args = list(extra_args or [])
        self.allowed_tools = allowed_tools
        self.max_turns = max(1, max_turns)
        self.flavor = _resolve_flavor(executable, flavor)
        self.repo_options = repo_options
        self.permission_mode = (permission_mode or "").strip() or None
        self.server_port = (server_port or "").strip() or None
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
                timeout=30, check=False, stdin=subprocess.DEVNULL,
                env=_clean_env())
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
        # 代码修复样本默认放行文件工具：无头模式下没放行的工具会被拒，
        # 而"Agent 一个字都没改"最终表现为空补丁——比配置错误难查得多。
        allowed_tools = self.allowed_tools or (DEFAULT_REPO_TOOLS if spec is not None else None)
        argv = _build_argv(self.flavor, executable, self.extra_args,
                           self.max_turns, allowed_tools,
                           request.agent_config.get("cliArgs") or [],
                           self.permission_mode, self.server_port)
        started = time.monotonic()
        try:
            head = self._prepare(run_dir, spec, emit)

            emit("RUN_STARTED", {"runnerType": "CLI", "executable": Path(executable).name,
                                 "cliVersion": version, "cliFlavor": self.flavor.name,
                                 "permissionMode": self.permission_mode,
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

            # 退出码非 0 有两种性质：CLI 崩了（技术失败、可重试），
            # 或 Agent 撞上 max-turns 主动停下（确定性失败、重试只会再撞一次）。
            envelope, incomplete = _interpret(completed, self.flavor, emit)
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

        denials = _permission_denials(envelope)
        emit("MODEL_RESPONSE", {"model": _model_label(envelope),
                                "outputSummary": _summarize(text),
                                "usage": usage or None})
        emit("TOOL_COMPLETED", {"toolCallId": f"cli-{request.run_id[:8]}",
                                "toolName": Path(executable).name,
                                "outcome": "FAILURE" if incomplete else "SUCCESS",
                                "durationMs": elapsed_ms})

        if not text and spec is None and not incomplete:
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
            "permissionMode": self.permission_mode,
            "exitCode": completed.returncode,
            "answer": text,
            "elapsedMs": elapsed_ms,
        }
        if isinstance(envelope.get("num_turns"), int):
            output["numTurns"] = envelope["num_turns"]
        if denials:
            # 记录"被拒过什么"：空补丁时这是唯一能区分
            # "没被允许改" 与 "没看出要改" 的证据。
            output["permissionDenials"] = denials
        if spec is not None:
            # 代码修复样本的"结论"是补丁，不是那段总结文本。
            output.update({
                "summary": text,
                "patch": patch or "",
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

        if incomplete:
            # "没做完"是任务结论，不是技术故障：补丁照样进评测，
            # 分数由隐藏用例判，不由 Runner 猜。
            reason = (f"达到最大轮次（max-turns={self.max_turns}）仍未完成，"
                      f"已按未完成提交改动 {len(changed)} 个文件")
            if spec is not None and not patch:
                reason += "（补丁为空）"
            output["reason"] = reason
            emit("OUTPUT_PRODUCED", {"outputSummary": reason})
            emit("RUN_COMPLETED", {"taskOutcome": "FAILURE"})
            return RunnerResult(task_outcome="FAILURE", output=output, usage=usage or None)

        summary = f"改动 {len(changed)} 个文件" if spec is not None else _summarize(text)
        if spec is not None and not patch:
            summary = _empty_patch_summary(denials)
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
                allowed_tools: str | None, cli_args: Any,
                permission_mode: str | None = None,
                server_port: str | None = None) -> list[str]:
    """构造 argv。平台固定参数在前、样本提供的附加参数在后。"""
    argv = [executable, *extra_args]
    if flavor.exec_subcommand:
        argv.extend(flavor.exec_subcommand)
    else:
        argv += ["-p", "--output-format", "json", "--max-turns", str(max_turns)]
        # 本地 server 端口：``0`` 表示由系统分配。同机有别的 codebuddy 内核进程
        # （例如 WorkBuddy 自己）时，不给端口会固定去抢 49813 而在连模型前就失败。
        if flavor.port_flag and server_port:
            argv += [flavor.port_flag, server_port]
        # 权限模式必须在工具白名单之前：它决定"没在名单里的工具"是拒绝还是询问。
        # 无头模式下"询问"等于"拒绝"，所以这个参数缺了就只能读不能写。
        if permission_mode and flavor.permission_flag:
            argv += [flavor.permission_flag, permission_mode]
        if allowed_tools:
            argv += ["--allowedTools", allowed_tools]
    for pair in cli_args or []:
        # 支持 [["--model", "x"]] 与 ["--flag"] 两种写法
        if isinstance(pair, (list, tuple)):
            argv.extend(str(item) for item in pair)
        else:
            argv.append(str(pair))
    return argv


#: 宿主 IDE（典型是 WorkBuddy）会往本进程注入一整套 ``CODEBUDDY_*`` /
#: ``WORKBUDDY_*`` / ``CLIENT_INFO_*`` 变量，把自己的产品身份强加给同内核的
#: 子进程。CLI 拿这些变量就会以 "workbuddy-desktop" 的身份去找凭据文件，
#: 读到的却是桌面端那份**加密**凭据（``AtRestEncryption missing-key``），
#: 于是 ``hasAccessToken=false``、每次请求都 401 "Authentication required"，
#: 看起来像用户没登录——其实用户登录得好好的，只是 token 在另一个文件里。
#:
#: 实测：``NODE_OPTIONS="--require=...WorkBuddy.../shim/..."`` 单独就能复现，
#: ``BASH_ENV`` / ``PYTHONPATH`` 指向同一套 shim 时同样能复现。
_FOREIGN_ENV_PREFIXES = ("CODEBUDDY_", "WORKBUDDY_", "CLIENT_INFO_", "ACC_PRODUCT_")
_FOREIGN_ENV_NAMES = ("NODE_OPTIONS", "BASH_ENV", "PYTHONPATH", "WECOM_CLI_CONFIG_DIR")


def _clean_env() -> dict[str, str]:
    """剥离宿主注入的身份变量，其余（PATH/代理/证书等）原样保留。

    实现在 :func:`app.common.cli_env.clean_cli_env`：Judge 调用同一个 CLI，
    必须用同一套剥离规则，否则会出现"Runner 能跑、Judge 401"这种自相矛盾。
    """
    return clean_cli_env()


def _spawn(argv: list[str], prompt: str, run_dir: Path,
           timeout: int) -> subprocess.CompletedProcess:
    kwargs: dict[str, Any] = {
        "shell": False, "cwd": str(run_dir), "env": _clean_env(),
    }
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
    """退出码为 0 时的解析：这里是**严格**的，读不懂就报技术失败。"""
    payload = _load_object(stdout, flavor)
    if payload is None:
        # 把现场留一点下来：只说"不是合法 JSON"等于让人重跑一次去猜，
        # 而真实输出往往就在下一次重跑里被覆盖掉了。
        preview = _redact(_clip(stdout, 600)) or "<空>"
        raise RunnerFailure("RUNNER_RESPONSE_MALFORMED",
                            f"CLI 输出不是合法 JSON 对象；实际开头: {preview}",
                            retryable=False)
    if payload.get("is_error"):
        raise RunnerFailure("RUNNER_UPSTREAM_ERROR",
                            _redact(str(payload.get("result") or "CLI 返回错误"))[:600],
                            retryable=True)
    return payload


#: "没登录"的文案特征。CLI 在这种状态下**退出码是 0**、stdout 为空、错误只写
#: 在 stderr——如果不单独识别，会被归给"输出不是合法 JSON"，用户看到的是一句
#: 莫名其妙的技术失败，而不是"去登录一下"。这类失败重试也不会好，不可重试。
_AUTH_MARKERS = ("authentication required", "not logged in", "please log in",
                 "please use /login", "unauthorized", "no credentials")


def _looks_unauthenticated(stdout: str, stderr: str) -> bool:
    """只在**读不出结构化输出**时才判定：正常输出里提到认证字样不算。"""
    if stdout and stdout.strip():
        try:
            if isinstance(json.loads(stdout), dict):
                return False
        except json.JSONDecodeError:
            pass
    text = f"{stdout}\n{stderr}".lower()
    return any(marker in text for marker in _AUTH_MARKERS)


#: "轮次用完"的文案特征。codebuddy 撞上限时表现得比 claude 更隐蔽：
#: 退出码 **0**、stdout **全空**，只在 stderr 留一行 ``Max turns (8) exceeded``。
#: 不认这一条就会一路走到"输出不是合法 JSON"——把"任务没做完"报成"协议坏了"。
_MAX_TURNS_MARKERS = ("max turns", "maximum number of turns", "max_turns",
                      "turn limit reached")


def _looks_max_turns(stderr: str) -> bool:
    text = (stderr or "").lower()
    return any(marker in text for marker in _MAX_TURNS_MARKERS)


def _unwrap_envelope(payload: Any) -> dict[str, Any] | None:
    """把 CLI 的顶层输出收敛成"结果信封"。

    ``claude -p --output-format json`` 直接给一个对象；``codebuddy`` 同名字段给的是
    **整个会话的数组**（user message / reasoning / assistant message / ... 最后才是
    ``{"type": "result", ...}``）。后者的数组长度随模型是否推理、是否调工具而变，
    按"取最后一个元素"猜是脆的，所以显式找 ``type == "result"``；
    找不到时才退化成"最后一个对象"。
    """
    if isinstance(payload, dict):
        return payload
    if not isinstance(payload, list):
        return None
    for item in reversed(payload):
        if isinstance(item, dict) and item.get("type") == "result":
            return item
    for item in reversed(payload):
        if isinstance(item, dict):
            return item
    return None


def _parse_json_stream(stdout: str) -> dict[str, Any] | None:
    """逐行 JSON 的兜底：收集所有对象，再按信封规则挑最终结果。

    与 ``_parse_json_lines`` 的区别是它**保留 usage 与 is_error**：
    后者是给 codex 那种"只有文本事件"的输出用的，会把信封信息丢掉。
    """
    items: list[dict[str, Any]] = []
    for line in (stdout or "").splitlines():
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            items.append(payload)
    return _unwrap_envelope(items) if items else None


def _load_object(stdout: str, flavor: _Flavor) -> dict[str, Any] | None:
    """只解析，不判错。读不懂返回 ``None``——由调用方决定这算不算失败。"""
    if flavor.envelope == "json":
        try:
            payload = json.loads(stdout or "")
        except json.JSONDecodeError:
            # 同一个 ``--output-format json`` 在不同 CLI／不同运行形态下，
            # 既可能给"一个数组"，也可能退化成"每行一个对象"（有工具调用时尤其如此）。
            # 这里退一步走逐行，比直接判协议错误更有用。
            return _parse_json_stream(stdout)
        return _unwrap_envelope(payload)
    return _parse_json_lines(stdout)


def _interpret(completed: subprocess.CompletedProcess, flavor: _Flavor,
               emit: EmitEvent) -> tuple[dict[str, Any], str | None]:
    """把"进程怎么结束的"翻译成 ``(结构化输出, 未完成原因)``。

    退出码非 0 有两种完全不同的性质，混在一起会让重试预算被一种确定性的失败吃光：

    * **max-turns**：Agent 把轮次用完了。这是任务结论（没做完），不是环境故障——
      重试只会再花一次钱、再停在同一个地方。补丁照样采，结论记 FAILURE。
    * **其他非 0**：CLI 崩了、认证过期、上游 5xx。这才是可重试的技术失败。
    """
    stderr = _clip(completed.stderr, MAX_STDERR_CHARS)
    if _looks_unauthenticated(completed.stdout, completed.stderr or ""):
        message = (f"{flavor.name} CLI 未登录：在本机终端直接运行 `{flavor.name}`"
                   "（交互式）完成登录后重试。-p 非交互模式无法登录，"
                   "也没有 TTY 可以弹授权窗。")
        emit("ERROR", {"errorCode": "RUNNER_NOT_AUTHENTICATED", "message": message})
        raise RunnerFailure("RUNNER_NOT_AUTHENTICATED", message, retryable=False)

    if completed.returncode == 0:
        if not (completed.stdout or "").strip():
            # 轮次用完：这是任务结论（没做完），不是环境故障，也绝不是"协议错误"。
            # 补丁仍由 git diff 采集，结论记 FAILURE，不重试（重试只会再烧一遍预算）。
            if _looks_max_turns(completed.stderr or ""):
                return {}, "max_turns"
            if (completed.stderr or "").strip():
                # 有 stderr 却没有任何 stdout：CLI 自己出了问题，别降级成
                # "输出不是合法 JSON"——那句话对排查毫无帮助。
                detail = _redact(stderr)
                emit("ERROR", {"errorCode": "RUNNER_CLI_FAILED", "message": detail})
                raise RunnerFailure("RUNNER_CLI_FAILED",
                                    f"CLI 正常退出但没有输出: {detail}", retryable=True)
        return _parse_stdout(completed.stdout, flavor), None

    payload = _load_object(completed.stdout, flavor)
    if payload is None:
        emit("ERROR", {"errorCode": "RUNNER_CLI_FAILED",
                       "message": _redact(stderr) or f"退出码 {completed.returncode}"})
        raise RunnerFailure("RUNNER_CLI_FAILED",
                            f"CLI 退出码 {completed.returncode}: {_redact(stderr)}",
                            retryable=True)

    reason = _terminal_reason(payload)
    if reason == "max_turns":
        return payload, reason

    status = payload.get("api_error_status")
    if isinstance(status, int) and not isinstance(status, bool) and status >= 400:
        message = _redact(str(payload.get("result") or f"上游返回 {status}"))[:600]
        emit("ERROR", {"errorCode": "RUNNER_UPSTREAM_ERROR", "message": message})
        raise RunnerFailure("RUNNER_UPSTREAM_ERROR", message, retryable=True)

    detail = _redact(stderr) or _redact(str(payload.get("result") or "")) or "没有更多信息"
    emit("ERROR", {"errorCode": "RUNNER_CLI_FAILED",
                   "message": f"退出码 {completed.returncode}（{reason or '未给出原因'}）"})
    raise RunnerFailure(
        "RUNNER_CLI_FAILED",
        f"CLI 退出码 {completed.returncode}（{reason or '未给出原因'}）: {detail}",
        retryable=True)


def _terminal_reason(payload: dict[str, Any]) -> str | None:
    """进程结束原因。``error_max_turns`` 与 ``max_turns`` 是同一件事的两种写法。"""
    for key in ("terminal_reason", "subtype"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            name = value.strip()
            return name[len("error_"):] if name.startswith("error_") else name
    return None


def _model_label(envelope: dict[str, Any]) -> str:
    """轨迹里记"实际用了哪个模型"。CLI 自己报的 modelUsage 最可信；
    它没报就写 ``cli-default``，不要拼出 "None" 这种看着像故障的字符串。"""
    models = envelope.get("modelUsage")
    if isinstance(models, dict) and models:
        return ",".join(sorted(str(name) for name in models))[:120]
    return "cli-default"


def _permission_denials(envelope: dict[str, Any]) -> list[dict[str, str]]:
    """CLI 记录下来的"被拒调用"。只留工具名：命令正文可能带凭据，不进证据链。"""
    raw = envelope.get("permission_denials")
    if not isinstance(raw, list):
        return []
    denials: list[dict[str, str]] = []
    for item in raw[:20]:
        if not isinstance(item, dict):
            continue
        tool = item.get("tool_name") or item.get("toolName") or "unknown"
        denials.append({"tool": str(tool)[:64]})
    return denials


def _empty_patch_summary(denials: list[dict[str, str]]) -> str:
    """空补丁的摘要必须能区分"被拦住"和"没看懂题"。"""
    write_tools = {"Edit", "Write", "MultiEdit", "NotebookEdit", "edit_file", "write_file"}
    blocked = sorted({item["tool"] for item in denials} & write_tools)
    if blocked:
        return (f"补丁为空：{', '.join(blocked)} 被 CLI 拒绝，"
                "检查 WORKER_RUNNER_CLI_PERMISSION_MODE")
    return "补丁为空：Agent 没有修改任何文件"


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


#: 用量字段别名。同一个数字在不同 CLI 里有不同名字，只认一种就会把
#: "真实用量"变成"没有用量"——而成本统计和限流都依赖它。
_ALIASES: dict[str, tuple[str, ...]] = {
    "inputTokens": ("input_tokens", "prompt_tokens", "inputTokens"),
    "outputTokens": ("output_tokens", "completion_tokens", "outputTokens"),
    "cacheReadInputTokens": ("cache_read_input_tokens", "cache_read_tokens",
                             "cached_input_tokens", "cached_tokens",
                             "cacheReadInputTokens",
                             # OpenAI 风格把缓存命中放在 details 子对象里
                             "input_tokens_details", "prompt_tokens_details"),
    "cacheWriteInputTokens": ("cache_creation_input_tokens", "cache_write_input_tokens",
                              "cacheCreationInputTokens"),
}

_COST_KEYS = ("total_cost_usd", "cost_usd", "costUSD")
_POWER_COUNTED = ("inputTokens", "outputTokens", "cacheReadInputTokens",
                  "cacheWriteInputTokens")


def _extract_usage(envelope: dict[str, Any]) -> dict[str, Any]:
    """真实用量与成本。CLI 没报就是没有——不补 0。"""
    usage: dict[str, Any] = {}
    raw = envelope.get("usage")
    counted: set[str] = set()
    if isinstance(raw, dict):
        counted = _merge_usage(usage, raw)

    cost = _cost_of(envelope)
    # 顶层没有用量时，按模型聚合兜底（claude 的 modelUsage 是 map，codex 是单份）。
    # 只在"确实没有"时兜底：两份都读会把同一笔用量算两遍。
    if not counted:
        per_model = envelope.get("modelUsage")
        if isinstance(per_model, dict):
            models = [item for item in per_model.values() if isinstance(item, dict)]
            for item in models:
                counted |= _merge_usage(usage, item, accumulate=True)
            if models and cost is None:
                cost = _sum_model_cost(models)

    if counted:
        explicit = _first_int(raw, ("total_tokens", "totalTokens")) if isinstance(raw, dict) else None
        usage["totalTokens"] = explicit if explicit is not None else sum(
            usage.get(key, 0) for key in _POWER_COUNTED)
    if cost is not None:
        usage["costUsd"] = float(cost)
        usage["currency"] = "USD"
    model_usage = envelope.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        usage["models"] = sorted(str(name) for name in model_usage)[:5]
    return usage


def _merge_usage(target: dict[str, Any], source: dict[str, Any],
                 accumulate: bool = False) -> set[str]:
    """把一份用量写进 ``target``，返回这次真的填了哪些字段。"""
    filled: set[str] = set()
    for field, names in _ALIASES.items():
        value = _first_int(source, names)
        if value is None:
            continue
        target[field] = target.get(field, 0) + value if accumulate else value
        filled.add(field)
    return filled


def _first_int(source: dict[str, Any], names: tuple[str, ...]) -> int | None:
    for name in names:
        value = source.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
        # OpenAI 风格把缓存命中藏在 prompt_tokens_details.cached_tokens 里
        if isinstance(value, dict):
            nested = _first_int(value, ("cached_tokens", "cache_read_input_tokens"))
            if nested is not None:
                return nested
    return None


def _cost_of(envelope: dict[str, Any]) -> float | None:
    for key in _COST_KEYS:
        value = envelope.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _sum_model_cost(models: list[dict[str, Any]]) -> float | None:
    total = None
    for item in models:
        value = _cost_of(item)
        if value is not None:
            total = (total or 0.0) + value
    return total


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
