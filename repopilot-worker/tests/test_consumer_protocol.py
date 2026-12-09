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
from app.consumer import (
    ConsumeSummary,
    ConsumerError,
    RabbitConsumer,
    decode_envelope,
    resolve_target,
    validate_envelope,
)


def make_settings(**overrides: Any) -> Settings:
    base = {
        "rabbitmq_host": "127.0.0.1",
        "rabbitmq_port": 5672,
        "rabbitmq_user": "repopilot",
        "rabbitmq_password": "secret",
        "rabbitmq_queue": "repopilot.tasks",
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


# ------------------------------------------------- 不再有 Inbox 往返（V2 Step 1）
#
# 这一组的前身是 4 条"Inbox 登记"用例：登记在 claim 之前、重复仍唤醒、
# 登记失败可重试、异载荷进死信。V2 把 Inbox 整条路径去掉了，去重改由
# claim-one 的条件更新承担（第二次抢占影响 0 行 → 409，副作用不会发生第二次）。
# 因此这里换成效用相同、但断言对象正确的用例：**消费回调不再访问后端**。


def test_wakeup_path_makes_no_backend_call():
    """消费回调全程不访问后端：没有 Inbox 登记这一步。

    **为什么这值得一条测试**：Inbox 登记是每条消息一次 HTTP 往返，
    而且发生在 claim 之前——后端抖一下，这条唤醒就变成"待重试"，
    而任务其实还在数据库里好好等着。删掉它是 V2 的性能收益之一，
    但"少了一次往返"不会让任何功能失败，只能靠断言把它钉住。
    """
    calls: list[tuple[str, str]] = []
    consumer = RabbitConsumer(make_settings(), lambda kind, tid: calls.append((kind, tid)))
    channel = FakeChannel()

    summary = handle(consumer, valid_envelope(), channel)

    # 消费者身上不该再有 register 这个能力（有的话说明路径又被接回去了）
    assert not hasattr(consumer, "register"), \
        "消费者不该再有 Inbox 登记回调，去重已由 claim-one 承担"
    assert calls == [("RUN", "01M5BZZZZZZZZZZZZZZZZZZZZZ")], \
        f"应直接把 (kind, id) 交给执行线程: {calls}"
    assert channel.acked == [7]
    assert summary.duplicates == 0, "V2 起消费侧没有 Inbox 去重计数"


def test_duplicate_delivery_is_not_deduplicated_on_consumer_side():
    """同一条消息投递两次：两次都唤醒、都 ACK，消费侧不负责去重。

    去重位置后移到 claim-one 是有意的：消费侧去重需要一条外部记录
    （Inbox 表）才能跨进程生效，而 claim 的条件更新天然跨进程、
    且和"谁真正执行"是同一件事——把去重放在副作用入口比放在消息入口更可靠。
    """
    calls: list[tuple[str, str]] = []
    consumer = RabbitConsumer(make_settings(), lambda kind, tid: calls.append((kind, tid)))

    first = handle(consumer, valid_envelope(), FakeChannel())
    second = handle(consumer, valid_envelope(), FakeChannel())

    assert len(calls) == 2, "两条投递都应交给执行线程，由 claim 决定谁真的执行"
    assert first.duplicates == 0 and second.duplicates == 0
    assert first.dead_lettered == 0 and second.dead_lettered == 0


def test_malformed_envelope_still_poisons_without_inbox_validation():
    """去掉 Inbox 之后，契约校验仍必须发生在本地。

    Inbox 顺带承担了"后端再校验一遍信封"的职责。删掉它时最容易丢的就是这件事：
    如果本地也放松校验，一条畸形消息会被静默 ACK，排障时连现场都没有。
    """
    consumer = RabbitConsumer(make_settings(), lambda *_: None)
    channel = FakeChannel()

    summary = handle(consumer, b'{"eventType":"run.ready"}', channel)  # 缺 eventId 等必填字段

    assert channel.rejected == [(7, False)], "畸形信封必须进死信，不能静默 ACK"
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
        ("正常消息", valid_envelope(), lambda *_: None),
        ("契约错误", b"not json", lambda *_: None),
        ("唤醒失败", valid_envelope(),
         lambda *_: (_ for _ in ()).throw(RuntimeError("后端不可用"))),
        ("背压（本地队列满）", valid_envelope(), lambda *_: False),
    ]
    for label, body, on_wakeup in cases:
        consumer = RabbitConsumer(make_settings(), on_wakeup)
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


class FakeConnection:
    """``add_callback_threadsafe`` 的替身。

    pika 的真实语义是"把回调排进消费线程的 ``process_data_events``"，
    所以这里默认立即执行（等价于"消费线程马上跑到它"），
    也可以用 ``drain_immediately=False`` 验证"调度了但还没执行"的中间态。
    """

    def __init__(self, *, drain_immediately: bool = True) -> None:
        self.callbacks: list[Any] = []
        self._drain = drain_immediately

    def add_callback_threadsafe(self, callback: Any) -> None:
        self.callbacks.append(callback)
        if self._drain:
            callback()


def test_backpressure_held_message_is_released_when_capacity_frees():
    """背压扣下的消息必须在本地队列腾空后重新交接。

    死锁场景（实测卡过一次）：本地队列满 → 不 ACK → 那条消息占死 prefetch=1 的
    唯一窗口 → 队列腾空但没人重交 → broker 不重投（它在等 ACK）→ Worker 永远
    "活着但不干活"：几百条 ready、一条 unacked、日志一行不输出。
    """
    state = {"full": True}
    accepted: list[tuple[str, str]] = []

    def on_wakeup(kind: str, task_id: str) -> bool:
        if state["full"]:
            return False
        accepted.append((kind, task_id))
        return True

    consumer = RabbitConsumer(make_settings(), on_wakeup)
    consumer._connection = FakeConnection()
    channel = FakeChannel()

    handle(consumer, valid_envelope(), channel)
    assert channel.acked == [], "队列满时不能 ACK"

    state["full"] = False
    assert consumer.release_held() is True, "有扣下的消息时应报告已重新调度"
    assert accepted == [("RUN", "01M5BZZZZZZZZZZZZZZZZZZZZZ")]
    assert channel.acked == [7], "重交成功后必须补 ACK，否则窗口永远被占着"
    assert consumer._held is None


def test_backpressure_held_message_stays_unacked_while_still_full():
    """又满了就继续扣着——既不能 ACK（没槽位），也不能 nack（会立刻重投打转）。"""
    consumer = RabbitConsumer(make_settings(), lambda *_: False)
    consumer._connection = FakeConnection()
    channel = FakeChannel()

    handle(consumer, valid_envelope(), channel)
    consumer.release_held()

    assert channel.acked == []
    assert consumer._held is not None, "扣下的消息丢了就再也没人处理它了"


def test_release_held_without_held_message_is_a_noop():
    """没有背压时不做事，也不因未连接而报错（执行线程每批都会问一次）。"""
    consumer = RabbitConsumer(make_settings(), lambda *_: True)

    assert consumer.release_held() is False
    consumer._held = (1, FakeChannel(), "RUN", "01M5BZZZZZZZZZZZZZZZZZZZZZ")
    assert consumer.release_held() is False, "没有连接时不能假装重交成功"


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
    assert seen == [(None, None)], \
        "V3 起 evaluation.ready 已退役：不再点名评测任务，退化为扫库兜底"

    # 这条断言不是"删掉的断言"，而是新模型下的正确结局：
    # 一题一任务之后评测没有独立的唤醒链，硬把它解释成 ("EVALUATION", jobId)
    # 会让 Worker 去抢一个不存在的 jobId，每次都 404，日志里全是噪声
    assert resolve_target(decode_envelope(valid_envelope(
        eventType="run.finished", payload={"runId": "01M5RUN000000000000000000"}))) \
        == ("RUN", "01M5RUN000000000000000000"), "run.finished 仍指向同一个 Run"

    # 不点名任务的事件退回扫库兜底：两个参数都是 None
    seen.clear()
    handle(consumer, valid_envelope(eventType="experiment.finished",
                                    payload={"experimentId": "01M5EXP"}), FakeChannel())
    assert seen == [(None, None)], \
        "experiment.finished 不点名任务，应退化为一次扫库兜底而不是报错"
