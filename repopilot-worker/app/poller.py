"""领取—执行—评测—回传循环（V3：一题一任务）。

**V3 之前**这里有两个任务分支：``kind=RUN`` 走 Agent 执行、``kind=EVALUATION`` 走算子。
它们各有自己的领取、心跳、完成与失败接口（``/run-attempts`` 与 ``/job-attempts``），
于是同一道题被撕成两拨 Worker 抢单：执行完的 Run 要等某个声明了 ``EVAL:<key>`` 的
Worker 领到评测任务才出分数，两拨人之间还夹着一个"批次"来界定范围。

**V3 之后**只有一种任务：一个 Run。Worker 领到它之后

1. （仅首次）调 Agent 采集 Trace 并上传事件；
2. 当场按任务下发的方案项跑规则/单测/Judge；
3. 用**一次** ``/complete`` 把输出、轨迹清单与每个方案项的结论一起交回。

评测因此不再需要独立的能力声明与独立的重试预算：它跟着执行走，同一次尝试、同一份租约。

阶段由后端下发
--------------

* ``EXECUTE_AND_EVALUATE``：首次。跑 Agent，然后拿**刚刚产出的输出**评测。
  此时 Run 还没封口，所以评测读的是本地刚上传的那批事件——不是服务端，
  因为服务端此刻还没有「已封口轨迹」可读。
* ``EVALUATE_ONLY``：离线导入的首次评测与所有重评。不跑 Agent，
  直接拿后端给的 ``runSnapshot``（已封口输出 + 轨迹清单）评测。
  轨迹从服务端逐页读并校验条数与摘要，**不拿残缺轨迹去判分**。

失败语义
--------

* ``verdict=FAIL`` 是**质量失败**，仍然是一次正常完成——任务跑完了，只是结果不好；
  把它当技术失败重试会让"答错了"变成"没答"。
* 算子配置错误（``EvaluatorConfigError``）→ ``/fail`` 且不可重试。
  方案是执行前冻结的，配错了重跑一百次也一样错。
* 依赖不可用（``EvaluationDependencyError.retryable``）→ ``/fail`` 且可重试，
  例如轨迹接口 5xx、Judge 上游限流。
* 心跳返回 409（租约失效）→ 置取消位，主线程**不再提交完成**：
  即使本地已经算出结果，也不能写进已被别人接管的 Attempt。

不在这里做"完成之后的重试"：完成失败如果是 409，说明这次执行已经作废；
如果是 5xx/超时，用同一正文重放一次（幂等），仍失败就留给后端回收。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.client import WorkerApiError, WorkerClient, event_payload, manifest_sha256
from app.common.logging import get_logger
from app.common.usage import merge_many
from app.config import Settings
from app.evaluator import registry
from app.evaluator.base import (
    EvaluationDependencyError,
    EvaluationInput,
    EvaluationOutcome,
    Evaluator,
    EvaluatorConfigError,
    TraceEvents,
    TraceRef,
)
from app.evaluator.trace import TraceReader
from app.retry_publisher import RetryPublisher
from app.runner.base import Runner, RunnerFailure, RunnerRequest
from app.runner.mock import build_event_collector

log = get_logger("app.poller")

#: 任务阶段：与后端 ``WorkerDtos.PHASE_*`` 保持一致。
PHASE_EXECUTE_AND_EVALUATE = "EXECUTE_AND_EVALUATE"
PHASE_EVALUATE_ONLY = "EVALUATE_ONLY"


@dataclass
class PollSummary:
    claimed: int = 0
    completed: int = 0
    failed: int = 0
    abandoned: int = 0
    runs: int = 0
    evaluations: int = 0
    errors: list[str] = field(default_factory=list)


class WorkerPoller:
    def __init__(self, client: WorkerClient, runner: Runner | None, settings: Settings,
                 evaluators: dict[str, Evaluator] | None = None,
                 trace_reader: TraceReader | None = None,
                 retry_publisher: RetryPublisher | None = None) -> None:
        self.client = client
        self.runner = runner
        self.settings = settings
        self.evaluators = evaluators if evaluators is not None else {}
        self.trace_reader = trace_reader or TraceReader(client)
        # 懒连接：不失败就永远不碰 broker，所以"没配 RabbitMQ"的部署照样能跑
        self.retry_publisher = retry_publisher or RetryPublisher(settings)

    # ------------------------------------------------------------------ 单轮

    def run_once(self) -> PollSummary:
        summary = PollSummary()
        tasks = self.client.claim(self.settings.worker_id, self.settings.capabilities,
                                  self.settings.max_tasks)
        summary.claimed = len(tasks)
        for task in tasks:
            self._execute_task(task, summary)
        return summary

    def run_once_by_id(self, kind: str, task_id: str) -> PollSummary:
        """按 ID 抢占并执行**一个**任务（V2 重构 Step 1）。

        与 :meth:`run_once` 的唯一区别是候选来源：这里不做扫描，
        直接拿消息里的 ID 去抢。抢不到（409 ``NOT_CLAIMABLE``）就当作"这一轮没活"，
        不重试也不报错——任务还在库里，后端巡逻会重新投递。

        为什么不在回调里调用它：claim 会给任务一个租约。领完排在执行线程里等待时，
        租约可能先过期，任务被别的 Worker 接手，这里就成了"领了但没执行"的僵尸。
        """
        summary = PollSummary()
        try:
            task = self.client.claim_one(self.settings.worker_id, kind, task_id,
                                         self.settings.capabilities)
        except WorkerApiError as exc:
            if exc.status in (404, 409):
                log.info("任务不可领取，跳过: kind=%s id=%s (%s)", kind, task_id, exc.code)
                return summary
            raise
        if not task:
            return summary
        summary.claimed = 1
        self._execute_task(task, summary)
        return summary

    def _execute_task(self, task: dict[str, Any], summary: PollSummary) -> None:
        try:
            # V3 只有一种任务。后端对 ``kind != RUN`` 的 claim 直接 400，
            # 所以走到这里还不等于 RUN，说明协议对不上——按不支持处理，
            # 而不是猜一个分支去跑。
            if task.get("kind") not in (None, "RUN"):
                log.error("不支持的任务类型: kind=%s runId=%s", task.get("kind"),
                          task.get("runId"))
                self._try_fail(task, "UNSUPPORTED_TASK_KIND",
                               f"V3 只支持 kind=RUN，收到 {task.get('kind')}", retryable=False)
                summary.failed += 1
                return
            self.execute(task, summary)
        except WorkerApiError as exc:
            if exc.is_stale:
                summary.abandoned += 1
                log.warning("任务已失效，跳过回传: %s", exc.message)
            else:
                summary.errors.append(str(exc))
                log.error("任务回传失败: %s", exc)
        except Exception as exc:  # noqa: BLE001 - 单个任务失败不能拖垮循环
            summary.errors.append(str(exc))
            log.exception("执行任务异常")
            self._try_fail(task, "WORKER_INTERNAL_ERROR", str(exc), retryable=False)

    # ------------------------------------------------------------------ 一个 Run

    def execute(self, task: dict[str, Any], summary: PollSummary) -> None:
        payload = task.get("input") or {}
        phase = str(payload.get("phase") or PHASE_EXECUTE_AND_EVALUATE)
        if phase == PHASE_EVALUATE_ONLY:
            self._run_evaluate_only(task, payload, summary)
        else:
            self._run_execute_and_evaluate(task, payload, summary)

    # ------------------------------------------------------------------ 首次：执行 + 评测

    def _run_execute_and_evaluate(self, task: dict[str, Any], payload: dict[str, Any],
                                  summary: PollSummary) -> None:
        if self.runner is None:
            self._try_fail(task, "NO_RUNNER", "Worker 没有可用的 Runner 实现", retryable=False)
            summary.failed += 1
            return
        attempt_id = task["attemptId"]
        lease_token = task["leaseToken"]
        case = payload.get("datasetCase") or {}

        runner_request = RunnerRequest(
            run_id=task["runId"],
            attempt_id=attempt_id,
            attempt_no=task["attemptNo"],
            runner_type=payload.get("runnerType", "MOCK"),
            agent_config=payload.get("agentConfig") or {},
            budget=payload.get("budget") or {},
            case=case,
            deadline_at=_parse_instant(task.get("deadlineAt")),
        )

        cancelled = threading.Event()
        stop_heartbeat = threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat_loop,
                                     args=(attempt_id, lease_token, stop_heartbeat, cancelled),
                                     name=f"heartbeat-{attempt_id[:8]}", daemon=True)
        heartbeat.start()

        emit, events = build_event_collector()
        try:
            result = self.runner.run(runner_request, emit)
            # 先把轨迹送上去再评测：评测要读这份轨迹，成败都要有。
            accepted_ids = self._upload_events(attempt_id, lease_token,
                                               [event for event in events])
            evaluations, judge_usage = self._evaluate_plan(
                task, payload,
                output=result.output,
                output_artifact_id=None,
                usage=result.usage or {},
                case=case,
                attempt_id=attempt_id,
                trace=self._local_trace(events),
                trace_ref=self._local_trace_ref(accepted_ids))
        except RunnerFailure as failure:
            stop_heartbeat.set()
            if cancelled.is_set():
                summary.abandoned += 1
                return
            # 失败 Attempt 的轨迹同样是证据：错误发生在哪一步要能回溯
            self._upload_events(attempt_id, lease_token, events)
            self._try_fail(task, failure.error_code, failure.message, retryable=failure.retryable)
            summary.failed += 1
            return
        except EvaluatorConfigError as exc:
            stop_heartbeat.set()
            if cancelled.is_set():
                summary.abandoned += 1
                return
            self._try_fail(task, exc.error_code, exc.message, retryable=False)
            summary.failed += 1
            return
        except EvaluationDependencyError as exc:
            stop_heartbeat.set()
            if cancelled.is_set():
                summary.abandoned += 1
                return
            self._try_fail(task, exc.error_code, exc.message, retryable=exc.retryable)
            summary.failed += 1
            return
        except WorkerApiError as exc:
            # 事件上传或制品上传撞上后端抖动：这是**传输**失败，不是执行失败。
            # 当成不可重试的 RUNNER_CRASHED 会让一次 5xx 白白吃掉重试预算；
            # 按 exc.retryable 交给后端的重试预算，它比本地更清楚该等多久。
            stop_heartbeat.set()
            if cancelled.is_set() or exc.is_stale:
                summary.abandoned += 1
                return
            self._try_fail(task, "WORKER_API_ERROR", str(exc), retryable=exc.retryable)
            summary.failed += 1
            return
        except Exception as exc:  # noqa: BLE001
            stop_heartbeat.set()
            if cancelled.is_set():
                summary.abandoned += 1
                return
            self._try_fail(task, "RUNNER_CRASHED", str(exc), retryable=False)
            summary.failed += 1
            return
        finally:
            stop_heartbeat.set()

        if cancelled.is_set():
            summary.abandoned += 1
            log.warning("租约失效，放弃提交结果: attempt=%s", attempt_id)
            return

        output_artifact_id = None
        inline_output = result.output
        if self.settings.upload_artifact and result.output is not None:
            import json

            blob = json.dumps(result.output, ensure_ascii=False, sort_keys=True).encode("utf-8")
            artifact = self.client.upload_artifact(
                task["runId"], attempt_id, lease_token, blob,
                filename="output.json", artifact_type="OUTPUT")
            output_artifact_id = artifact["id"]
            inline_output = None

        completion = {
            "attempt_id": attempt_id,
            "lease_token": lease_token,
            "task_outcome": result.task_outcome,
            "output": inline_output,
            "usage": merge_many(result.usage, judge_usage),
            "expected_event_count": len(accepted_ids),
            "manifest_sha256": manifest_sha256(accepted_ids),
            "evaluations": evaluations,
        }
        if output_artifact_id:
            completion["output_artifact_id"] = output_artifact_id

        self._complete(completion)
        summary.completed += 1
        summary.runs += 1
        summary.evaluations += len(evaluations)

    # ------------------------------------------------------------------ 纯评测

    def _run_evaluate_only(self, task: dict[str, Any], payload: dict[str, Any],
                           summary: PollSummary) -> None:
        """离线首次评测与重评：不跑 Agent，拿已封口的输出重新算分。

        这个阶段**不需要 Runner**——它要的输入全在 ``runSnapshot`` 里。
        所以纯评测 Worker 依然能干活；只是它已经不能通过声明 ``EVAL:*`` 来区分自己，
        能不能领到任务只看 ``RUN:<runnerType>``。
        """
        attempt_id = task["attemptId"]
        lease_token = task["leaseToken"]
        snapshot = payload.get("runSnapshot") or {}
        trace_info = snapshot.get("trace") or {}
        trace_ref = TraceRef(
            sealed=bool(trace_info.get("sealed")),
            events_url=trace_info.get("eventsUrl"),
            event_count=int(trace_info.get("eventCount") or 0),
            manifest_sha256=trace_info.get("manifestSha256"),
        )

        cancelled = threading.Event()
        stop_heartbeat = threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat_loop,
                                     args=(attempt_id, lease_token, stop_heartbeat, cancelled),
                                     name=f"eval-heartbeat-{attempt_id[:8]}", daemon=True)
        heartbeat.start()
        try:
            trace = self.trace_reader.load(trace_ref)
            evaluations, judge_usage = self._evaluate_plan(
                task, payload,
                output=self._snapshot_output(task, snapshot),
                output_artifact_id=snapshot.get("outputArtifactId"),
                usage=snapshot.get("usage") or {},
                case=snapshot.get("datasetCase") or {},
                attempt_id=attempt_id,
                trace=trace,
                trace_ref=trace_ref)
        except EvaluatorConfigError as exc:
            stop_heartbeat.set()
            if cancelled.is_set():
                summary.abandoned += 1
                return
            self._try_fail(task, exc.error_code, exc.message, retryable=False)
            summary.failed += 1
            return
        except EvaluationDependencyError as exc:
            stop_heartbeat.set()
            if cancelled.is_set():
                summary.abandoned += 1
                return
            self._try_fail(task, exc.error_code, exc.message, retryable=exc.retryable)
            summary.failed += 1
            return
        except WorkerApiError as exc:
            stop_heartbeat.set()
            if cancelled.is_set() or exc.is_stale:
                summary.abandoned += 1
                return
            self._try_fail(task, "WORKER_API_ERROR", str(exc), retryable=exc.retryable)
            summary.failed += 1
            return
        except Exception as exc:  # noqa: BLE001
            stop_heartbeat.set()
            if cancelled.is_set():
                summary.abandoned += 1
                return
            self._try_fail(task, "EVALUATOR_CRASHED", str(exc), retryable=False)
            summary.failed += 1
            return
        finally:
            stop_heartbeat.set()

        if cancelled.is_set():
            summary.abandoned += 1
            log.warning("租约失效，放弃提交评测结果: attempt=%s", attempt_id)
            return

        completion = {
            "attempt_id": attempt_id,
            "lease_token": lease_token,
            "task_outcome": str(snapshot.get("taskOutcome") or "SUCCESS"),
            # 已封口的输出是权威值，不由这次纯评测改写：这里不重复提交 output。
            # attempt 只是结论的审计指针（evaluation_results.run_attempt_id）。
            "output": None,
            # Judge 的开销记在**这次**尝试上，否则报告的"全部尝试成本"会漏掉重评花的钱
            "usage": judge_usage,
            # 纯评测任务不写业务事件：轨迹是上一次执行的，不属于这次尝试
            "expected_event_count": 0,
            "manifest_sha256": manifest_sha256([]),
            "evaluations": evaluations,
        }
        self._complete(completion)
        summary.completed += 1
        summary.evaluations += len(evaluations)

    def _snapshot_output(self, task: dict[str, Any], snapshot: dict[str, Any]) -> Any:
        """取这次纯评测要算的输出正文。

        ``WORKER_UPLOAD_ARTIFACT=true`` 时，完成回调只交回 ``outputArtifactId``，
        正文留在对象存储里。不把正文拉回来，代码修复题就看不到 ``patch``：
        一份正确的修复会被判成"Agent 没有产出可评测的代码改动"——错得还很自信。

        拉不回来就抛出去（由 ``_run_evaluate_only`` 的异常分支按技术失败处理），
        **绝不**退化成"没有输出 → NOT_APPLICABLE"：那会把一次存储故障
        写成"这个样本不适用该算子"。
        """
        inline = snapshot.get("output")
        if inline is not None:
            return inline
        artifact_id = snapshot.get("outputArtifactId")
        if not artifact_id:
            return None
        log.info("纯评测需要回拉输出制品: attempt=%s artifact=%s",
                 task.get("attemptId"), artifact_id)
        return self.client.download_output(str(artifact_id), task.get("runId"))

    # ------------------------------------------------------------------ 评测

    def _evaluate_plan(self, task: dict[str, Any], payload: dict[str, Any], *,
                       output: Any, output_artifact_id: str | None,
                       usage: dict[str, Any], case: dict[str, Any],
                       attempt_id: str, trace: TraceEvents, trace_ref: TraceRef,
                       ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """按任务下发的方案项逐个产出结论。

        返回 ``(evaluations, judge_usage)``：结论列表直接进完成请求体，
        usage 由调用方与执行侧的 usage 合并——V3 只剩一条成本通道，
        分开报道会让两笔账对不上。

        **顺序遍历方案项而不是并行**：方案项之间可以有依赖（例如先判输出是否为空、
        再判答案是否匹配），``executionOrder`` 表达的正是这个顺序。
        算子本身很快，并行省下的时间不值得引入"顺序不确定"这个风险。
        """
        plan_items = payload.get("planItems") or []
        if not plan_items:
            # 方案是执行前冻结的；一个方案项都没有说明这个 Run 无从评测。
            # 直接报错比提交空 evaluations 后收一个 400 更容易定位
            raise EvaluationDependencyError(
                "NO_PLAN_ITEMS", "任务没有下发任何方案项，无法产出结论", retryable=False)

        evaluations: list[dict[str, Any]] = []
        judge_usage = merge_many()
        for item in plan_items:
            evaluator_info = item.get("evaluator") or {}
            key = str(evaluator_info.get("key") or "")
            evaluator = self.evaluators.get(key) or registry.get(key)
            if evaluator is None:
                # 方案里写了、Worker 没实现：这是**部署缺能力**，不是算式写错了。
                # 用独立的错误码区分开，运维才知道该"启用/升级 Worker"还是"改方案配置"。
                # 两者都不可重试——同一个 Worker 重试一百次仍然没有这个算子。
                raise EvaluationDependencyError(
                    "UNSUPPORTED_EVALUATOR",
                    f"Worker 未声明或未实现算子 {key}（方案项 {item.get('planItemId')}）",
                    retryable=False)

            data = _to_evaluation_input(task, payload, item, output=output,
                                        output_artifact_id=output_artifact_id,
                                        usage=usage, case=case, trace_ref=trace_ref,
                                        attempt_id=attempt_id)
            try:
                outcome = evaluator.evaluate(data, trace)
            except Exception as exc:  # noqa: BLE001 - 按 required 分流，见下
                # **可选项的技术失败不等于整条 Run 失败。**
                # 方案里 required=false 的含义就是"这一项不是必需的"：模型不可用、
                # 评审超时之类的问题应该表现为"这一项没出结论"，而不是把执行侧
                # 已经拿到的补丁一起丢掉（Run 判 FAILED 时 output 不会落库）。
                # 必需项仍然照旧抛出——那才是"这个结论缺了实验就不成立"。
                if item.get("required", True):
                    raise
                outcome = _optional_failure_outcome(exc, key, evaluator)
            judge_usage = merge_many(judge_usage, outcome.usage)
            evaluations.append({
                "planItemId": data.plan_item_id,
                "verdict": outcome.verdict,
                "score": outcome.score,
                "reason": outcome.reason,
                "evidence": outcome.evidence,
                "result": outcome.result,
                "generatedBy": outcome.generated_by,
            })
        return evaluations, judge_usage

    def _local_trace(self, events: list[Any]) -> TraceEvents:
        """首次执行时的轨迹：**本地刚上传的那一份**。

        为什么不回读服务端：此刻 Run 还没有封口（封口发生在 ``/complete`` 里），
        服务端没有「已封口轨迹」可以给。回读只会拿到 409 或者半份数据。
        """
        payloads = [event_payload(event) for event in events]
        return TraceEvents(payloads, len(payloads))

    def _local_trace_ref(self, accepted_ids: list[str]) -> TraceRef:
        """首次执行时的轨迹凭据：如实标成"尚未封口"。

        它只是给算子看的来源说明（``sealed=False`` 表示"这份轨迹还在本次尝试里，
        封口由 ``/complete`` 的清单摘要完成"），不是可回读的地址。
        """
        return TraceRef(sealed=False, events_url=None, event_count=len(accepted_ids),
                        manifest_sha256=manifest_sha256(accepted_ids))

    # ------------------------------------------------------------------ 协议细节

    def _heartbeat_loop(self, attempt_id: str, lease_token: str,
                        stop: threading.Event, cancelled: threading.Event) -> None:
        interval = max(0.05, self.settings.heartbeat_interval)
        while not stop.wait(interval):
            try:
                self.client.heartbeat(attempt_id, lease_token)
            except WorkerApiError as exc:
                if exc.status == 409 or exc.is_stale:
                    cancelled.set()
                    return
                log.warning("心跳失败（可重试）: %s", exc)
            except Exception as exc:  # noqa: BLE001 - 网络抖动不终止执行
                log.warning("心跳异常: %s", exc)

    def _upload_events(self, attempt_id: str, lease_token: str, events: list[Any]) -> list[str]:
        accepted: list[str] = []
        for start in range(0, len(events), 500):
            batch = events[start:start + 500]
            acks = self.client.append_events(attempt_id, lease_token,
                                             [event_payload(e) for e in batch])
            accepted.extend(ack["eventId"] for ack in acks)
        return accepted

    def _complete(self, completion: dict[str, Any]) -> None:
        attempt_id = completion["attempt_id"]
        lease_token = completion["lease_token"]
        body = {k: v for k, v in completion.items() if k not in ("attempt_id", "lease_token")}
        if body.get("output_artifact_id") is None:
            body.pop("output_artifact_id", None)
        try:
            self.client.complete(attempt_id, lease_token,
                                 task_outcome=body["task_outcome"],
                                 output=body.get("output"),
                                 usage=body.get("usage"),
                                 expected_event_count=body["expected_event_count"],
                                 manifest_sha256=body["manifest_sha256"],
                                 output_artifact_id=body.get("output_artifact_id"),
                                 evaluations=body.get("evaluations"))
        except WorkerApiError as exc:
            if exc.is_stale or not exc.retryable:
                raise
            log.warning("完成回执丢失，使用同一正文重放: %s", exc)
            self.client.complete(attempt_id, lease_token,
                                 task_outcome=body["task_outcome"],
                                 output=body.get("output"),
                                 usage=body.get("usage"),
                                 expected_event_count=body["expected_event_count"],
                                 manifest_sha256=body["manifest_sha256"],
                                 output_artifact_id=body.get("output_artifact_id"),
                                 evaluations=body.get("evaluations"))

    def _try_fail(self, task: dict[str, Any], code: str, message: str, *, retryable: bool) -> None:
        try:
            result = self.client.fail(task["attemptId"], task["leaseToken"], error_code=code,
                                      error_message=message[:1024], retryable_hint=retryable)
        except WorkerApiError as exc:
            if exc.is_stale:
                log.warning("失败回执已过期（Attempt 被回收）: %s", task["attemptId"])
                return
            raise
        self._schedule_delayed_retry(task, result)

    def _schedule_delayed_retry(self, task: dict[str, Any], result: dict[str, Any]) -> None:
        """按后端回执把重试投进对应的 TTL 等待队列。

        后端在同一个事务里已经写了 ``retry_not_before``——那是权威时间点。
        这里投的消息只是**提前叫醒**，所以：

        * 投递失败只记日志（见 :mod:`app.retry_publisher` 的说明），
          否则"加速器坏了"会被误升级成"任务做不了"；
        * 后端说重试却**没给投递键**时留一条警告——正确性不受影响
          （巡逻会补投），但这说明两侧契约漂移了，必须有人看到。
        """
        if not result.get("retryScheduled"):
            return
        routing_key = result.get("retryRoutingKey")
        if not routing_key:
            log.warning("后端安排了重试但未给出投递键（attempt=%s），"
                        "只能等巡逻补投，请检查两侧契约是否漂移", task.get("attemptId"))
            return
        tier = int(result.get("retryTier") or 0)
        self.retry_publisher.publish(str(task.get("runId") or ""), str(routing_key), tier)


def _to_evaluation_input(task: dict[str, Any], payload: dict[str, Any],
                         item: dict[str, Any], *, output: Any,
                         output_artifact_id: str | None, usage: dict[str, Any],
                         case: dict[str, Any], trace_ref: TraceRef,
                         attempt_id: str) -> EvaluationInput:
    """把「任务 + 方案项」拼成算子输入。

    ``accepted_attempt_id`` 在首次执行路径上就是当前这次尝试——它即将被封口；
    在纯评测路径上是当初成功的那次尝试（离线 Run 没有尝试，为 ``None``）。

    ``trace_ref`` 如实描述"轨迹从哪来"：首次执行时还没有封口（``sealed=False``，
    没有可读的 eventsUrl），纯评测时指向已封口轨迹。把这两种情况写成同一个形状
    会让算子误以为轨迹随时可以回读。
    """
    snapshot = payload.get("runSnapshot") or {}
    return EvaluationInput(
        plan_item_id=str(item.get("planItemId") or ""),
        eval_round=int(payload.get("evalRound") or 1),
        execution_order=int(item.get("executionOrder") or 0),
        required=bool(item.get("required")),
        run_id=str(task.get("runId") or snapshot.get("runId") or ""),
        mode=str(snapshot.get("mode") or "ONLINE"),
        task_outcome=str(snapshot.get("taskOutcome") or "SUCCESS"),
        accepted_attempt_id=snapshot.get("acceptedAttemptId") or attempt_id,
        output=output,
        output_artifact_id=output_artifact_id,
        usage=usage,
        case=case,
        trace=trace_ref,
        evaluator=item.get("evaluator") or {},
        config=item.get("config") or {},
    )


def _optional_failure_outcome(exc: Exception, key: str,
                              evaluator: Evaluator) -> EvaluationOutcome:
    """可选项的技术失败 → 一条 INDETERMINATE 结论。

    为什么不直接记 NOT_APPLICABLE：两者含义不同。NOT_APPLICABLE 是"这一项不适用于
    这个样本"（例如纯问答样本没有补丁），而这里是"本该有结论，但没算出来"。
    写成 NOT_APPLICABLE 会让人以为样本不需要评审，写成 PASS 更糟。
    INDETERMINATE + ``result.errorCode`` 才能如实表达"缺一条结论，原因是这个"。

    ``generatedBy`` 必须跟着算子的类型走：后端按 ``evaluator_type`` 校验
    （LLM_JUDGE→LLM，TEST→TEST，其余→RULE），这里照抄算子自己的声明，
    而不是按异常类型猜。
    """
    code = str(getattr(exc, "error_code", "") or type(exc).__name__)
    message = str(getattr(exc, "message", "") or exc)[:600]
    return EvaluationOutcome(
        verdict="INDETERMINATE", score=None,
        reason=f"可选项 {key} 未出结论（{code}）：{message}",
        evidence=[],
        result={"evaluatorKey": key, "errorCode": code, "errorMessage": message,
                "optional": True},
        generated_by=getattr(evaluator, "generated_by", "RULE"),
    )


def _parse_instant(value: str | None) -> datetime:
    if not value:
        from datetime import timezone

        return datetime.now(tz=timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
