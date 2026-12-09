"""轮询器行为：完成、失败、重试提示与租约失效。

用假客户端替代 HTTP，验证的是**协议决策**（什么时候 complete、什么时候 fail、
租约失效后是否还敢提交），而不是网络细节。

V3 起"完成"= 执行结果 + 评测结论**一次交回**，所以这里的任务素材都带
``phase`` 与 ``planItems``：不带方案项的任务在真实系统里根本不存在
（方案是执行前冻结的），拿它做断言等于在测一个不会被领到的形状。
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from app.client import WorkerApiError, manifest_sha256
from app.config import Settings
from app.evaluator import registry
from app.evaluator.base import EvaluationDependencyError, TraceEvents, TraceRef
from app.poller import WorkerPoller
from app.runner.mock import MockRunner


class FakeClient:
    def __init__(self, task: dict[str, Any]) -> None:
        self.task = task
        self.claimed = False
        self.events: list[dict[str, Any]] = []
        self.completes: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []
        self.complete_error: Exception | None = None
        self.heartbeat_error: Exception | None = None
        self.heartbeat_calls = 0

    def claim(self, worker_id: str, capabilities: list[str], max_tasks: int):
        if self.claimed:
            return []
        self.claimed = True
        return [self.task]

    def heartbeat(self, attempt_id: str, lease_token: str):
        self.heartbeat_calls += 1
        if self.heartbeat_error:
            raise self.heartbeat_error
        return {"leaseUntil": "2030-01-01T00:00:00.000Z", "cancelled": False}

    def append_events(self, attempt_id: str, lease_token: str, events: list[dict[str, Any]]):
        self.events.extend(events)
        return [{"eventId": e["eventId"], "status": "ACCEPTED"} for e in events]

    def complete(self, attempt_id: str, lease_token: str, **kwargs: Any):
        if self.complete_error:
            raise self.complete_error
        self.completes.append({"attemptId": attempt_id, "leaseToken": lease_token, **kwargs})
        return {"attemptId": attempt_id, "status": "COMPLETED"}

    def fail(self, attempt_id: str, lease_token: str, **kwargs: Any):
        self.failures.append({"attemptId": attempt_id, "leaseToken": lease_token, **kwargs})
        return {"attemptId": attempt_id, "status": "FAILED"}

    def upload_artifact(self, *args: Any, **kwargs: Any):
        return {"id": "01J00000000000000000000099"}


def plan_items(*keys: str) -> list[dict[str, Any]]:
    return [{
        "planItemId": f"01ITEM{i + 1}{'0' * 20}",
        "executionOrder": i + 1,
        "required": True,
        "evaluator": {"key": key, "version": 1, "type": "RULE"},
        "config": {"outputPath": "answer"},
    } for i, key in enumerate(keys)]


def make_task() -> dict[str, Any]:
    return {
        "kind": "RUN",
        "runId": "01J00000000000000000000001",
        "attemptId": "01J00000000000000000000002",
        "attemptNo": 1,
        "leaseToken": "token-abc",
        "leaseUntil": "2030-01-01T00:00:00.000Z",
        "deadlineAt": "2030-01-01T00:00:00.000Z",
        "input": {
            "runnerType": "MOCK",
            "agentConfig": {"model": "mock-model"},
            "budget": {},
            "datasetCase": {"caseKey": "case-1", "taskType": "AGENT_TASK", "input": {}},
            "phase": "EXECUTE_AND_EVALUATE",
            "evalRound": 1,
            "planItems": plan_items("output.non_empty"),
        },
    }


@pytest.fixture()
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("WORKER_ID", "test-worker")
    monkeypatch.setenv("WORKER_CAPABILITIES", "RUN:MOCK")
    monkeypatch.setenv("WORKER_HEARTBEAT_INTERVAL", "0.05")
    monkeypatch.setenv("REPOPILOT_WORKER_TOKEN", "x")
    return Settings()


def test_success_completes_with_manifest(settings: Settings) -> None:
    client = FakeClient(make_task())
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings)

    summary = poller.run_once()

    assert summary.claimed == 1
    assert summary.completed == 1
    assert summary.failed == 0
    assert len(client.completes) == 1
    completion = client.completes[0]
    event_ids = [e["eventId"] for e in client.events]
    assert completion["task_outcome"] == "SUCCESS"
    assert completion["expected_event_count"] == len(event_ids)
    assert completion["manifest_sha256"] == manifest_sha256(event_ids)
    # 结论与执行结果同一次交回：MockRunner 的输出里有 answer，规则算子判 PASS
    evaluations = completion["evaluations"]
    assert len(evaluations) == 1
    assert evaluations[0]["planItemId"] == "01ITEM10" + "0" * 19
    assert evaluations[0]["verdict"] == "PASS"
    assert evaluations[0]["generatedBy"] == "RULE"


def test_business_failure_completes_with_failure_outcome(settings: Settings) -> None:
    client = FakeClient(make_task())
    poller = WorkerPoller(client, MockRunner("BUSINESS_FAILURE"), settings)

    summary = poller.run_once()

    assert summary.completed == 1
    assert client.completes[0]["task_outcome"] == "FAILURE"
    assert client.failures == []
    # 业务失败仍然要评测：任务跑完了，只是结果不好。
    # 这份 Mock 输出里没有 answer 字段，所以规则算子给的是 INDETERMINATE——
    # "证据不足"和"不通过"是两件事，不能因为它 task_outcome=FAILURE 就判 FAIL
    evaluations = client.completes[0]["evaluations"]
    assert len(evaluations) == 1
    assert evaluations[0]["verdict"] == "INDETERMINATE"


def test_technical_error_calls_fail(settings: Settings) -> None:
    client = FakeClient(make_task())
    poller = WorkerPoller(client, MockRunner("TECHNICAL_ERROR"), settings)

    summary = poller.run_once()

    assert summary.failed == 1
    assert client.completes == []
    assert client.failures[0]["error_code"] == "MOCK_TECHNICAL_ERROR"
    assert client.failures[0]["retryable_hint"] is False
    # 失败前的轨迹仍要上报，否则排障时看不到"跑到哪一步崩的"
    assert len(client.events) == 2


def test_retryable_error_requests_retry(settings: Settings) -> None:
    client = FakeClient(make_task())
    poller = WorkerPoller(client, MockRunner("RETRYABLE_ERROR"), settings)

    poller.run_once()

    assert client.failures[0]["retryable_hint"] is True


def test_stale_complete_is_abandoned(settings: Settings) -> None:
    client = FakeClient(make_task())
    client.complete_error = WorkerApiError(409, "STALE_ATTEMPT", "expired")
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings)

    summary = poller.run_once()

    assert summary.abandoned == 1
    assert summary.completed == 0
    assert summary.errors == []


def test_heartbeat_stale_prevents_completion(settings: Settings) -> None:
    client = FakeClient(make_task())
    client.heartbeat_error = WorkerApiError(409, "STALE_ATTEMPT", "lease revoked")
    poller = WorkerPoller(client, SlowRunner(), settings)

    summary = poller.run_once()

    assert summary.abandoned == 1
    assert client.completes == []
    assert client.heartbeat_calls >= 1


class SlowRunner(MockRunner):
    """执行时间超过一个心跳周期，让心跳有机会发现租约失效。"""

    def __init__(self) -> None:
        super().__init__("SUCCESS")

    def run(self, request, emit):  # type: ignore[no-untyped-def]
        time.sleep(0.3)
        return super().run(request, emit)


def test_no_plan_items_is_a_technical_failure(settings: Settings) -> None:
    # 方案项是执行前冻结的：一个都不下发说明这个 Run 无从评测，
    # 提交空 evaluations 只会换一个 400，不如当场报出来
    task = make_task()
    task["input"]["planItems"] = []
    client = FakeClient(task)
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings)

    summary = poller.run_once()

    assert summary.failed == 1
    assert summary.completed == 0
    assert client.completes == []
    assert client.failures[0]["error_code"] == "NO_PLAN_ITEMS"
    assert client.failures[0]["retryable_hint"] is False


def test_judge_usage_is_merged_into_the_attempt(settings: Settings) -> None:
    """Judge 的开销必须并进同一次尝试：V3 之后没有第二条成本通道了。"""
    client = FakeClient(make_task())
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings,
                          evaluators={"output.non_empty": UsageCostEvaluator()})

    summary = poller.run_once()

    assert summary.completed == 1
    usage = client.completes[0]["usage"]
    # Runner 报了 totalTokens=12 / costUsd=0.0；算子额外烧了 7 个 token、0.02 美元
    assert usage["totalTokens"] == 19
    assert usage["costUsd"] == 0.0
    assert usage["costAmount"] == 0.02
    assert usage["currency"] == "USD"


def test_unsupported_task_kind_is_failed_not_guessed(settings: Settings) -> None:
    task = make_task()
    task["kind"] = "EVALUATION"
    client = FakeClient(task)
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings)

    summary = poller.run_once()

    assert summary.failed == 1
    assert client.completes == []
    assert client.failures[0]["error_code"] == "UNSUPPORTED_TASK_KIND"


class UsageCostEvaluator:
    """产出与 OutputNonEmpty 相同，但带一笔自己的 usage。"""

    key = "output.non_empty"
    generated_by = "RULE"

    def evaluate(self, data, trace):  # type: ignore[no-untyped-def]
        from app.evaluator.base import EvaluationOutcome

        return EvaluationOutcome(verdict="PASS", score=1.0, reason="ok",
                                 usage={"totalTokens": 7, "costAmount": 0.02,
                                        "currency": "USD"})


def test_deadline_is_parsed(settings: Settings) -> None:
    # 协议时间是可选的；缺失时不应该让整个任务失败
    task = make_task()
    task.pop("deadlineAt")
    client = FakeClient(task)
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings)

    summary = poller.run_once()

    assert summary.completed == 1


# --------------------------------------------------------------------- 延迟重试投递


class RecordingPublisher:
    """记录投递调用，不碰 broker。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int]] = []

    def publish(self, run_id: str, routing_key: str, tier: int) -> bool:
        self.calls.append((run_id, routing_key, tier))
        return True

    def close(self) -> None:
        pass


def test_delayed_retry_follows_backend_routing_key(settings: Settings) -> None:
    """后端算好的投递键必须被原样使用。

    路由决策只有一处（Java 的 RabbitTopology）：Worker 自己推档位就会
    和后端算出两套答案——比如第一次失败就等 120 秒，或者重评失败
    （历史结论仍有效）被无谓重试。
    """
    client = FakeClient(make_task())
    publisher = RecordingPublisher()
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings,
                          retry_publisher=publisher)

    poller._schedule_delayed_retry(
        {"runId": "01J00000000000000000000001", "attemptId": "01J000000000000000000000AA"},
        {"retryScheduled": True, "retryRoutingKey": "retry.30s", "retryTier": 2})

    assert publisher.calls == [("01J00000000000000000000001", "retry.30s", 2)]


def test_no_retry_means_no_publication(settings: Settings) -> None:
    """不排重试时一条消息都不该发。

    多发的延迟消息不是无害的：它会让一个已经终态的 Run 被"叫醒"，
    Worker 去抢却抢不到（任务已终结），只是白耗一次领取。
    """
    client = FakeClient(make_task())
    publisher = RecordingPublisher()
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings,
                          retry_publisher=publisher)

    poller._schedule_delayed_retry({"runId": "01J00000000000000000000001"},
                                   {"retryScheduled": False, "retryRoutingKey": None,
                                    "retryTier": 0})

    assert publisher.calls == []


def test_missing_routing_key_is_not_guessed(settings: Settings) -> None:
    """后端说重试却没给键：不猜键，只留证据等巡逻补投。

    猜错的后果是投进不存在的 binding——消息被 broker 退回，
    而数据库那边已经写着"重试中"，两边看起来都没问题。
    """
    client = FakeClient(make_task())
    publisher = RecordingPublisher()
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings,
                          retry_publisher=publisher)

    poller._schedule_delayed_retry({"runId": "01J00000000000000000000001",
                                    "attemptId": "01J000000000000000000000AA"},
                                   {"retryScheduled": True, "retryRoutingKey": None,
                                    "retryTier": 1})

    assert publisher.calls == []


# --------------------------------------------------------- 纯评测：输出制品回拉


def make_eval_only_task(*, output: Any, artifact_id: str | None) -> dict[str, Any]:
    """构造一个纯评测任务（离线首评 / 重评）。

    ``output`` 与 ``artifact_id`` 是互斥的两种来源：大输出模式（
    ``WORKER_UPLOAD_ARTIFACT=true``）下回调只带 id，正文在对象存储里。
    """
    task = make_task()
    # V3 只有 kind=RUN 一种任务；纯评测靠 ``phase`` 分流，不是靠任务类型。
    task["input"] = {
        "phase": "EVALUATE_ONLY",
        "evalRound": 1,
        "planItems": plan_items("output.non_empty"),
        "runSnapshot": {
            "runId": task["runId"],
            "mode": "ONLINE",
            "taskOutcome": "SUCCESS",
            "output": output,
            "outputArtifactId": artifact_id,
            "usage": {},
            "datasetCase": {"caseKey": "case-1", "input": {}},
            "trace": {"sealed": True, "eventsUrl": "/internal/v1/runs/01/events",
                      "eventCount": 0, "manifestSha256": manifest_sha256([])},
        },
    }
    return task


class ArtifactClient(FakeClient):
    """记录回拉请求，并按需返回正文或抛错。"""

    def __init__(self, task: dict[str, Any], payload: dict[str, Any] | None = None) -> None:
        super().__init__(task)
        self.payload = payload if payload is not None else {"answer": "x"}
        self.downloads: list[tuple[str, str | None]] = []
        self.download_error: Exception | None = None

    def get(self, path: str) -> dict[str, Any]:
        return {"items": [], "hasMore": False}

    def download_output(self, artifact_id: str, run_id: str | None = None) -> dict[str, Any]:
        self.downloads.append((artifact_id, run_id))
        if self.download_error:
            raise self.download_error
        return self.payload


def test_evaluate_only_pulls_output_artifact_when_inline_is_absent(
        settings: Settings) -> None:
    """大输出模式：快照里只有 ``outputArtifactId``，必须回拉正文才评得动。

    不回拉的话，``output.non_empty`` 会把一份有效输出判成空——
    代码修复题更糟：``patch`` 直接"消失"，正确的修复会被算成 0 分。
    """
    task = make_eval_only_task(output=None, artifact_id="01ARTIFACT00000000000000A")
    client = ArtifactClient(task, {"answer": "完整输出"})
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings)

    summary = poller.run_once()

    assert summary.completed == 1
    assert client.downloads == [("01ARTIFACT00000000000000A", task["runId"])]
    evaluation = client.completes[0]["evaluations"][0]
    assert evaluation["verdict"] == "PASS", "回拉之后才算得出 PASS"


def test_evaluate_only_prefers_inline_output_and_skips_download(
        settings: Settings) -> None:
    """内联输出优先：回调里已经有正文时不该多跑一次下载。"""
    task = make_eval_only_task(output={"answer": "x"}, artifact_id=None)
    client = ArtifactClient(task)
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings)

    summary = poller.run_once()

    assert summary.completed == 1
    assert client.downloads == [], "有内联输出就不该回拉"


def test_evaluate_only_download_failure_is_technical_failure(
        settings: Settings) -> None:
    """回拉失败必须报技术失败，**不能**退化成"没有输出 → NOT_APPLICABLE"。"""
    task = make_eval_only_task(output=None, artifact_id="01ARTIFACT00000000000000B")
    client = ArtifactClient(task)
    client.download_error = WorkerApiError(503, "SERVICE_UNAVAILABLE", "对象存储暂时不可用")
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings)

    summary = poller.run_once()

    assert summary.completed == 0
    assert summary.failed == 1
    failure = client.failures[0]
    assert failure["error_code"] == "WORKER_API_ERROR"
    assert failure["retryable_hint"] is True, "存储抖动是可以重试的"


class _ExplodingEvaluator:
    """模拟"这一项算不出来"：模型不可用、CLI 未登录之类。"""

    def __init__(self, key: str, generated_by: str, error_code: str) -> None:
        self.key = key
        self.generated_by = generated_by
        self._error = EvaluationDependencyError(error_code, "模型返回空内容", retryable=False)

    def evaluate(self, data: Any, trace: Any) -> Any:
        raise self._error


def _plan_item(key: str, *, required: bool, order: int = 1) -> dict[str, Any]:
    return {"planItemId": f"01ITEM{order}0000000000000000000",
            "executionOrder": order, "required": required,
            "evaluator": {"key": key, "version": 1, "type": "LLM_JUDGE"},
            "config": {"outputPath": "answer"}}


def test_optional_evaluator_failure_does_not_kill_the_run(settings: Settings) -> None:
    """``required=false`` 的项算不出来时，Run 仍然收口，该项记 INDETERMINATE。

    反过来的行为（整条 Run 判 FAILED）很隐蔽：执行侧已经产出的补丁不会落库，
    于是"评审不可用"看起来像"Agent 什么都没改"，而且必需项的结论也一起丢了。
    """
    client = FakeClient(make_task())
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings, evaluators={
        "judge.rubric": _ExplodingEvaluator("judge.rubric", "LLM", "JUDGE_RESPONSE_EMPTY"),
        "output.non_empty": registry.get("output.non_empty"),
    })
    payload = {"runId": "01J00000000000000000000001", "evalRound": 1,
               "planItems": [_plan_item("output.non_empty", required=True, order=1),
                             _plan_item("judge.rubric", required=False, order=2)]}
    task = make_task()

    evaluations, _ = poller._evaluate_plan(
        task, payload, output={"answer": "2"}, output_artifact_id=None, usage={},
        case={"caseKey": "case-1"}, attempt_id="01J00000000000000000000002",
        trace=TraceEvents([], 0),
        trace_ref=TraceRef(sealed=False, events_url=None, event_count=0,
                           manifest_sha256=None))

    assert [item["planItemId"] for item in evaluations] == [
        "01ITEM10000000000000000000", "01ITEM20000000000000000000"]
    judge = evaluations[1]
    assert judge["verdict"] == "INDETERMINATE"
    assert judge["score"] is None
    assert judge["generatedBy"] == "LLM"  # 必须跟算子类型一致，否则后端 400
    assert judge["result"]["errorCode"] == "JUDGE_RESPONSE_EMPTY"


def test_required_evaluator_failure_still_fails_the_run(settings: Settings) -> None:
    """必需项算不出来仍然抛：那是"这个结论缺了实验就不成立"。"""
    client = FakeClient(make_task())
    poller = WorkerPoller(client, MockRunner("SUCCESS"), settings, evaluators={
        "judge.rubric": _ExplodingEvaluator("judge.rubric", "LLM", "JUDGE_RESPONSE_EMPTY"),
    })
    payload = {"runId": "01J00000000000000000000001", "evalRound": 1,
               "planItems": [_plan_item("judge.rubric", required=True)]}

    with pytest.raises(EvaluationDependencyError):
        poller._evaluate_plan(
            make_task(), payload, output={"answer": "2"}, output_artifact_id=None,
            usage={}, case={"caseKey": "case-1"},
            attempt_id="01J00000000000000000000002", trace=TraceEvents([], 0),
            trace_ref=TraceRef(sealed=False, events_url=None, event_count=0,
                               manifest_sha256=None))
