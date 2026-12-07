"""V1 重试拓扑退役工具的自动化测试（**使用真实 broker**）。

**为什么必须用真实 broker**
--------------------------------------------------------------------------------
本工具的全部价值在于"不丢消息、不把消息投给错误的消费者"。
这两个性质完全取决于 AMQP 的真实行为：``basic_get`` 的 delivery_tag、
confirm 时序、quorum 队列的 requeue 语义、``x-message-ttl`` 到期后的死信走向、
``queue_delete`` 是否自动解绑。这些**没有一项能用内存替身验证**。

TASK-013 第一版就是 19 个替身用例全绿、真实 broker 上分档完全失效
（见 ``docs/reviews/task-013-amqp-facts.md`` 第 8 条）。

测试策略：**造出真实的 V1 四层拓扑**（重试交换机 + 3 个 TTL 等待队列 +
再发布交换机 + 再发布队列），灌入真实消息，然后跑退役工具，
逐条核对消息去了哪里、哪些实体被删、哪些必须保留。

**V3 之后这个测试多了一层要害**：V3 把 3 档 TTL 等待队列装回来了
（``repopilot.retry.wait.5s/30s/120s``），与 V1 的 ``wait.t1/t2/t3`` 只差一个后缀。
退役工具如果把它们当同类删掉，线上所有失败任务的重试就永久失效，
而 ``--phase purge`` 的退出码还是 0。所以这里既验证"V1 的被删"，
也验证"V3 的一个不少"，后者才是回归的真正防线。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pika = pytest.importorskip("pika", reason="未安装 pika，无法验证真实 broker 行为")

REPO_ROOT = Path(__file__).resolve().parents[2]
RETIRE_TOOL = REPO_ROOT / "tools" / "retire_retry_topology.py"
WORKER_CONSUMER = REPO_ROOT / "repopilot-worker" / "app" / "consumer.py"
JAVA_TOPOLOGY = (REPO_ROOT / "repopilot-server" / "src" / "main" / "java" / "com"
                 / "repopilot" / "common" / "reliability" / "messaging"
                 / "RabbitTopology.java")

HOST = os.environ.get("WORKER_TEST_RABBIT_HOST")
PORT = os.environ.get("WORKER_TEST_RABBIT_PORT", "5672")
USER = os.environ.get("WORKER_TEST_RABBIT_USER", "repopilot")
PASSWORD = os.environ.get("WORKER_TEST_RABBIT_PASSWORD", "")

pytestmark = pytest.mark.skipif(
    not HOST or not PASSWORD,
    reason="需要真实 RabbitMQ：设置 WORKER_TEST_RABBIT_HOST / WORKER_TEST_RABBIT_PASSWORD",
)

EVENTS_EXCHANGE = "repopilot.events"
DLX = "repopilot.events.dlx"
# V3：执行队列与评测队列合并成一个主任务队列，投递键是 task.ready（不是事件名）
RUN_QUEUE = "repopilot.tasks"
TASK_ROUTING_KEY = "task.ready"
EXPERIMENT_QUEUE = "repopilot.experiment.finished"
DLQ = "repopilot.events.dlq"

# V3 的 3 档延迟重试队列：**在用**，任何阶段都不许被删。
# 与 V1 的 wait.t1/t2/t3 是两套命名，混淆的代价是重试永久失效。
V3_WAIT_QUEUES = {
    "repopilot.retry.wait.5s": ("retry.5s", 5_000),
    "repopilot.retry.wait.30s": ("retry.30s", 30_000),
    "repopilot.retry.wait.120s": ("retry.120s", 120_000),
}

# V1 待退役实体。**故意硬编码而不 import 工具模块**：
# 工具的常量必须与 broker 上的真实名字一致，从工具自身 import 就成了自证。
V1_RETRY_EXCHANGE = "repopilot.events.retry.v2"
V1_REPUBLISH_EXCHANGE = "repopilot.events.republish"
V1_REPUBLISH_QUEUE = "repopilot.retry.republish"
V1_WAIT_QUEUES = ["repopilot.retry.wait.t1", "repopilot.retry.wait.t2",
                  "repopilot.retry.wait.t3"]
# TTL 必须与 V1 生产值一致：``x-message-ttl`` 是声明期参数，
# 用短 TTL 声明会让别的进程按生产值声明时 PRECONDITION_FAILED。
V1_TTL_MILLIS = {"repopilot.retry.wait.t1": 5_000,
                 "repopilot.retry.wait.t2": 30_000,
                 "repopilot.retry.wait.t3": 120_000}


def _conn() -> pika.BlockingConnection:
    return pika.BlockingConnection(pika.ConnectionParameters(
        host=HOST, port=int(PORT),
        credentials=pika.PlainCredentials(USER, PASSWORD),
    ))


def _depth(queue: str) -> int:
    """队列深度；不存在返回 -1。每次用独立连接，避免 passive 失败关掉 channel。"""
    conn = _conn()
    try:
        return conn.channel().queue_declare(queue=queue, passive=True).method.message_count
    except Exception:  # noqa: BLE001
        return -1
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _exchange_exists(name: str) -> bool:
    conn = _conn()
    try:
        conn.channel().exchange_declare(exchange=name, passive=True)
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _drain(queue: str) -> int:
    """清空队列，返回清掉的条数。"""
    conn = _conn()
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


def _delete_queue(name: str) -> None:
    conn = _conn()
    try:
        conn.channel().queue_delete(queue=name)
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _delete_exchange(name: str) -> None:
    conn = _conn()
    try:
        conn.channel().exchange_delete(exchange=name)
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _declare_v3_topology() -> None:
    """声明 V3 拓扑：业务交换机 + DLX/DLQ + 主任务队列 + 3 档 TTL 等待队列。

    参数必须与 ``RabbitTopologyDeclarer`` 逐字一致（``x-message-ttl`` 是声明期参数，
    写错一个数字就会 PRECONDITION_FAILED 并关掉整个 channel）。
    这里刻意不 import Java 常量——那是另一种自证：
    测试要独立说出"运维现场应该长什么样"。
    """
    conn = _conn()
    try:
        channel = conn.channel()
        channel.exchange_declare(DLX, "topic", durable=True)
        channel.exchange_declare(EVENTS_EXCHANGE, "topic", durable=True)
        channel.queue_declare(DLQ, durable=True, arguments={"x-queue-type": "quorum"})
        for key in (TASK_ROUTING_KEY, "run.finished", "experiment.finished",
                    "retry.5s", "retry.30s", "retry.120s"):
            channel.queue_bind(DLQ, DLX, key)
        biz_args = {"x-queue-type": "quorum", "x-dead-letter-exchange": DLX}
        bindings = {
            RUN_QUEUE: [TASK_ROUTING_KEY],
            EXPERIMENT_QUEUE: ["run.finished", "experiment.finished"],
        }
        for queue, keys in bindings.items():
            channel.queue_declare(queue, durable=True, arguments=biz_args)
            for key in keys:
                channel.queue_bind(queue, EVENTS_EXCHANGE, key)
        # 3 档 TTL 等待队列：死信目标是**业务交换机**（不是 DLX），
        # 到期后按写死的 task.ready 回到主队列。指向 DLX 会让每次正常重试
        # 都变成"死信"，DLQ 立刻被正常重试淹没。
        for queue, (routing_key, ttl) in V3_WAIT_QUEUES.items():
            channel.queue_declare(
                queue, durable=True,
                arguments={"x-queue-type": "quorum",
                           "x-message-ttl": ttl,
                           "x-dead-letter-exchange": EVENTS_EXCHANGE,
                           "x-dead-letter-routing-key": TASK_ROUTING_KEY})
            channel.queue_bind(queue, EVENTS_EXCHANGE, routing_key)
    finally:
        conn.close()


def _declare_v1_topology() -> None:
    """声明真实的 V1 四层拓扑，用于模拟"代码已删、broker 上还有残留"。"""
    conn = _conn()
    try:
        channel = conn.channel()
        channel.exchange_declare(V1_RETRY_EXCHANGE, "topic", durable=True)
        channel.exchange_declare(V1_REPUBLISH_EXCHANGE, "topic", durable=True)
        # 再发布队列：TTL 到期后的消息落点
        channel.queue_declare(V1_REPUBLISH_QUEUE, durable=True,
                              arguments={"x-queue-type": "quorum",
                                         "x-dead-letter-exchange": DLX})
        channel.queue_bind(V1_REPUBLISH_QUEUE, V1_REPUBLISH_EXCHANGE, "retry.republish")
        for queue, ttl in V1_TTL_MILLIS.items():
            tier = queue.rsplit("t", 1)[-1]
            channel.queue_declare(
                queue, durable=True,
                arguments={"x-queue-type": "quorum",
                           "x-message-ttl": ttl,
                           "x-dead-letter-exchange": V1_REPUBLISH_EXCHANGE,
                           "x-dead-letter-routing-key": "retry.republish"})
            channel.queue_bind(queue, V1_RETRY_EXCHANGE, f"retry.t{tier}")
    finally:
        conn.close()


def _publish(exchange: str, routing_key: str, body: bytes) -> None:
    conn = _conn()
    try:
        channel = conn.channel()
        channel.confirm_delivery()
        channel.basic_publish(exchange, routing_key, body=body,
                              properties=pika.BasicProperties(delivery_mode=2))
    finally:
        conn.close()


def _envelope(event_id: str, event_type: str = "run.ready") -> bytes:
    """V3 信封：``run.ready`` + ``aggregateType=RUN`` + ``payload.runId``。

    刻意保留 V1 时代的 ``eventType``（这是退役工具要读的唯一权威字段）。
    """
    return json.dumps({
        "schemaVersion": 1,
        "eventId": event_id,
        "eventType": event_type,
        "aggregateId": "01M5BZZZZZZZZZZZZZZZZZZZZZ",
        "aggregateType": "RUN",
        "occurredAt": "2026-10-20T02:00:00Z",
        "correlationId": "01M5BZZZZZZZZZZZZZZZZZZZ",
        "payload": {"runId": "01M5BZZZZZZZZZZZZZZZZZZZ"},
    }).encode()


def _run_tool(*args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update({
        "RABBIT_HOST": HOST,
        "RABBIT_PORT": str(PORT),
        "RABBIT_USER": USER,
        "RABBIT_PASSWORD": PASSWORD,
        "RABBIT_VHOST": "/",
    })
    return subprocess.run(
        [sys.executable, str(RETIRE_TOOL), *args],
        capture_output=True, text=True, env=env, timeout=180,
        input=stdin_text,
    )


@pytest.fixture()
def v1_broker():
    """每个用例前：清场 → 声明 V3 拓扑 → 声明 V1 残留拓扑 → 排空业务队列。"""
    for queue in V1_WAIT_QUEUES + [V1_REPUBLISH_QUEUE]:
        _delete_queue(queue)
    for exchange in (V1_RETRY_EXCHANGE, V1_REPUBLISH_EXCHANGE, "repopilot.events.retry"):
        _delete_exchange(exchange)
    _declare_v3_topology()
    _declare_v1_topology()
    for queue in (RUN_QUEUE, EXPERIMENT_QUEUE, DLQ, *V3_WAIT_QUEUES):
        _drain(queue)
    yield
    # 收尾：把 V1 残留清掉，避免污染后续用例与真实部署
    for queue in V1_WAIT_QUEUES + [V1_REPUBLISH_QUEUE]:
        _delete_queue(queue)
    for exchange in (V1_RETRY_EXCHANGE, V1_REPUBLISH_EXCHANGE):
        _delete_exchange(exchange)
    for queue in (RUN_QUEUE, EXPERIMENT_QUEUE, DLQ, *V3_WAIT_QUEUES):
        _drain(queue)


# --------------------------------------------------------------------- 只读报告


def test_report_lists_v1_entities_as_pending_retirement(v1_broker: None) -> None:
    """report 必须如实列出待退役实体，且不改动任何东西。"""
    result = _run_tool("--verify-only")
    assert result.returncode == 0, result.stderr
    assert "待退役" in result.stdout
    assert V1_REPUBLISH_QUEUE in result.stdout
    for queue in V1_WAIT_QUEUES:
        assert queue in result.stdout, f"报告里应列出 {queue}"

    # 只读：什么都没被删
    assert _depth(V1_REPUBLISH_QUEUE) >= 0
    assert _exchange_exists(V1_RETRY_EXCHANGE)


# --------------------------------------------------------------------- drain


def test_drain_redelivers_by_event_type_and_acks(v1_broker: None) -> None:
    """核心用例：残留消息按信封 eventType 回到正确的队列，用的是**投递键**。

    走 republish 队列这条快路径（不经过 TTL 等待），
    验证的是"取出 → 从 eventType 恢复投递键 → 投回业务交换机 → ACK"。

    V3 的要害在最后一环：信封里写的是 ``run.ready``（事件名），
    但投出去必须用 ``task.ready``（投递键）。原样把 ``run.ready`` 投出去会
    匹配不到任何绑定、被 broker 退回——消息救回来了却一直失败。
    """
    event_id = "01M5RETIRE0000000000000001"
    _publish(V1_REPUBLISH_EXCHANGE, "retry.republish",
             _envelope(event_id, "run.ready"))
    assert _depth(V1_REPUBLISH_QUEUE) == 1

    result = _run_tool("--phase", "drain", "--yes")
    assert result.returncode == 0, result.stderr

    # 消息回到了主任务队列
    assert _depth(RUN_QUEUE) == 1, "应按 eventType=run.ready 映射到 task.ready 进主队列"
    assert _depth(V1_REPUBLISH_QUEUE) == 0, "drain 成功后源队列必须为空"
    # 绝不能误落进 TTL 等待队列——那会让它白等 5 秒再回流，看起来"重试无故延迟"
    for wait_queue in V3_WAIT_QUEUES:
        assert _depth(wait_queue) == 0, f"重投不该落进 {wait_queue}"

    # 逐字核对：投递键已改写、信封原样保留、留痕头存在
    conn = _conn()
    try:
        channel = conn.channel()
        method, props, body = channel.basic_get(queue=RUN_QUEUE, auto_ack=False)
        assert method is not None
        assert method.routing_key == TASK_ROUTING_KEY, \
            f"投递键必须是 {TASK_ROUTING_KEY}（事件名与投递键在 V3 起不同）"
        envelope = json.loads(body.decode())
        assert envelope["eventId"] == event_id
        assert envelope["eventType"] == "run.ready", "信封必须逐字节保留（事件名不改写）"
        headers = props.headers or {}
        assert headers.get("x-retired-from-queue") == V1_REPUBLISH_QUEUE, \
            "必须留痕：这条消息是被退役工具救回来的"
        channel.basic_ack(method.delivery_tag)
    finally:
        conn.close()


def test_drain_refuses_retired_event_type(v1_broker: None) -> None:
    """``evaluation.ready`` 随评测 Job 模型在 V3 删除，无处投递 → 人工处置。

    这条用例防的是"报错信息把人带偏"：只说"未知 eventType"会让人以为
    消息损坏，然后反复重跑本工具（每次都停在同一条上）。
    """
    _publish(V1_REPUBLISH_EXCHANGE, "retry.republish",
             _envelope("01M5RETIRE0000000000000009", "evaluation.ready"))

    result = _run_tool("--phase", "drain", "--yes")
    assert result.returncode == 1, "没有目标队列时必须失败退出"
    assert "evaluation.ready" in result.stderr
    assert "V3" in result.stderr, "报错要说清是功能删除，不是消息损坏"

    # 消息被放回、没被删，也没被猜着投进任何一个队列
    assert _depth(V1_REPUBLISH_QUEUE) == 1
    assert _depth(RUN_QUEUE) == 0


def test_drain_refuses_to_guess_when_event_type_missing(v1_broker: None) -> None:
    """无法判定目标队列时**不猜**，并且不删除任何东西。

    猜一个 routing key 会把消息投给错误的消费者——比不投更糟。
    """
    _publish(V1_REPUBLISH_EXCHANGE, "retry.republish", b'{"broken":')
    _publish(V1_REPUBLISH_EXCHANGE, "retry.republish",
             json.dumps({"schemaVersion": 1, "eventId": "X"}).encode())

    result = _run_tool("--phase", "drain", "--yes")
    assert result.returncode == 1, "有无法判定的消息时必须失败退出"
    assert "无法判定目标队列" in result.stderr or "缺少 eventType" in result.stderr

    # 两条坏消息都还在（被 nack requeue 放回），且没有任何实体被删
    assert _depth(V1_REPUBLISH_QUEUE) == 2
    assert _exchange_exists(V1_RETRY_EXCHANGE)


def test_drain_handles_ttl_spillover_over_multiple_rounds(v1_broker: None) -> None:
    """wait 队列的 TTL 会在 drain 期间持续把消息送进 republish，必须多轮排空。

    单轮 drain 一定排不干净：drain republish 时它还空，
    但 wait 队列里那条消息 5 秒后自己死信过来。
    """
    event_id = "01M5RETIRE0000000000000002"
    _publish(V1_RETRY_EXCHANGE, "retry.t1", _envelope(event_id, "run.ready"))
    assert _depth("repopilot.retry.wait.t1") == 1

    # 等 TTL 到期，消息落到 republish 队列——模拟"真实残留里两边都有消息"
    deadline = time.time() + 15
    while time.time() < deadline and _depth(V1_REPUBLISH_QUEUE) == 0:
        time.sleep(0.3)
    assert _depth(V1_REPUBLISH_QUEUE) == 1, "TTL 到期后应死信到再发布队列"

    result = _run_tool("--phase", "drain", "--yes")
    assert result.returncode == 0, result.stderr

    assert _depth(RUN_QUEUE) == 1, "应按 eventType=run.ready 映射到 task.ready 进主队列"
    assert _depth(V1_REPUBLISH_QUEUE) == 0
    assert _depth("repopilot.retry.wait.t1") == 0


def test_drain_requires_confirmation_without_yes(v1_broker: None) -> None:
    """不确认就什么都不做：退出码 2 且消息留在原地。"""
    _publish(V1_REPUBLISH_EXCHANGE, "retry.republish",
             _envelope("01M5RETIRE0000000000000003"))
    assert _depth(V1_REPUBLISH_QUEUE) == 1

    result = _run_tool("--phase", "drain", stdin_text="no\n")
    assert result.returncode == 2, "用户拒绝时应返回 EXIT_NEEDS_CONFIRM"
    assert _depth(V1_REPUBLISH_QUEUE) == 1


# --------------------------------------------------------------------- verify


def test_verify_fails_while_queue_still_holds_messages(v1_broker: None) -> None:
    """队列里还有消息时 verify 必须失败，阻止后续 purge。"""
    _publish(V1_REPUBLISH_EXCHANGE, "retry.republish",
             _envelope("01M5RETIRE0000000000000004"))

    result = _run_tool("--phase", "verify")
    assert result.returncode == 1
    assert "不要执行 purge" in result.stderr


def test_verify_passes_after_drain_and_checks_kept_topology(v1_broker: None) -> None:
    """排空后 verify 通过，并且顺带确认保留拓扑（V3 队列 + DLX）都在。"""
    result = _run_tool("--phase", "verify")
    assert result.returncode == 0, result.stderr
    assert DLX in result.stdout
    assert EVENTS_EXCHANGE in result.stdout
    for queue in (RUN_QUEUE, EXPERIMENT_QUEUE, DLQ, *V3_WAIT_QUEUES):
        assert queue in result.stdout, f"保留队列 {queue} 必须出现在报告里"


# --------------------------------------------------------------------- purge


def test_purge_refuses_non_empty_queue(v1_broker: None) -> None:
    """**最关键的守卫**：带消息的队列必须拒删。

    直接 queue_delete 会把积压消息一起删掉——那是静默丢消息，
    而且删完看起来"清理成功"。
    """
    _publish(V1_REPUBLISH_EXCHANGE, "retry.republish",
             _envelope("01M5RETIRE0000000000000005"))

    result = _run_tool("--phase", "purge", "--yes")
    assert result.returncode == 1
    assert "拒绝执行 purge" in result.stderr
    assert _depth(V1_REPUBLISH_QUEUE) == 1, "消息必须还在"
    assert _exchange_exists(V1_RETRY_EXCHANGE), "交换机也不能先删"


def test_purge_removes_v1_entities_but_keeps_v3_topology(v1_broker: None) -> None:
    """排空后 purge 干净删除 V1 实体，V3 需要的实体一个都不能少。

    **``repopilot.retry.wait.5s/30s/120s`` 是本用例最重要的断言对象**：
    它们与 V1 的 ``wait.t1/t2/t3`` 只差一个后缀，被一起删掉的话
    线上所有失败任务的重试会永久失效，而 purge 的退出码仍然是 0。
    """
    result = _run_tool("--phase", "purge", "--yes")
    assert result.returncode == 0, result.stderr

    for queue in V1_WAIT_QUEUES + [V1_REPUBLISH_QUEUE]:
        assert _depth(queue) == -1, f"{queue} 应已被删除"
    assert not _exchange_exists(V1_RETRY_EXCHANGE), "重试交换机应已被删除"
    assert not _exchange_exists(V1_REPUBLISH_EXCHANGE), "再发布交换机应已被删除"

    # 保留的实体必须还在——删错的代价比不删更大
    assert _exchange_exists(EVENTS_EXCHANGE)
    assert _exchange_exists(DLX)
    for queue in (RUN_QUEUE, EXPERIMENT_QUEUE, DLQ, *V3_WAIT_QUEUES):
        assert _depth(queue) >= 0, f"保留队列 {queue} 不能被删"


def test_repeat_purge_is_idempotent(v1_broker: None) -> None:
    """重复执行安全：已经删掉的实体再删一次不该报错。"""
    assert _run_tool("--phase", "purge", "--yes").returncode == 0
    second = _run_tool("--phase", "purge", "--yes")
    assert second.returncode == 0, second.stderr


def test_all_phase_stops_at_first_failure(v1_broker: None) -> None:
    """--phase all 必须严格按序，任何一步失败就停，绝不跳到 purge。"""
    _publish(V1_REPUBLISH_EXCHANGE, "retry.republish", b'{"broken":')

    result = _run_tool("--phase", "all", "--yes")
    assert result.returncode == 1
    # 停在 drain，没有继续 purge
    assert _depth(V1_REPUBLISH_QUEUE) == 1
    assert _exchange_exists(V1_RETRY_EXCHANGE)


# ----------------------------------------------------------- 静态一致性（无需 broker）


def test_worker_source_has_no_v1_retry_topology_references() -> None:
    """Worker 源码里不能残留 V1 拓扑常量与动作。

    这是"代码已删干净"的机械校验：留一个 ``RETRY_EXCHANGE`` 常量
    会让人以为还有退避链路，而实际上 broker 上已经没有任何对应实体。

    **只查代码、不查注释里的提及**：``consumer.py`` 的模块 docstring 会
    解释"V1 曾有 confirm_delivery 与再发布队列，为什么现在不需要了"——
    那是必要的设计说明，删掉反而让人无从理解为什么没有重试。
    所以对"动作"用带括号的调用形式匹配，对"常量"才用裸名字。
    """
    source = WORKER_CONSUMER.read_text(encoding="utf-8")
    for forbidden in ("REPUBLISH_EXCHANGE", "REPUBLISH_QUEUE", "RK_REPUBLISH",
                      "RETRY_EXCHANGE", "retry_routing_key", "is_valid_retry_tier",
                      "handle_republish"):
        assert forbidden not in source, f"Worker 源码不应再引用 {forbidden}"
    for forbidden_call in ("channel.confirm_delivery(", "self._on_republish",
                           "self._publish_to_retry(", "self.republish_once"):
        assert forbidden_call not in source, \
            f"Worker 源码不应再调用 {forbidden_call}（V1 的发布/再发布路径已删除）"


def test_java_topology_has_no_v1_retry_constants() -> None:
    """Java 拓扑常量类里不能残留 V1 实体名。

    **V3 之后这条断言的边界变了**：V3 重新引入了 3 档 TTL 等待队列，
    所以不能再靠"出现过 retry 这个词"来判红——那会把 ``RETRY_TIERS``、
    ``retryRoutingKeys()`` 一起误伤（V3 初版就是这么红的）。
    要守的是更具体的东西：V1 那套「重试交换机 + 再发布交换机 + 再发布队列
    + t1/t2/t3」的**实体名**一个都不能回来。它们与 V3 的
    ``repopilot.retry.wait.5s/30s/120s`` 是两套完全不同的拓扑，
    混在一起会让运维搞不清该清理哪一组、也让"退役已完成"变成一句空话。
    """
    source = JAVA_TOPOLOGY.read_text(encoding="utf-8")
    for forbidden in ("RETRY_EXCHANGE", "REPUBLISH_EXCHANGE", "REPUBLISH_QUEUE",
                      "RK_REPUBLISH", "RETRY_BACKOFF_MILLIS",
                      # V1 的实体名字面量：类名/方法名可以改，实体名必须钉死
                      "repopilot.events.retry",
                      "repopilot.retry.republish",
                      "repopilot.retry.wait.t1"):
        assert forbidden not in source, f"RabbitTopology 不应再声明 {forbidden}"
    # 业务交换机与 DLX 必须还在（V3 仍是这两个）
    assert "repopilot.events" in source
    assert "repopilot.events.dlx" in source
    # V3 的延迟重试拓扑必须真的在：少一个档位就等于少一次重试机会，
    # 而这种缺失在外表上只表现为"某些任务重试没发生"
    for required in ("repopilot.tasks", "repopilot.retry.wait.5s",
                     "repopilot.retry.wait.30s", "repopilot.retry.wait.120s"):
        assert required in source, f"V3 拓扑缺少 {required}"
