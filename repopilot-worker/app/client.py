"""Java 后端 Worker 协议客户端。

使用标准库 ``urllib`` 而不是新增 HTTP 依赖：Worker 的运行时依赖被锁定在
``requirements.txt``，为一个同步调用引入第三方库会让部署面变大，收益很小。

错误处理约定：
* 4xx/5xx 抛 :class:`WorkerApiError`，携带后端稳定错误码；
* 网络超时/连接错误由调用方（poller）决定是否重试；
* 在这里**不自动重试**——重试需要复用同一请求身份（leaseToken 与正文），
  那是业务决策，不应该藏在传输层。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any


class WorkerApiError(Exception):
    """后端返回的非 2xx 响应。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message

    @property
    def is_stale(self) -> bool:
        return self.code == "STALE_ATTEMPT"

    @property
    def retryable(self) -> bool:
        return self.status in (429, 503) or self.status >= 500


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class WorkerClient:
    """同步 HTTP 客户端（一个 Worker 进程一个实例，线程安全：无共享可变状态）。"""

    def __init__(self, base_url: str, token: str, *, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    # ------------------------------------------------------------------ 公共

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.token}"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers,
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                envelope = json.loads(raw)
            except json.JSONDecodeError:
                envelope = {}
            raise WorkerApiError(exc.code, envelope.get("code", "HTTP_ERROR"),
                                 envelope.get("message", raw[:200])) from exc
        if payload.get("code") != "OK":
            raise WorkerApiError(200, payload.get("code", "UNKNOWN"),
                                 payload.get("message", "unknown error"))
        return payload.get("data") or {}

    # ------------------------------------------------------------------ 消费统计（TASK-013-E）

    def report_consumer_stats(self, consumer_name: str, stats: dict[str, int]) -> None:
        """把本轮消费统计上报给后端（``POST /internal/v1/messaging/consumer-stats``）。

        **为什么消费结果必须由消费者上报**：后端数据库里看不到
        "一条消息被 reject 进了死信"这件事——在 ``outbox_events`` 里它仍然是
        ``PUBLISHED``（发布确实成功了），业务表里也没有任何痕迹
        （它压根没走到 ``claim-one`` 那一步）。消费成功的精确计数只在消费者进程里存在。

        **上报失败必须被调用方吞掉**：统计上报是观测手段，不是业务路径。
        让它把消息处理流程带崩，会用"观测手段坏了"换来"业务也坏了"。

        **上报的是增量**：后端累加。传累计值的话，进程重启会让计数倒退。
        """
        self._request("POST", "/internal/v1/messaging/consumer-stats", {
            "consumerName": consumer_name,
            "stats": stats,
        })

    # ------------------------------------------------------------------ 协议

    def claim(self, worker_id: str, capabilities: list[str], max_tasks: int) -> list[dict[str, Any]]:
        data = self._request("POST", "/internal/v1/work/claim", {
            "workerId": worker_id,
            "capabilities": capabilities,
            "maxTasks": max_tasks,
        })
        return data.get("tasks") or []

    def claim_one(self, worker_id: str, kind: str, task_id: str,
                  capabilities: list[str]) -> dict[str, Any]:
        """按 ID 抢占一个任务（V2 重构 Step 1）。

        返回可执行任务；后端返回 409 ``NOT_CLAIMABLE`` 表示"抢不到"——
        已被别人领走、状态/退避未就绪、或本 Worker 能力不匹配。
        这是正常结果而不是错误，**不做重试**：任务仍在数据库里，
        由后端巡逻重投；在传输层重试只会把消息变成热循环。
        """
        return self._request("POST", "/internal/v1/work/claim-one", {
            "workerId": worker_id,
            "kind": kind,
            "id": task_id,
            "capabilities": capabilities,
        })

    def get(self, path: str) -> dict[str, Any]:
        """读取相对路径（例如评测输入里的 eventsUrl）。"""
        return self._request("GET", path)

    def heartbeat(self, attempt_id: str, lease_token: str) -> dict[str, Any]:
        return self._request("POST", f"/internal/v1/run-attempts/{attempt_id}/heartbeat",
                             {"leaseToken": lease_token})

    def append_events(self, attempt_id: str, lease_token: str,
                      events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        data = self._request("POST", f"/internal/v1/run-attempts/{attempt_id}/events", {
            "leaseToken": lease_token,
            "events": events,
        })
        return data.get("items") or []

    def complete(self, attempt_id: str, lease_token: str, *, task_outcome: str,
                 output: dict[str, Any] | None, usage: dict[str, Any] | None,
                 expected_event_count: int, manifest_sha256: str,
                 output_artifact_id: str | None = None,
                 evaluations: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """交回执行结果与评测结论。

        **V3：一次交回。** 评测结论不再是"第二个任务"的结果，而是这次任务的一部分，
        所以它跟输出、轨迹清单一起出现在同一个请求体里。少一次领取、少一套租约、
        少一次心跳——也少了一个"执行完了但没人去评"的中间态。

        ``evaluations`` 必须覆盖方案里全部 ``required`` 的方案项，每项最多一条；
        后端缺项直接 400。可选方案项可以不给（表示"这个样本不适用该算子"）。
        """
        body: dict[str, Any] = {
            "leaseToken": lease_token,
            "taskOutcome": task_outcome,
            "output": output,
            "usage": usage,
            "expectedEventCount": expected_event_count,
            "eventManifestSha256": manifest_sha256,
        }
        if output_artifact_id:
            body["outputArtifactId"] = output_artifact_id
        if evaluations is not None:
            body["evaluations"] = evaluations
        return self._request("POST", f"/internal/v1/run-attempts/{attempt_id}/complete", body)

    def fail(self, attempt_id: str, lease_token: str, *, error_code: str, error_message: str,
             retryable_hint: bool, usage: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request("POST", f"/internal/v1/run-attempts/{attempt_id}/fail", {
            "leaseToken": lease_token,
            "errorCode": error_code,
            "errorMessage": error_message,
            "retryableHint": retryable_hint,
            "usage": usage,
        })

    def upload_artifact(self, run_id: str, attempt_id: str, lease_token: str,
                        content: bytes, *, filename: str, artifact_type: str = "OUTPUT") -> dict[str, Any]:
        boundary = "----repopilot" + uuid.uuid4().hex
        parts: list[bytes] = []
        for name, value in (("runId", run_id), ("attemptId", attempt_id),
                            ("leaseToken", lease_token), ("artifactType", artifact_type)):
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                         f"{value}\r\n".encode("utf-8"))
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                     f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
                     .encode("utf-8"))
        parts.append(content)
        parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        request = urllib.request.Request(
            self.base_url + "/internal/v1/artifacts", data=body, method="POST",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(body)),
            })
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                envelope = json.loads(raw)
            except json.JSONDecodeError:
                envelope = {}
            raise WorkerApiError(exc.code, envelope.get("code", "HTTP_ERROR"),
                                 envelope.get("message", raw[:200])) from exc
        return payload.get("data") or {}

    def download_artifact(self, artifact_id: str, run_id: str | None = None) -> bytes:
        """回拉已上传的输出制品（``GET /internal/v1/artifacts/{id}``）。

        存在的理由：``WORKER_UPLOAD_ARTIFACT=true`` 时，完成回调只带 ``outputArtifactId``，
        ``output`` 正文留在对象存储里。之后任何一次 ``EVALUATE_ONLY``（离线首评、重评、
        换算子重算）都要拿这份正文才能算——尤其代码修复题，没有 ``patch`` 就无从评分。
        没有这个读取口，"上传大输出"与"能重评"是互斥的，只能二选一。
        """
        query = f"?runId={urllib.parse.quote(run_id)}" if run_id else ""
        request = urllib.request.Request(
            self.base_url + f"/internal/v1/artifacts/{urllib.parse.quote(artifact_id)}{query}",
            method="GET",
            headers={"Accept": "*/*", "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                envelope = json.loads(raw)
            except json.JSONDecodeError:
                envelope = {}
            raise WorkerApiError(exc.code, envelope.get("code", "HTTP_ERROR"),
                                 envelope.get("message", raw[:200])) from exc

    def download_output(self, artifact_id: str, run_id: str | None = None) -> dict[str, Any]:
        """回拉输出制品并解析成 JSON 对象。

        内容不是 JSON 对象时抛 :class:`WorkerApiError`（200 + 稳定错误码）：
        这是一条"制品坏了"的确定结论，不该让调用方按网络抖动去重试。
        """
        blob = self.download_artifact(artifact_id, run_id)
        try:
            parsed = json.loads(blob.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkerApiError(200, "ARTIFACT_NOT_JSON",
                                 f"输出制品 {artifact_id} 不是合法 JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise WorkerApiError(200, "ARTIFACT_NOT_OBJECT",
                                 f"输出制品 {artifact_id} 不是 JSON 对象")
        return parsed


def event_payload(event: Any) -> dict[str, Any]:
    """把 RunnerEvent 转成协议字段（不含 eventId 排序逻辑）。"""
    return {
        "eventId": event.event_id,
        "eventType": event.event_type,
        "occurredAt": _iso(event.occurred_at),
        "sequenceNo": event.sequence_no,
        "payload": event.payload,
    }


def manifest_sha256(event_ids: list[str]) -> str:
    """事件清单摘要：eventId 按 ASCII 升序，LF 连接，末尾无 LF。"""
    import hashlib

    joined = "\n".join(sorted(event_ids))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def env_token() -> str:
    return os.environ.get("REPOPILOT_WORKER_TOKEN", "")
