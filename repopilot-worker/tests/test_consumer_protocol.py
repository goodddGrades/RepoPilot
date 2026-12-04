"""RabbitMQ 消费者的**协议决策**（不需要真实broker）。

测的是"给定一条消息体，决定成 ack / 重投 / 死信、以及是否触发领取"，
与网络细节分开。真实 broker 的行为由 test_consumer_rabbit.py 覆盖。

单独拆一个文件的原因：这一类**永远**可以跑（无外部依赖），
而真实 broker 那类必须在有 RabbitMQ 时才跑。混在一起会让"没有 broker"
这件事把协议逻辑的覆盖也一起带走。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.config import Settings
from app.consumer import (ConsumeSummary, ConsumerError, RabbitConsumer, decode_envelope,
                          validate_envelope)


def make_settings(**overrides: Any) -> Settings:
    base = {
        "rabbitmq_host": "127.0.0.1",
        "rabbitmq_port": 5672,
        "rabbitmq_user": "repopilot",
        "rabbitmq_password": "secret",
        "rabbitmq_queue": "repopilot.run.ready",
    }
    base.update(overrides)
    return Settings(**base)


def valid_envelope(**overrides: Any) -> bytes:
    envelope = {
        "schemaVersion": 1,
        "eventId": "01M5BZZZZZZZZZZZZZZZZZZZZZ",
        "eventType": "run.ready",
        "aggregateId": "01M5BZZZZZZZZZZZZZZZZZZZZZ",
        "aggregateType": "RUN",
        "occurredAt": "2026-10-20T02:00:00Z",
        "correlationId": "01M5BZZZZZZZZZZZZZZZZZZZZZ",
        "payload": {"runId": "01M5BZZZZZZZZZZZZZZZZZZZZZ"},
    }
    envelope.update(overrides)
    return json.dumps(envelope).encode()


class FakeChannel:
    """记录 ack / nack / reject / publish 调用的假 channel。

    <b>签名必须与 pika 的Channel 一致</b>：{@code basic_nack} 是<b>三个</b>参数
    {@code (delivery_tag, multiple, requeue)}，{@code basic_reject} 是两个
    {@code (delivery_tag, requeue)}。第一版把 basic_nack 写成两参数，
    于是"允许 requeue"那条路径调用时抛 TypeError、被 except 吞掉、
    测试断言失败——看起来像产品缺陷，其实是替身签名写错了。

    这也说明<b>替身与真实库签名不一致时，它验证不了真实路径</b>：
    requeue 分支在真实 broker 上从未被这个替身覆盖过。
    真实 broker 的对应验证在 test_consumer_rabbit.py。

    {@code publish_error} 用来模拟"重试发布失败"：真实场景下 confirm 模式下
    不可路由会抛 {@code UnroutableError}，NACK 会抛 {@code NackError}。
    替身必须能复现这个失败，否则"发布失败退回死信"这条路径无法被覆盖。
    """

    def __init__(self, publish_error: Exception | None = None) -> None:
        self.acked: list[int] = []
        self.nacked: list[tuple[int, bool]] = []
        self.rejected: list[tuple[int, bool]] = []
        self.published: list[tuple[str, str, bytes, dict[str, Any]]] = []
        self.publish_error = publish_error

    def basic_ack(self, tag: int) -> None:
        self.acked.append(tag)

    def basic_nack(self, tag: int, multiple: bool, requeue: bool) -> None:
        self.nacked.append((tag, requeue))

    def basic_reject(self, tag: int, requeue: bool) -> None:
        self.rejected.append((tag, requeue))

    def basic_publish(self, exchange: str, routing_key: str, *, body: bytes,
                      properties: Any = None, mandatory: bool = False) -> None:
        if self.publish_error is not None:
            raise self.publish_error
        headers = dict(getattr(properties, "headers", None) or {})
        self.published.append((exchange, routing_key, body, headers))


class FakeProperties:
    """带headers 的消息属性替身（重试档位从properties.headers 读）。"""

    def __init__(self, headers: dict[str, Any] | None = None, routing_key: str = "run.ready") -> None:
        self.headers = headers or {}
        self.routing_key = routing_key
        self.content_type = "application/json"
        self.message_id = "msg-1"
        self.correlation_id = None


class FakeMethod:
    def __init__(self, tag: int = 7) -> None:
        self.delivery_tag = tag


def handle(consumer: RabbitConsumer, body: bytes, channel: FakeChannel,
           properties: FakeProperties | None = None) -> Any:
    from app.consumer import ConsumeSummary

    summary = ConsumeSummary(delivered=1)
    consumer._handle(channel, FakeMethod(), properties, body, summary)
    return summary


# ----------------------------------------------------------------- 解码


def test_decode_rejects_non_json_as_non_retryable():
    # 同一段字节重投一万次也不会变合法 ⇒ 必须判为不可重试，
    # 否则它会在队列里空转到死为止
    with pytest.raises(ConsumerError) as exc:
        decode_envelope(b"not json")
    assert exc.value.retryable is False


def test_decode_rejects_non_object_json():
    with pytest.raises(ConsumerError) as exc:
        decode_envelope(b"[1,2,3]")
    assert exc.value.retryable is False


def test_decode_accepts_valid_envelope():
    envelope = decode_envelope(valid_envelope())
    assert envelope["eventType"] == "run.ready"


# ----------------------------------------------------------------- 校验


def test_validate_requires_core_fields():
    with pytest.raises(ConsumerError) as exc:
        validate_envelope({"schemaVersion": 1, "eventType": "run.ready"})
    assert "eventId" in str(exc.value)
    assert "aggregateId" in str(exc.value)


def test_validate_rejects_unknown_schema_version_as_non_retryable():
    # 部署问题：重投当前进程也不会变好，只能靠升级 Worker
    with pytest.raises(ConsumerError) as exc:
        validate_envelope(json.loads(valid_envelope(schemaVersion=99)))
    assert exc.value.retryable is False
    assert "99" in str(exc.value)


def test_validate_accepts_v1():
    validate_envelope(json.loads(valid_envelope()))


# ----------------------------------------------------------------- 处理决策


def test_valid_message_is_acked_and_triggers_wakeup():
    calls: list[int] = []
    consumer = RabbitConsumer(make_settings(), lambda *_: calls.append(1))
    channel = FakeChannel()

    summary = handle(consumer, valid_envelope(), channel)

    assert channel.acked == [7]
    assert channel.rejected == []
    assert summary.acked == 1
    assert summary.wakeups == 1
    # 关键不变式：消息本身不携带执行能力，必须经 claim 才能干活
    assert len(calls) == 1


def test_malformed_message_goes_to_dead_letter_not_requeue():
    consumer = RabbitConsumer(make_settings(), lambda *_: None)
    channel = FakeChannel()

    summary = handle(consumer, b"garbage", channel)

    assert channel.acked == []
    assert channel.nacked == []
    assert channel.rejected == [(7, False)]
    assert summary.dead_lettered == 1
    assert summary.acked == 0


def test_duplicate_delivery_is_idempotent_via_claim():
    """同一条消息投两次：两次都 ACK，但只有真正领到任务的那次才有业务效果。

    这里无法验证"不重复执行"——那取决于后端 claim 的竞争语义。
    本测试锁定的是**消费者不会因为重复投递而报错进死信**，
    否则重复投递会把队列塞满死信。
    """
    consumer = RabbitConsumer(make_settings(), lambda *_: None)
    for _ in range(3):
        channel = FakeChannel()
        summary = handle(consumer, valid_envelope(), channel)
        assert channel.acked == [7]
        assert summary.acked == 1
        assert summary.dead_lettered == 0


def test_wakeup_failure_is_acked_and_deferred_to_database():
    """唤醒失败（后端不可用）必须 ACK 掉消息，并把退避交给数据库。

    V2 的核心决定：**消息只是唤醒信号，任务的重试权威在数据库**。
    因此这里不再"发布到重试交换机等 TTL"，而是直接 ACK：

    * ``basic_nack(requeue=True)`` 会把消息立刻放回队首，后端持续不可用时
      形成"取出→失败→立刻取回"的热循环，一条消息能占住整个消费者；
    * ``basic_reject(requeue=False)`` 会把一次短暂抖动变成需要人工介入的死信；
    * ACK 才是符合语义的选择：``evaluation_runs.next_retry_at`` /
      ``evaluation_jobs.next_retry_at`` 已经记录了退避，
      ``WorkService.maintain()`` 会在到点时重新发 ``*_ready``。

    代价必须可见：ACK 掉的失败计入 ``deferred``（``acked`` 的子集）并写进
    ``errors``。否则"后端不可用导致唤醒全丢"会伪装成一切正常。
    """
    def boom(*_: object) -> dict[str, int]:
        raise RuntimeError("后端暂时不可用")

    consumer = RabbitConsumer(make_settings(), boom)
    channel = FakeChannel()

    summary = handle(consumer, valid_envelope(), channel)

    assert channel.acked == [7], "唤醒丢失是可接受的，但消息必须离开队列"
    assert summary.acked == 1
    assert summary.deferred == 1, "失败但已 ACK 的条数必须单列，否则这次丢失不可见"
    assert summary.dead_lettered == 0
    # 绝不能 requeue：那是热循环的根源
    assert channel.nacked == [], "requeue=true 会形成取出→失败→立刻取回的热循环"
    # 也绝不能进死信：一次后端抖动不该产生需要人工处理的死信
    assert channel.rejected == []
    # V1 的自我重发路径已删除：消费者不再向任何交换机发布消息
    assert channel.published == [], "V2 消费者只 ACK/reject，不发布任何消息"
    assert any("后端暂时不可用" in e for e in summary.errors), \
        "失败原因必须留在 errors 里，否则排障时无从下手"










def test_consumer_does_not_log_payload():
    """死信日志不得输出完整载荷：信封里可能有业务数据。"""
    consumer = RabbitConsumer(make_settings(), lambda *_: None)
    channel = FakeChannel()
    secret = "s3cr3t-business-payload"
    summary = handle(consumer, json.dumps({"payload": secret}).encode(), channel)
    # 错误信息里只该有"缺少哪些字段"，不该有载荷内容
    for message in summary.errors:
        assert secret not in message


# ----------------------------------------------------------------- Inbox 登记


def test_event_is_registered_in_inbox_before_wakeup():
    """Inbox 登记必须在 claim **之前**，且顺序不可颠倒。

    颠倒的后果：claim 已经把任务领走并开始执行，之后登记失败 →
    消息被当作失败重投 → 再次 claim → 又一次执行。
    去重登记若在副作用之后，就再也拦不住重复副作用了。
    """
    order: list[str] = []

    def register(envelope: dict[str, Any]) -> str:
        order.append("register")
        return "ACCEPTED"

    def wakeup(*_: object) -> None:
        order.append("wakeup")

    consumer = RabbitConsumer(make_settings(), wakeup, register=register)
    channel = FakeChannel()

    summary = handle(consumer, valid_envelope(), channel)

    assert order == ["register", "wakeup"], f"顺序错误：{order}"
    assert summary.duplicates == 0


def test_inbox_duplicate_still_triggers_wakeup():
    """Inbox 命中重复时**仍然**触发一次唤醒，并计入 duplicates。

    不触发是错的：重复可能来自"上一轮 ACK 前崩溃"，
    那次唤醒其实从未真正生效。claim 是幂等的、最坏返回空，
    多唤醒一次的代价是零，漏唤醒的代价是任务挂到下一个轮询周期。
    """
    calls: list[int] = []

    consumer = RabbitConsumer(make_settings(),
                              lambda *_: calls.append(1),
                              register=lambda envelope: "DUPLICATE")
    channel = FakeChannel()

    summary = handle(consumer, valid_envelope(), channel)

    assert len(calls) == 1, "重复投递也必须尝试唤醒"
    assert summary.duplicates == 1
    assert channel.acked == [7], "重复是正常现象，不该进死信"
    assert summary.dead_lettered == 0


def test_inbox_registration_failure_is_retryable():
    """Inbox 登记失败（后端不可用）不能静默继续，也不能进死信。

    不能静默继续是因为那等于绕过 Inbox：消息被 ACK、Inbox 里没有记录，
    而"重放不产生重复副作用"这个保证正是靠 Inbox 建立的。

    但也不能进死信：后端一次抖动就把唤醒变成"需要人工介入"，
    会让 DLQ 迅速被无意义的消息填满。V2 的选择是 ACK + ``deferred``，
    由数据库的 ``next_retry_at`` 与 ``WorkService.maintain()`` 兜底。
    """
    def register(envelope: dict[str, Any]) -> str:
        raise RuntimeError("后端 503")

    consumer = RabbitConsumer(make_settings(), lambda *_: None, register=register)
    channel = FakeChannel()

    summary = handle(consumer, valid_envelope(), channel)

    # 关键：登记失败时**不能**继续 claim——那会造成未登记就产生副作用
    assert summary.wakeups == 0
    assert summary.deferred == 1, "登记失败属于可重试失败，必须计入 deferred"
    assert summary.dead_lettered == 0, "后端抖动不该产生死信"
    assert channel.acked == [7]
    assert channel.rejected == []
    assert channel.published == [], "V2 消费者不自己重投"


def test_inbox_payload_conflict_goes_to_dead_letter():
    """同eventId 异载荷（数据损坏）不可重试，必须进死信。

    重投当前进程不会让载荷变回原样；而静默 ACK 等于把数据损坏藏起来。
    """
    def register(envelope: dict[str, Any]) -> str:
        raise ConsumerError("同 eventId 出现不同载荷", retryable=False)

    consumer = RabbitConsumer(make_settings(), lambda *_: None, register=register)
    channel = FakeChannel()

    summary = handle(consumer, valid_envelope(), channel)

    assert channel.rejected == [(7, False)]
    assert summary.dead_lettered == 1
    assert summary.wakeups == 0


# ----------------------------------------------------------------- 常量一致性


def test_topology_constants_match_java_side():
    """与 Java 侧 RabbitTopology 的常量必须逐一一致。

    Worker 是独立进程，不能引用 Java 的类，两侧只能靠约定保持一致。
    一旦分叉，后果是**静默**的：消息发到不存在的交换机，
    或 routing key 匹配不到 binding，消息消失且日志正常。

    **V2 起只剩两个交换机常量**：重试交换机、再发布交换机与 3 个等待队列
    全部退役（退避改由数据库 ``next_retry_at`` 表达）。
    这里同时做反向断言——那些名字**不该**再出现在 Worker 侧，
    否则会让人以为还有一条实际不存在的退避链路。
    """
    import app.consumer as consumer_module
    from app.consumer import DLX_EXCHANGE, EVENTS_EXCHANGE

    assert EVENTS_EXCHANGE == "repopilot.events"
    assert DLX_EXCHANGE == "repopilot.events.dlx"

    for retired in ("RETRY_EXCHANGE", "REPUBLISH_EXCHANGE", "REPUBLISH_QUEUE",
                    "RETRY_TIER_COUNT", "RETRY_KEY_PREFIX", "RK_REPUBLISH",
                    "HEADER_RETRY_TIER", "HEADER_ORIGINAL_ROUTING_KEY",
                    "retry_routing_key", "is_valid_retry_tier"):
        assert not hasattr(consumer_module, retired), \
            f"{retired} 属于已退役的 V1 重试拓扑，不该再存在"


# ----------------------------------------------------------------- 再发布阶段








# ----------------------------------------------------------------- 消费统计上报（TASK-013-E）


def test_consumer_reports_incremental_stats_to_backend():
    """消费结果必须**增量**上报：后端累加，传累计值会让计数在重启后倒退。"""
    reported: list[dict[str, int]] = []

    consumer = RabbitConsumer(make_settings(), lambda *_: None,
                               report_stats=reported.append)
    channel = FakeChannel()

    # 第一条：正常处理
    consumer._on_message(channel, FakeMethod(), FakeProperties(), valid_envelope())
    # 第二条：正常处理
    consumer._on_message(channel, FakeMethod(), FakeProperties(), valid_envelope())

    assert len(reported) == 2, "每处理一条应上报一次增量"
    assert reported[0]["acked"] == 1
    assert reported[1]["acked"] == 1
    # 关键：第二次上报的仍然是 1（增量），不是 2（累计）
    assert reported[1]["acked"] == 1, "上报的必须是增量而不是累计值"


def test_consumer_stats_failure_does_not_break_consumption():
    """统计上报失败**不能**影响消费。

    观测手段坏了不该让业务跟着坏——否则一次监控抖动
    就变成了消息处理的批量失败。
    """
    def broken_report(_delta: dict[str, int]) -> None:
        raise RuntimeError("后端不可用")

    consumer = RabbitConsumer(make_settings(), lambda *_: None,
                               report_stats=broken_report)
    channel = FakeChannel()

    consumer._on_message(channel, FakeMethod(), FakeProperties(), valid_envelope())

    # 消息仍然被 ACK 了：业务路径没有被统计上报带崩
    assert channel.acked == [7]


def test_consumer_keeps_totals_across_rounds():
    """累计值跨轮次保留：lastSummary 只描述最近一轮，多轮之间无法对账。"""
    consumer = RabbitConsumer(make_settings(), lambda *_: None,
                               report_stats=lambda _d: None)
    channel = FakeChannel()

    consumer._on_message(channel, FakeMethod(), FakeProperties(), valid_envelope())
    consumer._on_message(channel, FakeMethod(), FakeProperties(), valid_envelope())

    status = consumer.status()
    assert status["totals"]["acked"] == 2
    assert status["totals"]["delivered"] == 2


def test_consumer_stats_reports_dead_letter_and_deferred_separately():
    """进死信与"失败但已 ACK"是两种不同的结局，必须能分别计数。

    合在一起就看不出"是契约错误需要人工介入"还是"后端抖动、任务会自愈"，
    而这两种的处置完全不同：前者要去 DLQ 捞消息，后者什么都不用做。
    """
    reported: list[dict[str, int]] = []
    consumer = RabbitConsumer(make_settings(), lambda *_: None,
                               report_stats=reported.append)

    # 契约错误 → 不可重试 → 直接进死信
    channel = FakeChannel()
    consumer._on_message(channel, FakeMethod(), FakeProperties(), b"not json")
    assert reported[-1]["deadLettered"] == 1
    assert reported[-1]["deferred"] == 0

    # 唤醒失败 → 可重试 → ACK 掉，退避交给数据库
    failing = RabbitConsumer(make_settings(),
                              lambda *_: (_ for _ in ()).throw(RuntimeError("后端不可用")),
                              report_stats=reported.append)
    channel2 = FakeChannel()
    failing._on_message(channel2, FakeMethod(), FakeProperties(), valid_envelope())
    assert reported[-1]["deferred"] == 1
    assert reported[-1]["deadLettered"] == 0
    assert reported[-1]["acked"] == 1


def test_summary_invariant_holds_for_every_outcome():
    """``delivered == acked + dead_lettered + reject_failed + held`` 对每种结局都成立。

    这个等式是运维对账的基础：少计任何一项，"已处理"就对不上"投递了几条"，
    看起来像还有消息卡在队列里。``deferred`` 是 ``acked`` 的子集，
**不参与**等式——它只是把"ACK 了但没干活"这件事单列出来。

    ``held`` 参与等式：背压时消息被故意留在 unacked，那是**另一种**结局，
    不是"ACK 的变体"。
    """
    cases = [
        ("正常消息", valid_envelope(), lambda *_: None, None),
        ("契约错误", b"not json", lambda *_: None, None),
        ("唤醒失败", valid_envelope(),
         lambda *_: (_ for _ in ()).throw(RuntimeError("后端不可用")), None),
        ("Inbox 登记失败", valid_envelope(), lambda *_: None,
         lambda envelope: (_ for _ in ()).throw(RuntimeError("后端 503"))),
        ("背压（本地队列满）", valid_envelope(), lambda *_: False, None),
    ]
    for label, body, on_wakeup, register in cases:
        consumer = RabbitConsumer(make_settings(), on_wakeup, register=register)
        channel = FakeChannel()
        summary = handle(consumer, body, channel)
        assert (summary.delivered
                == summary.acked + summary.dead_lettered
                + summary.reject_failed + summary.held), \
            f"{label}: 计数不变量被破坏 -> {summary.as_dict()}"
        assert summary.deferred <= summary.acked, \
            f"{label}: deferred 必须是 acked 的子集"


def test_backpressure_does_not_ack_so_broker_stops_delivering():
    """本地队列满时**不能 ACK**：ack 了就等于承诺"我接住了"。

    这是 V2 Step 1 "先拿本地槽位再 ACK"的落地点。反过来做（照单全收再在内存里堆）
    的问题是：内存里排队的任务没有租约，进程一崩，那些"答应了却没做"的活
    只剩消息这一个副本；而先 claim 再排队会让任务带着租约干等到过期。
    """
    consumer = RabbitConsumer(make_settings(), lambda *_: False)
    channel = FakeChannel()

    summary = handle(consumer, valid_envelope(), channel)

    assert channel.acked == [], "队列满却 ACK = 接下了一个不会执行的唤醒"
    assert channel.rejected == [], "不该进死信：消息本身没有任何问题"
    assert channel.nacked == [], "requeue 会让 broker 立刻重投，白白打转"
    assert summary.held == 1
    assert summary.acked == 0
    assert any("背压" in e for e in summary.errors), "背压必须留痕，否则看起来像卡住了"


def test_message_names_the_task_it_wants_executed():
    """消息里的 ``(kind, id)`` 必须被解出来传给执行线程。

    V2 的执行线程按 ID 去 ``/work/claim-one`` 点名抢占，
    不再"唤醒一次就全表扫一遍"。解不出 ID 的话会退回扫库兜底——
    功能仍然正确，但退化成 V1 的行为，收益全丢。
    """
    seen: list[tuple[str | None, str | None]] = []
    consumer = RabbitConsumer(make_settings(), lambda k, i: seen.append((k, i)))

    handle(consumer, valid_envelope(), FakeChannel())
    assert seen == [("RUN", "01M5BZZZZZZZZZZZZZZZZZZZZZ")], "run.ready 应解出 RUN + runId"

    seen.clear()
    handle(consumer, valid_envelope(eventType="evaluation.ready",
                                    payload={"jobId": "01M5JOB000000000000000000"}), FakeChannel())
    assert seen == [("EVALUATION", "01M5JOB000000000000000000")], \
        "evaluation.ready 应解出 EVALUATION + jobId（不是 runId）"

    # 不点名任务的事件退回扫库兜底：两个参数都是 None
    seen.clear()
    handle(consumer, valid_envelope(eventType="experiment.finished",
                                    payload={"experimentId": "01M5EXP"}), FakeChannel())
    assert seen == [(None, None)], \
        "experiment.finished 不点名任务，应退化为一次扫库兜底而不是报错"
