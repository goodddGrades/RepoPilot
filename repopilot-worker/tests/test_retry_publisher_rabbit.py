"""V3 Phase 2：延迟重试消息的**真实**投递验证。

**为什么这里必须用真实 broker**
--------------------------------------------------------------------------------
这条路径的全部价值是"broker 会在 TTL 到期后把消息送回主队列，并保留档位头"。
三个性质都只存在于 AMQP 的真实行为里：

* ``mandatory=True`` 的投递只有在 ``confirm_delivery()`` 模式下才会抛
  ``UnroutableError``——内存替身永远不会告诉你"这条消息其实没人接"；
* ``x-message-ttl`` 是**队列级**参数，TTL 到期后的死信走向由队列参数决定；
* ``x-retry-tier`` 能不能跨过一次死信存活，只有真实 broker 能回答
  （实测 3.13.7 + quorum：保留）。

测试策略
--------------------------------------------------------------------------------
不断言具体 TTL 秒数：集成环境里 Java 侧会用**测试档位**（秒级）声明同名队列，
生产是 5s/30s/120s。断言"最终回到主队列"而不是"恰好等 N 秒"，
这样换配置不会把测试变成维护负担，而语义仍然被验证到了。
"""

from __future__ import annotations

import os
import time
from typing import Any

import pytest

pika = pytest.importorskip("pika", reason="未安装 pika，无法验证真实 broker 行为")

from app.config import Settings  # noqa: E402
from app.retry_publisher import RetryPublisher  # noqa: E402

RABBIT_HOST = os.environ.get("WORKER_TEST_RABBIT_HOST")
RABBIT_PORT = int(os.environ.get("WORKER_TEST_RABBIT_PORT", "5672"))
RABBIT_USER = os.environ.get("WORKER_TEST_RABBIT_USER", "repopilot")
RABBIT_PASSWORD = os.environ.get("WORKER_TEST_RABBIT_PASSWORD", "")

pytestmark = pytest.mark.skipif(
    not RABBIT_HOST or not RABBIT_PASSWORD,
    reason="需要真实 RabbitMQ：设置 WORKER_TEST_RABBIT_HOST / WORKER_TEST_RABBIT_PASSWORD",
)

EVENTS_EXCHANGE = "repopilot.events"
TASK_QUEUE = "repopilot.tasks"
RETRY_KEY_TIER1 = "retry.5s"


def _settings(**overrides: Any) -> Settings:
    base = {
        "rabbitmq_host": RABBIT_HOST,
        "rabbitmq_port": RABBIT_PORT,
        "rabbitmq_user": RABBIT_USER,
        "rabbitmq_password": RABBIT_PASSWORD,
        "rabbitmq_queue": TASK_QUEUE,
    }
    base.update(overrides)
    return Settings(**base)


def _connect() -> Any:
    return pika.BlockingConnection(pika.ConnectionParameters(
        host=RABBIT_HOST, port=RABBIT_PORT,
        credentials=pika.PlainCredentials(RABBIT_USER, RABBIT_PASSWORD),
    ))


def _drain(queue: str) -> int:
    """清空队列并返回清掉的条数（用 basic_get，不用 queue_purge：
    后者对 quorum 队列是异步的，立刻查询还会看到旧深度）。"""
    connection = _connect()
    try:
        channel = connection.channel()
        drained = 0
        while True:
            method, _, _ = channel.basic_get(queue=queue, auto_ack=True)
            if method is None:
                return drained
            drained += 1
    finally:
        connection.close()


def _require_topology() -> None:
    """确认 Java 侧已经声明过拓扑。

    未声明时 skip 而不是 fail：这个文件验的是 Worker 的投递行为，
    拓扑声明是 Java 集成测试的职责，缺了它不该让 Worker 测试报红。
    """
    connection = _connect()
    try:
        channel = connection.channel()
        for queue in (TASK_QUEUE, "repopilot.retry.wait.5s"):
            try:
                channel.queue_declare(queue=queue, passive=True)
            except pika.exceptions.ChannelClosedByBroker as exc:
                pytest.skip(f"broker 上还没有 {queue}（先跑 Java 的 RabbitTopologyIT）：{exc}")
                return
    finally:
        connection.close()


def _get_one(queue: str, *, timeout: float = 10.0) -> Any:
    """轮询直到取到一条消息；超时返回 None。"""
    deadline = time.monotonic() + timeout
    connection = _connect()
    try:
        channel = connection.channel()
        while time.monotonic() < deadline:
            method, properties, body = channel.basic_get(queue=queue, auto_ack=True)
            if method is not None:
                return properties, body
            time.sleep(0.2)
        return None
    finally:
        connection.close()


def test_retryMessageReachesTaskQueueWithTierHeader() -> None:
    """投进 TTL 等待队列后，消息最终回到主队列，且档位头还在。

    这是 3 档重试能"递增"的前提：如果 ``x-retry-tier`` 在死信过程中丢了，
    第二次失败就只能又进第 1 档，退避永远长不起来。
    """
    _require_topology()
    _drain(TASK_QUEUE)
    publisher = RetryPublisher(_settings())
    try:
        assert publisher.publish("01RUNRETRY000000000000001", RETRY_KEY_TIER1, 1) is True

        got = _get_one(TASK_QUEUE, timeout=10.0)
        assert got is not None, "TTL 到期后消息必须回到主队列，否则重试就永远不发生"
        properties, body = got
        import json

        envelope = json.loads(body)
        assert envelope["payload"]["runId"] == "01RUNRETRY000000000000001"
        assert envelope["eventType"] == "run.ready"
        assert properties.headers.get("x-retry-tier") == 1, (
            "档位头必须在死信回流后保留，否则重试档位无法递增"
        )
    finally:
        publisher.close()


def test_emptyRoutingKeyPublishesNothing() -> None:
    """后端没给投递键就是"这一轮不排延迟"，不能自己造一个键。

    自己猜键的后果是投进错误的档位：第一次失败就等 120 秒，
    或者重评失败（历史结论仍有效）被无谓地重试一次。
    """
    _require_topology()
    _drain(TASK_QUEUE)
    publisher = RetryPublisher(_settings())
    try:
        assert publisher.publish("01RUNRETRY000000000000002", "", 0) is False
        assert _get_one(TASK_QUEUE, timeout=2.0) is None
    finally:
        publisher.close()


def test_unroutableRetryIsReportedNotSilentlyDropped() -> None:
    """投到没有 binding 的键时必须返回 False，而不是"看起来投成功了"。

    静默丢消息是排障时最贵的一类损失：日志说投了、队列里没有、
    任务停在就绪态，而所有人都以为"消息已经发出去了"。
    """
    _require_topology()
    _drain(TASK_QUEUE)
    publisher = RetryPublisher(_settings())
    try:
        assert publisher.publish("01RUNRETRY000000000000003", "retry.never-bound", 1) is False
        assert _get_one(TASK_QUEUE, timeout=2.0) is None
    finally:
        publisher.close()


def test_unreachableBrokerDoesNotRaise() -> None:
    """broker 不可用时投递失败只应返回 False。

    这条路径在"失败回传"里：任务的重试已经记进数据库了，
    这里再抛一次异常只会把"已安排重试"变成"Worker 崩了"。
    """
    publisher = RetryPublisher(_settings(rabbitmq_port=1))
    try:
        assert publisher.publish("01RUNRETRY000000000000004", RETRY_KEY_TIER1, 1) is False
    finally:
        publisher.close()
