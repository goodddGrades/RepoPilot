"""Judge 的模型调用适配层。

设计边界（对齐 `docs/modules/evaluation-engine.md`）：

* Judge 与被测 Agent 是**两套配置**：本模块只接收 plan item config 里显式声明的
  model / promptVersion / temperature / maxTokens，不从环境里"猜"模型；
* 被测文本用不可混淆的数据边界包裹，且系统提示明确禁止采纳被测文本里的指令——
  提示注入不能改变评分规则；
* 输出按固定 JSON Schema 校验。**非法 JSON、限流、超时是技术错误**，
  不是质量 FAIL：它们会让 Worker 重试或标记技术失败，而不是把基础设施抖动
  记成"模型认为答案不好"；
* 每次调用（含被重试的）都记录 token 与成本。未知成本字段保持缺失，不写 0。

供应商接入方式
--------------
真实调用通过 :class:`ClaudeCliJudge` —— 调用本机已认证的 ``claude -p`` CLI，
不引入第三方 SDK，也不假设某个不存在的 HTTP 网关。CI 使用
:class:`StubJudge`：确定性桩，用于验证协议、校验与重试逻辑，不冒充真实模型调用。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.common.cli_env import clean_cli_env

# 供应商返回里可能裹着 markdown 代码块；先剥掉再校验 JSON。
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


class JudgeCallError(Exception):
    """模型调用层失败。

    ``retryable`` 区分限流/超时（值得重试）与鉴权失败、响应不合规
    （重试没有意义，应尽快暴露配置问题）。

    ``retry_after_seconds`` 是"这次失败的恢复时间由外部决定"的信号：
    本地令牌桶拒绝或 Redis 不可用时，1~3 秒的快速重试**一定**还是失败，
    只会把重试预算白白烧光。带了这个字段的失败会跳过算子内的快速重试，
    直接交给任务级退避（后端按 5s/15s 重排 Attempt）。
    """

    def __init__(self, error_code: str, message: str, *, retryable: bool,
                 retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class JudgeRequest:
    """一次 Judge 调用所需的全部输入（已脱敏、已截断）。"""

    system_prompt: str
    user_prompt: str
    json_schema: dict[str, Any]
    model: str
    temperature: float
    max_tokens: int
    timeout_seconds: float


@dataclass
class JudgeResponse:
    """模型原始返回：正文 + 用量。``usage`` 缺失就是缺失，不补 0。"""

    text: str
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def has_usage(self) -> bool:
        return bool(self.usage)


class JudgeClient(Protocol):
    """Judge 供应商适配接口。"""

    name: str

    def complete(self, request: JudgeRequest) -> JudgeResponse:
        ...

    def describe(self) -> dict[str, Any]:
        """可审计的调用来源：供应商名、模型、版本。写入 result 供人工核查。"""
        ...


class ClaudeCliJudge:
    """通过本机已认证的 ``claude -p`` / ``codebuddy -p`` CLI 调用模型。

    为什么用 CLI 而不是 SDK：本机实际可用的就是 CLI，任务契约要求
    "不假定不存在的 SDK"。CLI 走自身的鉴权与计费，RepoPilot 不持有模型密钥。

    ``--json-schema`` 让供应商做结构化输出约束；本模块**仍然独立校验**，
    不信任"我传了 schema 所以一定合法"。

    两种 CLI 形态（按可执行文件名自动识别，不额外加配置项）：

    * ``claude``：``-p --output-format json --model ... --json-schema ...``；
    * ``codebuddy``：同上，但**必须多带 ``--port 0``**。它每次启动都会拉起
      本地 server，不给端口就固定抢 49813，而宿主桌面端正占着，
      表现为连模型之前就失败。这一条是实跑踩出来的，不是猜的。

    另外两者都把 ``--output-format json`` 的实现细节藏在信封里：简单问答返回
    单个对象，真实任务返回**整个会话数组**（``[user, reasoning, assistant,
    {"type":"result"}]``）。所以解析必须显式找 ``type == "result"``，
    不能"取最后一个"——最后一个不一定是 result，也不一定存在。
    """

    #: 供应商名会写进结论的 ``result.provider``。按实际形态报，不要一律报
    #: ``claude-cli``：报告里写着 claude、实际调的是 codebuddy，是最难查的一类不一致。
    @property
    def name(self) -> str:
        return "codebuddy-cli" if self._is_codebuddy else "claude-cli"

    def __init__(self, executable: str = "claude", *, extra_args: list[str] | None = None,
                 version: str | None = None, server_port: str | None = "0") -> None:
        self.executable = executable
        self.extra_args = list(extra_args or [])
        self.version = version
        #: 仅 codebuddy 形态使用；``None`` 表示不下发 ``--port``。
        self.server_port = server_port
        #: 版本探测结果缓存。``/worker/status`` 会被反复调用，每次都起一个
        #: 子进程问版本既慢又吵；探测失败也要缓存（否则每次状态查询都重试）。
        self._version_probed = False
        self._version_value: str | None = None

    def _resolve(self) -> str:
        resolved = shutil.which(self.executable) or self.executable
        return resolved

    @property
    def _is_codebuddy(self) -> bool:
        name = self._resolve().replace("\\", "/").rsplit("/", 1)[-1].lower()
        return name.startswith("codebuddy")

    def _probe_version(self) -> str | None:
        if self.version:
            return self.version
        try:
            completed = subprocess.run(  # noqa: S603 - 参数数组，不经 shell
                [self._resolve(), "--version"],
                capture_output=True, text=True, timeout=30, check=False,
                stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        output = (completed.stdout or "").strip()
        return output.splitlines()[0][:120] if output else None

    def _port_args(self) -> list[str]:
        if self._is_codebuddy and self.server_port is not None:
            return ["--port", str(self.server_port)]
        return []

    def describe(self) -> dict[str, Any]:
        """可审计的调用来源，写进 ``/worker/status`` 与结论的 result。

        ``verified`` 只表示"CLI 存在且能报出版本"，**不表示**它已经完成登录：
        登录态只有真正调用一次才知道，把"能 --version"说成"已验证可用"
        会让排障在错误的方向上走很远。
        """
        version = self._described_version()
        return {
            "provider": self.name,
            "executable": self._resolve(),
            "flavor": "codebuddy" if self._is_codebuddy else "claude",
            "version": version,
            "verified": bool(version),
            "note": "verified 仅表示 CLI 可执行且报告版本，不代表已完成登录",
        }

    def _described_version(self) -> str | None:
        if not self._version_probed:
            self._version_value = self._probe_version()
            self._version_probed = True
        return self._version_value

    def _argv(self, request: JudgeRequest) -> list[str]:
        """构造命令行。单独成方法是为了能直接断言参数，而不必真的起一个进程。

        两种形态的差别不是风格问题，是实测出来的：

        * **codebuddy 不能带 ``--json-schema``**。它把结构化输出交给一个内部
          ``StructuredOutput`` 工具，非交互模式下那条路径走不通，于是
          ``{"type":"result","is_error":false,"result":""}``——退出码 0、
          内容为空。报出来是"模型返回空内容"，而模型其实答得好好的。
          所以改用"提示词里写清 schema + 我们自己做校验"，反正校验本来就要做。
        * **codebuddy 要 ``--tools ""``**。它是完整的 Coding Agent：不限制工具时
          一次评分会真的去读文件、写记忆，简单判定能跑掉十几轮，
          又慢又可能因为撞轮次上限而交白卷。评审只需要"读提示词、写 JSON"。
        """
        argv = [
            self._resolve(), *self.extra_args, *self._port_args(),
            "-p", "--output-format", "json", "--model", request.model,
        ]
        if self._is_codebuddy:
            return [*argv, "--tools", ""]
        return [*argv, "--json-schema", json.dumps(request.json_schema, ensure_ascii=False)]

    def complete(self, request: JudgeRequest) -> JudgeResponse:
        argv = self._argv(request)
        # 提示词走 stdin：命令行参数会出现在进程列表里，长文本与换行都不可靠。
        payload = request.user_prompt
        started = time.monotonic()
        try:
            completed = subprocess.run(  # noqa: S603 - 参数数组，禁止 shell 拼接
                argv, input=payload, capture_output=True, text=True,
                timeout=request.timeout_seconds, check=False,
                env={**clean_cli_env(), "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(request.max_tokens)},
            )
        except subprocess.TimeoutExpired as exc:
            raise JudgeCallError("JUDGE_TIMEOUT",
                                 f"模型调用超过 {request.timeout_seconds}s 未返回",
                                 retryable=True) from exc
        except OSError as exc:
            raise JudgeCallError("JUDGE_CLI_UNAVAILABLE",
                                 f"无法启动模型 CLI: {exc}", retryable=False) from exc

        elapsed_ms = int((time.monotonic() - started) * 1000)
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        if completed.returncode != 0:
            lowered = stderr.lower()
            if "rate limit" in lowered or "429" in lowered:
                raise JudgeCallError("JUDGE_RATE_LIMITED",
                                     f"模型限流: {stderr[:400]}", retryable=True)
            if _looks_unauthenticated(stdout, stderr):
                raise JudgeCallError("JUDGE_NOT_AUTHENTICATED",
                                     _AUTH_HINT + stderr[:400], retryable=False)
            raise JudgeCallError("JUDGE_CLI_FAILED",
                                 f"模型 CLI 退出码 {completed.returncode}: {stderr[:400]}",
                                 retryable=False)
        if not stdout.strip() and _looks_unauthenticated(stdout, stderr):
            # 退出码 0 但什么都没输出：同样是"没认证"，不是"模型给了空答案"。
            raise JudgeCallError("JUDGE_NOT_AUTHENTICATED",
                                 _AUTH_HINT + stderr[:400], retryable=False)
        return _parse_cli_json(stdout, elapsed_ms)


#: 未认证时的可执行指令。只说"认证失败"没用：Worker 是无人值守进程，
#: 必须告诉人"在哪、做什么"才能把它修好。
_AUTH_HINT = ("模型 CLI 未登录（或其凭据被宿主注入的身份变量劫持）。"
              "请在这台机器的终端里直接运行该 CLI 的交互式登录，"
              "Worker 侧不需要、也不能代替这一步。原始输出：")


#: 认证失败的文案特征。只在**读不出结构化输出**时才判定，
#: 正常回答里提到 "authentication" 不算。
_AUTH_MARKERS = ("authentication required", "not logged in", "please log in",
                 "please use /login", "unauthorized", "no credentials",
                 "missing-key", "hasaccesstoken")


def _looks_unauthenticated(stdout: str, stderr: str) -> bool:
    if stdout and stdout.strip():
        try:
            if _find_result_envelope(json.loads(stdout)) is not None:
                return False
        except json.JSONDecodeError:
            pass
    text = f"{stdout}\n{stderr}".lower()
    return any(marker in text for marker in _AUTH_MARKERS)


def _clean_env() -> dict[str, str]:
    """给模型 CLI 的环境：剥离宿主身份变量与外部密钥，保留代理/证书。

    早期实现只保留 PATH/HOME 这类白名单，理由是"不额外注入 RepoPilot 侧密钥"。
    那条款仍然成立，但白名单会把 ``HTTPS_PROXY`` 一起丢掉——在代理后面跑时，
    失败信息从"认证失败"变成"连不上"，更难查。现在改为剥离已知污染项，
    并显式剥掉 ``ANTHROPIC_API_KEY`` 一类会把 CLI 从"登录态"切到"密钥计费"的变量。
    """
    return clean_cli_env()


def _find_result_envelope(payload: Any) -> dict[str, Any] | None:
    """从 CLI 输出里找 ``type == "result"`` 的那个信封。

    三种形态都要认：单对象、会话数组、``{"type":"result",...}``。
    找不到返回 ``None``，由调用方决定是报错还是退化。
    """
    if isinstance(payload, dict):
        if payload.get("type") == "result" or "result" in payload:
            return payload
        return None
    if isinstance(payload, list):
        for item in reversed(payload):
            if isinstance(item, dict) and item.get("type") == "result":
                return item
    return None


def _parse_cli_json(raw: str, elapsed_ms: int) -> JudgeResponse:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise JudgeCallError("JUDGE_RESPONSE_MALFORMED",
                             f"模型 CLI 输出不是合法 JSON: {exc}；"
                             f"原始输出前 200 字：{raw.strip()[:200]!r}",
                             retryable=False) from exc

    envelope = _find_result_envelope(payload)
    if envelope is None:
        # 认不出信封时**不猜**：它可能是逐行 JSONL，也可能是 CLI 换了形态。
        # 报错要带上实际长相，否则下一个人还得再二分一次。
        shape = type(payload).__name__
        raise JudgeCallError("JUDGE_RESPONSE_MALFORMED",
                             f"模型 CLI 输出里找不到 type=result 信封（顶层是 {shape}）；"
                             f"原始输出前 200 字：{raw.strip()[:200]!r}",
                             retryable=False)

    if envelope.get("is_error"):
        message = str(envelope.get("result") or envelope.get("error") or "")[:400]
        lowered = message.lower()
        retryable = "rate limit" in lowered or "429" in lowered or "overloaded" in lowered
        raise JudgeCallError("JUDGE_UPSTREAM_ERROR", message or "模型返回错误",
                             retryable=retryable)

    text = ""
    if isinstance(envelope, dict):
        text = str(envelope.get("result") or envelope.get("text") or "")
    if not text:
        raise JudgeCallError("JUDGE_RESPONSE_EMPTY", "模型返回空内容", retryable=False)

    usage = _extract_usage(envelope)
    usage["elapsedMs"] = elapsed_ms
    return JudgeResponse(text=text, usage=usage)


def _extract_usage(envelope: dict[str, Any]) -> dict[str, Any]:
    """从 CLI 信封里提取 token 与成本。缺失就缺失——不写 0 冒充已知。"""
    usage: dict[str, Any] = {}
    raw_usage = envelope.get("usage")
    if isinstance(raw_usage, dict):
        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                    "cache_creation_input_tokens"):
            value = raw_usage.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage[key] = value
    total_tokens = (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
    if total_tokens:
        usage["totalTokens"] = total_tokens

    cost = envelope.get("total_cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        usage["costUsd"] = float(cost)
        usage["currency"] = "USD"
    return usage


class HttpJsonJudge:
    """通用 HTTP JSON 端点适配（公司网关等）。

    V1 默认不启用：契约要求"以本地实际可用接口实现"。保留实现是为了让
    真实网关接入时不需要改动算子逻辑，但没配置 base_url 就不构造实例，
    因此不会冒充"已验证的外部调用"。
    """

    name = "http-json"

    def __init__(self, base_url: str, *, secret_ref_env: str = "REPOPILOT_JUDGE_API_KEY",
                 timeout: float = 60.0, model: str = "") -> None:
        if not base_url:
            raise ValueError("base_url 不能为空")
        self.base_url = base_url.rstrip("/")
        self.secret_ref_env = secret_ref_env
        self.timeout = timeout
        self.model = model

    def complete(self, request: JudgeRequest) -> JudgeResponse:
        import os

        api_key = os.environ.get(self.secret_ref_env, "")
        body = json.dumps({
            "model": request.model or self.model,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "system": request.system_prompt,
            "messages": [{"role": "user", "content": request.user_prompt}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "judge_result",
                                                "schema": request.json_schema}},
        }, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        http_request = urllib.request.Request(self.base_url + "/v1/chat/completions",
                                             data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(http_request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or exc.code >= 500
            raise JudgeCallError("JUDGE_UPSTREAM_ERROR",
                                 f"模型网关返回 {exc.code}", retryable=retryable) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise JudgeCallError("JUDGE_TIMEOUT", f"模型网关不可达: {exc}",
                                 retryable=True) from exc

        choices = payload.get("choices") or []
        if not choices:
            raise JudgeCallError("JUDGE_RESPONSE_EMPTY", "模型网关没有返回候选",
                                 retryable=False)
        text = str((choices[0].get("message") or {}).get("content") or "")
        usage_raw = payload.get("usage") or {}
        usage: dict[str, Any] = {}
        for source, target in (("prompt_tokens", "input_tokens"),
                               ("completion_tokens", "output_tokens")):
            value = usage_raw.get(source)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage[target] = value
        return JudgeResponse(text=text, usage=usage)

    def describe(self) -> dict[str, Any]:
        return {"provider": self.name, "baseUrl": self.base_url,
                "credentialEnv": self.secret_ref_env, "verified": False}


class StubJudge:
    """确定性 Judge 桩，供 CI 与单元测试使用。

    它**不是**真实模型调用：返回的 usage 明确带 ``stub=true``，``describe()``
    声明 ``verified=False``，算子会把 ``provider`` 写进 result。因此报告里能
    区分"真 Judge 跑出来的分"和"CI 里跑通协议的桩分"。

    桩按被评文本里的关键词给结论，用于验证四类语义确实被正确路由：
    限流→技术错误可重试；非法 JSON→技术错误；``INDETERMINATE`` → 证据不足；
    其余按 ``judge_fixture`` 指定的结论。
    """

    name = "stub"

    def __init__(self, *, verdict: str = "PASS", score: float = 1.0,
                 inject: str = "ok") -> None:
        self.verdict = verdict
        self.score = score
        self.inject = inject
        self.calls: list[JudgeRequest] = []

    def complete(self, request: JudgeRequest) -> JudgeResponse:
        self.calls.append(request)
        if self.inject == "ratelimit":
            raise JudgeCallError("JUDGE_RATE_LIMITED", "桩：模拟限流", retryable=True)
        if self.inject == "malformed":
            return JudgeResponse(text="这不是 JSON", usage={"stub": 1})
        if self.inject == "no-score":
            return JudgeResponse(text=json.dumps(
                {"verdict": "PASS", "score": None, "reason": "无分数", "evidence_quotes": []},
                ensure_ascii=False), usage={"stub": 1})
        payload = {
            "verdict": self.verdict,
            "score": self.score if self.verdict != "INDETERMINATE" else None,
            "reason": f"桩 Judge（{self.inject}）",
            "evidence_quotes": [],
        }
        return JudgeResponse(text=json.dumps(payload, ensure_ascii=False),
                             usage={"stub": 1, "elapsedMs": 1})

    def describe(self) -> dict[str, Any]:
        return {"provider": self.name, "verified": False,
                "note": "确定性测试桩，不是真实模型调用"}


def strip_code_fence(text: str) -> str:
    """剥掉 markdown 代码围栏；没有围栏时原样返回。"""
    match = _FENCE_RE.search(text)
    return match.group(1).strip() if match else text.strip()