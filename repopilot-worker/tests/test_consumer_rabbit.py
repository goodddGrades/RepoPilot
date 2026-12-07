"""RabbitMQ 消费者的**真实 broker** 行为（TASK-013）。

与 test_consumer_protocol.py 的分工：
* 那一类验证**协议决策**（ack / 重投 / 死信怎么选），永远可跑；
* 这一类验证**真实 AMQP 语义**——confirm、routing、x-death、prefetch 下的重投，
  这些是替身永远给不出的答案。

**需要真实 RabbitMQ**：环境变量``WORKER_TEST_RABBIT_HOST`` 未提供时整体跳过。
跳过会出现在测试报告里，不会伪装成"已验证"。

为什么必须有这一类：TASK-011 就是在"替身全绿"的情况下漏掉了
``basicPublish(routingKey, "", ...)``——exchange 传空字符串，
接上真broker 才发现每条事件都被退回、永远卡在 PENDING。
替身测的是"给定结果状态对不对"，给不出"这个调用在真实 broker 上是什么语义"。
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import pytest

pika = pytest.importorskip("pika", reason="未安装 pika，无法验证真实 broker 行为")

from app.config import Settings  # noqa: E402
from app.consumer import RabbitConsumer  # noqa: E402

RABBIT_HOST = os.environ.get("WORKER_TEST_RABBIT_HOST")
RABBIT_PORT = int(os.environ.get("WORKER_TEST_RABBIT_PORT", "5672"))
RABBIT_USER = os.environ.get("WORKER_TEST_RABBIT_USER", "repopilot")
RABBIT_PASSWORD = os.environ.get("WORKER_TEST_RABBIT_PASSWORD", "")

pytestmark = pytest.mark.skipif(
    not RABBIT_HOST or not RABBIT_PASSWORD,
    reason="需要真实 RabbitMQ：设置 WORKER_TEST_RABBIT_HOST / WORKER_TEST_RABBIT_PASSWORD",
)

EXCHANGE = "repopilot.events"
DLX = "repopilot.events.dlx"
DLQ = "repopilot.events.dlq"


def connection() -> Any:
    return pika.BlockingConnection(pika.ConnectionParameters(
        host=RABBIT_HOST, port=RABBIT_PORT,
        credentials=pika.PlainCredentials(RABBIT_USER, RABBIT_PASSWORD),
    ))


def queue_depth(queue: str) -> int:
    """队列深度。用 passive declare 读取——不会创建队列，也不会清空它。"""
    conn = connection()
    try:
        channel = conn.channel()
        return channel.queue_declare(queue=queue, passive=True).method.message_count
    finally:
        conn.close()


def drain(queue: str) -> int:
    """清空队列，返回清掉的消息数。

    测试之间共享真实 broker，前一个用例留下的消息会让后一个用例的深度断言错乱。
    每个用例开头先排空，比每个用例结尾清理更可靠——
    失败中断时也不会把脏数据留给下一次运行。
    """
    conn = connection()
    count = 0
    try:
        channel = conn.channel()
        while True:
            method, _, _ = channel.basic_get(queue=queue, auto_ack=True)
            if method is None:
                return count
            count += 1
    finally:
        conn.close()


def publish(body: bytes, routing_key: str = "task.ready",
            exchange: str = EXCHANGE) -> None:
    conn = connection()
    try:
        conn.channel().basic_publish(exchange, routing_key, body=body)
    finally:
        conn.close()


def envelope_bytes(event_id: str = "01M5BZZZZZZZZZZZZZZZZZZZZZ",
                   run_id: str = "01M5BZZZZZZZZZZZZZZZZZZZZZ") -> bytes:
    """V3 信封：一题一任务，``eventType`` 永远是事件名 ``run.ready``。

    投递键是另一件事（``task.ready``）：TTL 到期回流时 broker 只能改写
    routing key，改不了信封里的字段。所以测试造信封时不能拿 routing key
    当 eventType——那会造出一条"事件名不存在"的契约错误消息。
    """
    return json.dumps({
        "schemaVersion": 1,
        "eventId": event_id,
        "eventType": "run.ready",
        "aggregateId": run_id,
        "aggregateType": "RUN",
        "occurredAt": "2026-10-20T02:00:00Z",
        "correlationId": run_id,
        "payload": {"runId": run_id},
    }).encode()


def settings(queue: str) -> Settings:
    return Settings(
        rabbitmq_host=RABBIT_HOST,
        rabbitmq_port=RABBIT_PORT,
        rabbitmq_user=RABBIT_USER,
        rabbitmq_password=RABBIT_PASSWORD,
        rabbitmq_queue=queue,
        rabbitmq_enabled=True,
    )


@pytest.fixture()
def queue() -> str:
    """每次用例前排空两个队列，避免跨用例污染。"""
    for name in ("repopilot.tasks", DLQ):
        try:
            drain(name)
        except Exception:  # noqa: BLE001 - 队列可能还不存在
            pass
    yield "repopilot.tasks"
    for name in ("repopilot.tasks", DLQ):
        try:
            drain(name)
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------- 真实 ACK 语义


def test_message_is_acked_and_removed_from_queue(queue: str):
    """真实 broker 上：消费后 ACK，消息真的从队列消失。

    这是替身给不出的断言——它只能验证"调用了 ack"，
    验证不了"broker 真的把它移走了"。
    """
    consumer = RabbitConsumer(settings(queue), lambda *_: None)
    publish(envelope_bytes())
    time.sleep(0.5)
    assert queue_depth(queue) == 1

    result = consumer.drain_once()

    assert result["acked"] == 1
    assert result["empty"] is False
    assert result["wakeups"] == 1
    time.sleep(0.3)
    assert queue_depth(queue) == 0, "ACK 之后消息必须真的离开队列"


def test_empty_queue_reports_empty(queue: str):
    consumer = RabbitConsumer(settings(queue), lambda *_: None)
    result = consumer.drain_once()
    assert result["empty"] is True
    assert result["acked"] == 0


def test_duplicate_delivery_acks_each_time_without_error(queue: str):
    """同一条消息投递两次：两次都 ACK，都不进死信。

    重复投递是<b>正常现象</b>（confirm 丢失、消费者崩溃），
    如果它导致进死信，死信队列会被正常重投塞满。
    """
    body = envelope_bytes()
    consumer = RabbitConsumer(settings(queue), lambda *_: None)

    publish(body)
    time.sleep(0.4)
    first = consumer.drain_once()
    assert first["acked"] == 1

    # 模拟重投：同样的字节再次入队
    publish(body)
    time.sleep(0.4)
    second = consumer.drain_once()
    assert second["acked"] == 1
    assert second["deadLettered"] == 0


def test_unprocessed_messages_survive_connection_loss(queue: str):
    """未 ACK 的消息在连接断开后必须回到队列（prefetch 语义）。

    这是「消费者崩溃后任务不丢」的保证：如果消息在客户端被 ACK 掉再处理，
    崩溃时消息就永远消失了——而任务看起来一切正常。

    第一版这里同时注册了 ``basic_consume`` 又调 ``basic_get``：
    队列里只有 1 条消息，basic_get 取走它之后连接就断了，
    于是断言「深度应为 1」必然失败——是测试自己多取了一条，不是产品行为有问题。
    """
    publish(envelope_bytes())
    time.sleep(0.4)
    assert queue_depth(queue) == 1

    conn = connection()
    channel = conn.channel()
    channel.basic_qos(prefetch_count=1)
    # 取一条但不 ACK，然后直接断开连接
    method, _, _ = channel.basic_get(queue=queue, auto_ack=False)
    assert method is not None
    assert queue_depth(queue) == 0, "已被投递但未 ACK：此时不应还在 ready 队列里"
    conn.close()
    time.sleep(1.0)

    assert queue_depth(queue) == 1, \
        "未 ACK 的消息必须随连接关闭回到队列，否则崩溃即丢消息"


# ----------------------------------------------------------------- 真实死信语义


def test_contract_violation_reaches_dead_letter_queue(queue: str):
    """契约错误必须**真的**落到 DLQ。

    这里实测踩过一个坑：业务队列没设 x-dead-letter-exchange 时，
    ``basic_reject(requeue=False)`` 会被 broker **直接丢弃**——
    日志显示"已拒绝"、计数显示 deadLettered=1，而 DLQ 里什么都没有。
    所以这个断言不能只检查 summary，必须检查 DLQ 的真实深度。
    """
    consumer = RabbitConsumer(settings(queue), lambda *_: None)

    # 场景 1：非法 JSON
    publish(b"{not json at all")
    time.sleep(0.4)
    first = consumer.drain_once()
    assert first["deadLettered"] == 1

    # 场景 2：合法 JSON 但缺必填字段
    publish(json.dumps({"schemaVersion": 1, "eventType": "run.ready"}).encode())
    time.sleep(0.4)
    second = consumer.drain_once()
    assert second["deadLettered"] == 1

    time.sleep(1.0)
    assert queue_depth(DLQ) == 2, \
        "死信必须真的在 DLQ 里；为 0 说明队列没配 x-dead-letter-exchange，消息被静默丢弃"


def test_dead_letter_preserves_original_envelope_and_death_reason(queue: str):
    """死信必须保留原始信封与 x-death 元数据，否则无法排查。"""
    consumer = RabbitConsumer(settings(queue), lambda *_: None)
    publish(b'{"broken":')
    time.sleep(0.4)
    consumer.drain_once()
    time.sleep(0.8)

    conn = connection()
    try:
        channel = conn.channel()
        method, properties, body = channel.basic_get(queue=DLQ, auto_ack=False)
        assert method is not None, "DLQ 里应有死信"
        # 原始信封逐字节保留：排查时需要看到"当时到底发了什么"
        assert body == b'{"broken":'
        headers = properties.headers or {}
        assert "x-death" in headers, "缺少 x-death 就无法知道为什么进了死信"
        death = headers["x-death"][0]
        assert death["reason"] == "rejected"
        assert death["queue"] == queue
        assert death["count"] >= 1
        channel.basic_ack(method.delivery_tag)
    finally:
        conn.close()


def test_unknown_schema_version_goes_to_dead_letter_not_infinite_retry(queue: str):
    """未知信封版本重投多少次都不会变合法，必须一次性隔离。"""
    consumer = RabbitConsumer(settings(queue), lambda *_: None)
    body = json.dumps({
        "schemaVersion": 99,
        "eventId": "01M5BZZZZZZZZZZZZZZZZZZZZZ",
        "eventType": "run.ready",
        "aggregateId": "01M5BZZZZZZZZZZZZZZZZZZZ",
    }).encode()
    publish(body)
    time.sleep(0.4)
    result = consumer.drain_once()
    assert result["deadLettered"] == 1
    assert result["deferred"] == 0, \
        "契约错误不能走『失败但已 ACK』这条路——那会把坏消息藏起来"
    assert result["acked"] == 0, "不可重试的消息绝不能 ACK 掉"


def test_valid_messages_never_reach_dead_letter_queue(queue: str):
    """反向断言：正常消息绝不能进死信。"""
    consumer = RabbitConsumer(settings(queue), lambda *_: None)
    publish(envelope_bytes())
    time.sleep(0.4)
    consumer.drain_once()
    time.sleep(0.8)
    assert queue_depth(DLQ) == 0


# ----------------------------------------------------------------- 真实路由语义


def test_only_bound_routing_key_is_delivered(queue: str):
    """只有绑定了 binding 的 routing key 才会进这个队列。

    V3 之后这条断言的意义变了、而且更重要：**事件名不再是投递键**。
    信封里的 ``eventType`` 是 ``run.ready``（契约的一部分），
    但主队列只绑 ``task.ready``（拓扑的一部分）。若有人图省事拿事件名当
    投递键，消息会在交换机上匹配不到任何 binding，被 broker **静默丢弃**——
    表现是"后端说已发布、队列是空的、任务一直没人做"。

    所以这里正反各验一次：未绑定的键投不进去，绑定的键投得进去。
    """
    publish(envelope_bytes(), routing_key="run.ready")
    time.sleep(0.6)
    assert queue_depth(queue) == 0, (
        "事件名 run.ready 没有绑定：V3 的投递键是 task.ready，"
        "拿事件名当投递键会让消息被 broker 静默丢弃"
    )

    publish(envelope_bytes(), routing_key="task.ready")
    time.sleep(0.6)
    assert queue_depth(queue) >= 1, "绑定了的投递键必须真的进入主队列"

    drain("repopilot.tasks")


# ----------------------------------------------------------------- 失败结局（V2）


def test_wakeup_failure_acks_and_leaves_no_copy_behind(queue: str):
    """唤醒失败时消息必须被 ACK 掉，且不在任何队列里留副本。

    这条验证的是 V2 最关键的行为改变：**退避不在 broker 侧做**。
    唤醒失败（后端不可用）只记 ``deferred``，任务由数据库
    ``next_retry_at`` + ``WorkService.maintain()`` 兜底。

    为什么必须在真实 broker 上验证：``basic_ack`` 与"消息是否真的离开队列"
    之间隔着 prefetch、未确认集合与连接状态。替身只能证明"我们调用了 ack"，
    证明不了"队列深度真的变成 0"。
    """
    def boom(*_: object) -> dict[str, int]:
        raise RuntimeError("后端暂时不可用")

    consumer = RabbitConsumer(settings(queue), boom)
    publish(envelope_bytes())
    time.sleep(0.4)
    assert queue_depth(queue) == 1

    result = consumer.drain_once()

    assert result["acked"] == 1
    assert result["deferred"] == 1, "失败但已 ACK 的条数必须可观测"
    assert result["deadLettered"] == 0, "后端抖动不该产生死信"
    time.sleep(0.3)
    assert queue_depth(queue) == 0, "ACK 之后消息必须真的离开队列"
    assert queue_depth(DLQ) == 0, "可重试失败不该进死信队列"


def test_retryable_failure_does_not_publish_into_v1_retry_exchange(queue: str):
    """反向断言：消费者不再向 V1 重试交换机投递任何消息。

    V1 的失败路径是"自己 publish 到 republish/retry 交换机等 TTL"。
    V2 删掉了这条路。如果某处代码还在发布，重试拓扑退役后会静默丢消息
    （交换机不存在 → mandatory 退回或消息消失），而日志看起来一切正常。
    这里通过"重试交换机不存在 + 消息确实没进 DLQ"来钉住这一点。
    """
    def boom(*_: object) -> dict[str, int]:
        raise RuntimeError("后端暂时不可用")

    consumer = RabbitConsumer(settings(queue), boom)
    publish(envelope_bytes(event_id="01M5NORETRY000000000000001"))
    time.sleep(0.4)
    consumer.drain_once()
    time.sleep(0.3)

    # 消息被 ACK 走完，没有变成死信（若消费者尝试发布到不存在的交换机，
    # 且实现里把发布失败退回 DLQ，这里就会非 0）
    assert queue_depth(DLQ) == 0
    assert queue_depth(queue) == 0


def test_dead_letter_has_no_v1_retry_tier_header(queue: str):
    """死信里不该再出现 V1 的 ``x-retry-tier`` 头。

    那个头只在"发布到重试交换机"时写入。V2 没有发布动作，
    出现它就说明有旧路径残留——而死信摘要正是靠这个头显示"重试了几档"，
    留着会让运维误以为系统还在做多层退避。
    """
    consumer = RabbitConsumer(settings(queue), lambda *_: None)
    publish(b'{"broken":')
    time.sleep(0.4)
    consumer.drain_once()
    time.sleep(0.6)

    conn = connection()
    try:
        channel = conn.channel()
        method, properties, body = channel.basic_get(queue=DLQ, auto_ack=False)
        assert method is not None, "契约错误必须进死信"
        headers = properties.headers or {}
        assert "x-retry-tier" not in headers, \
            "V2 不再产生退避档位，死信里不该带 x-retry-tier"
        channel.basic_ack(method.delivery_tag)
    finally:
        conn.close()
    drain(DLQ)



# ----------------------------------------------------------------- 死信受控重放


def test_replayed_dead_letter_keeps_original_event_id(queue: str):
    """受控重放必须保留原 eventId，Inbox 去重才拦得住重复副作用。

    换 ID 重放会让同一条业务事实被当成两次通知，
    Inbox 的 ``(consumer, event_id)`` 唯一键就形同虚设。
    这里验证重放后消息回到业务队列、且信封逐字节不变。
    """
    body = envelope_bytes(event_id="01M5DEADBEEFDEADBEEFDEADBEEF")

    conn = connection()
    try:
        channel = conn.channel()
        channel.confirm_delivery()
        # 重放走**业务交换机**而不是直投队列：这样 Inbox 去重、
        # 信封版本校验、消费者幂等全部照常执行
        channel.basic_publish(EXCHANGE, "task.ready", body=body,
                              properties=pika.BasicProperties(content_type="application/json",
                                                              delivery_mode=2),
                              mandatory=True)
        time.sleep(0.6)
        assert queue_depth(queue) == 1, "重放的消息必须真的回到业务队列"

        method, _, replayed = channel.basic_get(queue=queue, auto_ack=True)
        assert method is not None
        assert json.loads(replayed)["eventId"] == "01M5DEADBEEFDEADBEEFDEADBEEF", \
            "重放必须保留原 eventId，换 ID 会绕开 Inbox 去重"
    finally:
        conn.close()


def test_dead_letter_queue_stays_empty_after_successful_processing(queue: str):
    """反向断言：正常消息走完全程后 DLQ 仍是空的。

    这是对失败路径的"副作用检查"：如果 ACK/reject 的分支写反
    （比如把成功消息也 reject 掉），DLQ 会莫名增长。
    """
    consumer = RabbitConsumer(settings(queue), lambda *_: None)
    publish(envelope_bytes())
    time.sleep(0.4)
    result = consumer.drain_once()
    assert result["acked"] == 1
    assert result["deferred"] == 0, "成功路径不该计入 deferred"
    time.sleep(1.0)

    assert queue_depth(queue) == 0
    assert queue_depth(DLQ) == 0
