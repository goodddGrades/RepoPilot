#!/usr/bin/env python3
"""V1 重试拓扑的受控退役工具（四层拓扑 → 现在的拓扑）。

**为什么需要这个工具**
--------------------------------------------------------------------------------
V1 在 broker 侧维护了一套四层拓扑来实现指数退避：

    repopilot.events（业务）
      └─ 业务队列
           └─（消费者发布）repopilot.events.retry.v2  [retry.tN 合成键]
                └─ repopilot.retry.wait.t1/t2/t3      [x-message-ttl 等待]
                     └─（TTL 到期死信）repopilot.events.republish
                          └─ repopilot.retry.republish [等消费者重投]

V2 把以上**全部删除**，退避改由数据库 ``next_retry_at`` 表达。
V3 又把「队列级 TTL + 死信回流」装了回去，但**只装回有价值的那一层**：

    repopilot.retry.wait.5s / .30s / .120s
      └─（TTL 到期死信，x-dead-letter-routing-key 写死）repopilot.tasks

也就是说 V3 的 3 个等待队列是**在用**的，不在本工具的删除范围内。
本工具要清理的始终只有 V1 那一套：重试交换机 + t1/t2/t3 + 再发布交换机
+ 再发布队列——它们的名字与 V3 的 ``wait.5s/30s/120s`` 完全不同，
``KEPT_QUEUES`` 与 ``RETIRED_QUEUES`` 的交集在导入时就会硬失败（见 ``_assert_disjoint``），
避免"退役把生产在用的延迟队列一起删了"这种不可逆事故。

代码删掉之后，broker 上这些 V1 实体**仍然存在**——声明器不会删除它们，
因为自动删除会连带丢掉队列里尚未处理的消息。

**退役的核心原则：先保全，再校验，最后清理**
--------------------------------------------------------------------------------
与 V1 的迁移工具相同，本工具**强制**按三阶段执行，每步都有前置条件：

1. **drain（保全）**：把残留队列里的消息逐条取出，从消息体的
   ``eventType`` 字段恢复**投递键**（过 ``EVENT_ROUTES``），
   重新发布到 ``repopilot.events``；
   **确认成功后才 ACK**。任一条失败就**停止并放回**，绝不丢在原地。
2. **verify（校验）**：确认所有残留队列深度为 0。
3. **purge（清理）**：只有前两阶段都通过，才删除队列与交换机。

阶段之间有 ``--yes`` 之外的确认，因为删除是**不可逆**的。

**为什么用 eventType 而不是 x-original-routing-key**
--------------------------------------------------------------------------------
V1 的 topic 版本会把原 routing key 写进 ``x-original-routing-key`` 头，
但更早的 headers 版本（``repopilot.events.retry``）没有这个头。
从头恢复会漏掉那批消息，而**猜**一个 routing key 会把消息投给错误的队列
（消息不丢，但被错误的消费者处理，且看不出错）。

信封的 ``eventType`` 字段是唯一的权威来源，且永远存在。

**V3 起 eventType 不等于投递键**
--------------------------------------------------------------------------------
``run.ready`` 是**事件名**（写进信封、是契约的一部分），
V3 的**投递键**是 ``task.ready``（拓扑的一部分）。两者分开是 TTL 死信回流
逼出来的：``x-dead-letter-routing-key`` 只能写死一个字符串，
若主队列按事件名绑定，3 个档位就得为每种事件类型各绑一次键。

所以 drain 必须走 ``EVENT_ROUTES`` 这张映射表，原样 ``eventType`` 投出去
会让消息在主队列上**匹配不到任何绑定**、被 broker 退回（mandatory），
表现为"消息救回来了却一直失败"。

取不到 ``eventType`` 时才拒绝该条并报错，交人工判断——不猜。
``evaluation.ready`` 是特例：该事件类型随评测 Job 模型一起在 V3 删除，
残留的这类消息**没有目标队列**，重投出去只会变成死信，只能人工处置。

**幂等性**：重复执行安全。残留实体已不存在时 drain 与 purge 都会跳过；
``--verify-only`` 只报告不修改。

用法::

    # 只看现状，不改任何东西
    python tools/retire_retry_topology.py --verify-only

    # 分阶段执行，每步人工确认
    python tools/retire_retry_topology.py --phase drain
    python tools/retire_retry_topology.py --phase verify
    python tools/retire_retry_topology.py --phase purge

    # 无人值守（仅建议在已确认无积压时使用）
    python tools/retire_retry_topology.py --phase all --yes
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Iterable

import pika

HOST = os.environ.get("RABBIT_HOST", "127.0.0.1")
PORT = int(os.environ.get("RABBIT_PORT", "5672"))
USER = os.environ.get("RABBIT_USER", "repopilot")
PASSWORD = os.environ.get("RABBIT_PASSWORD", "repopilot_dev_pwd")
# 生产通常不用默认 vhost；测试也靠它做隔离。
VHOST = os.environ.get("RABBIT_VHOST", "/")

# 保留的拓扑（必须与 RabbitTopology / repopilot-worker/app/consumer.py 一致）。
EVENTS_EXCHANGE = "repopilot.events"
DLX_EXCHANGE = "repopilot.events.dlx"
KEPT_QUEUES = [
    # 主任务队列：V3 起一题一任务，执行与评测在同一个 Worker 调用里完成，
    # 所以 V1/V2 的 repopilot.run.ready 与 repopilot.evaluation.ready
    # 两个队列合并成了这一个。
    "repopilot.tasks",
    "repopilot.experiment.finished",
    # V3 的 3 档延迟重试等待队列：**在用**，不是待退役实体。
    # 只列出队列名，不列 t1/t2/t3 —— 那是 V1 的另一套命名。
    "repopilot.retry.wait.5s",
    "repopilot.retry.wait.30s",
    "repopilot.retry.wait.120s",
    "repopilot.events.dlq",
]

# 待退役的实体。硬编码而不从 Java 侧导入：
# 退役工具必须在**新代码已上线、旧常量已从源码删除**之后仍能运行。
RETIRED_QUEUES = [
    "repopilot.retry.republish",
    "repopilot.retry.wait.t1",
    "repopilot.retry.wait.t2",
    "repopilot.retry.wait.t3",
]
# 交换机顺序：先删没有队列绑定的，最后删可能有遗留 binding 的。
# queue_delete 会自动解除 binding，但显式顺序让日志更易读。
RETIRED_EXCHANGES = [
    "repopilot.events.republish",
    "repopilot.events.retry.v2",
    "repopilot.events.retry",       # 更早的 headers 版本
]


def _assert_disjoint() -> None:
    """待删除集合与保留集合不能相交。

    这不是形式主义：``RETIRED_QUEUES`` 里只要混进一个在用队列名，
    ``--phase purge`` 就会把它连同积压消息一起删掉，而退出码是 0。
    V3 恰好有两套长得很像的等待队列（V1 的 ``wait.t1`` 与 V3 的 ``wait.5s``），
    光靠人眼看名字是最不可靠的一环——所以让导入期直接炸。
    """
    clash = sorted(set(RETIRED_QUEUES) & set(KEPT_QUEUES))
    if clash:
        raise RuntimeError(
            f"退役名单与保留名单冲突：{clash}。"
            "出现在两边的队列会在 purge 阶段被删除，但它是生产在用的——请修正常量再运行。")


_assert_disjoint()

# 信封 eventType → **投递键**。
#
# V3 起两者不再相等：run.ready 是事件名，task.ready 才是投递键
# （见 RabbitTopology.routingKeyFor）。表里没有的事件类型一律不猜。
EVENT_ROUTES = {
    "run.ready": "task.ready",
    "run.finished": "run.finished",
    "experiment.finished": "experiment.finished",
}

# 契约里**曾经存在、现已删除**的事件类型。
# 单独列出来是为了让报错说清楚"这不是格式问题，是这个功能没了"——
# 只报"未知 eventType"会让人以为是消息损坏，然后反复重跑本工具。
RETIRED_EVENT_TYPES = {
    "evaluation.ready": "evaluation.ready 随评测 Job 模型在 V3 删除（评测并入 Run），"
                        "没有目标队列；重投出去只会变成死信",
}

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NEEDS_CONFIRM = 2

# drain 的最大轮次。
#
# 需要多轮是因为 wait 队列带 x-message-ttl：drain 过程中仍会有消息
# TTL 到期、死信进 republish 队列，于是"刚排空"的 republish 又变非空。
# 单轮肯定排不干净。上限防止死循环（例如某个队列持续被生产）。
MAX_DRAIN_ROUNDS = 10


def connect() -> Any:
    return pika.BlockingConnection(pika.ConnectionParameters(
        host=HOST, port=PORT,
        virtual_host=VHOST,
        credentials=pika.PlainCredentials(USER, PASSWORD),
    ))


def log(message: str) -> None:
    print(message, flush=True)


def err(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def queue_depth(channel: Any, queue: str) -> int:
    """队列深度；队列不存在时返回 -1。

    用 passive declare 探测存在性——这是协议层唯一可靠的方式。
    """
    try:
        return channel.queue_declare(queue=queue, passive=True).method.message_count
    except Exception:  # noqa: BLE001 - 队列不存在会抛 ChannelClosedByBroker
        return -1


def depth_of(queue: str) -> int:
    """换一条新连接读深度。

    一次 passive declare 失败会**关掉整个 channel**，所以每次探测都用
    独立连接，避免"上一轮 404 把后面所有探测都带崩"。
    """
    conn = connect()
    try:
        return queue_depth(conn.channel(), queue)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def exchange_exists(name: str) -> bool:
    conn = connect()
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


def routing_key_of(body: bytes) -> tuple[str | None, str]:
    """从消息体恢复**投递键**。

    返回 ``(routing_key_or_None, 说明)``。

    刻意**不看** ``x-original-routing-key`` 头：V1 更早的 headers 版本
    从来没写过这个头，靠它会让那批消息永远排不出来。
    ``eventType`` 是信封里的必填字段，是唯一权威来源；
    但它是**事件名**，不是投递键，必须过 ``EVENT_ROUTES``（V3 起两者不同）。
    """
    try:
        envelope = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"消息体不是合法 JSON（{exc}），无法判定目标队列"
    if not isinstance(envelope, dict):
        return None, "消息体不是 JSON 对象，无法判定目标队列"
    event_type = envelope.get("eventType")
    if not event_type or not isinstance(event_type, str):
        return None, "信封缺少 eventType，无法判定目标队列"
    if event_type in RETIRED_EVENT_TYPES:
        return None, RETIRED_EVENT_TYPES[event_type]
    routing_key = EVENT_ROUTES.get(event_type)
    if routing_key is None:
        return None, f"未知 eventType={event_type!r}，不猜目标队列"
    if routing_key == event_type:
        return routing_key, f"由 eventType 恢复投递键={routing_key}"
    return routing_key, (f"由 eventType={event_type} 恢复投递键={routing_key}"
                         "（V3 起事件名与投递键不同）")


def redeliver_one(channel: Any, queue: str) -> str:
    """从残留队列取一条、投回业务交换机，确认后才 ACK。

    返回 ``'retired'`` / ``'empty'`` / ``'failed'`` / ``'unresolved'``。

    ``unresolved`` 与 ``failed`` 的区别：
    * ``failed``：发布失败，消息已放回，**可重试**；
    * ``unresolved``：无法判定目标队列，消息已放回，**需要人工决定**。
      两者都不允许继续 purge——那正是这个工具存在的意义。
    """
    method, props, body = channel.basic_get(queue=queue, auto_ack=False)
    if method is None:
        return "empty"

    routing_key, note = routing_key_of(body)
    if routing_key is None:
        try:
            channel.basic_nack(method.delivery_tag, False, True)
        except Exception:  # noqa: BLE001
            pass
        err(f"[drain] {queue}: {note}；消息已放回原队列，需要人工处理")
        return "unresolved"

    headers = dict((props.headers or {}) if props else {})
    # 打标便于事后追溯"这条消息是被退役工具救回来的"，
    # 也便于排查"为什么它比别的消息晚到"。
    headers["x-retired-from-queue"] = queue

    try:
        channel.basic_publish(
            EVENTS_EXCHANGE, routing_key, body=body,
            properties=pika.BasicProperties(
                content_type=(props.content_type if props else None) or "application/json",
                delivery_mode=2,
                message_id=(props.message_id if props else None),
                correlation_id=(props.correlation_id if props else None),
                headers=headers),
            mandatory=True)
    except Exception as exc:  # noqa: BLE001
        # 发布失败**必须放回**：ACK 了就等于丢消息
        try:
            channel.basic_nack(method.delivery_tag, False, True)
        except Exception:  # noqa: BLE001
            pass
        err(f"[drain] {queue}: 投回业务交换机失败（消息已放回，未丢失）：{exc}")
        return "failed"

    # confirm 模式下 basic_publish 成功返回即代表已被 broker 接收；
    # 抛异常（含 UnroutableError）才是失败。
    channel.basic_ack(method.delivery_tag)
    return "retired"


def phase_drain(assume_yes: bool) -> int:
    log("=== 阶段 1/3：drain（把残留队列里的消息投回业务交换机）===")

    existing = [q for q in RETIRED_QUEUES if depth_of(q) >= 0]
    if not existing:
        log("  所有待退役队列都不存在，无需 drain。")
        return EXIT_OK

    total_before = sum(max(depth_of(q), 0) for q in existing)
    log(f"  待退役队列：{', '.join(existing)}；当前合计 {total_before} 条")

    if total_before > 0 and not assume_yes:
        answer = input(f"  确认把 {total_before} 条残留消息投回业务交换机？输入 yes 继续: ")
        if answer.strip().lower() != "yes":
            err("  用户取消，未做任何改动。")
            return EXIT_NEEDS_CONFIRM

    conn = connect()
    retired = 0
    failed = False
    unreadable = False
    try:
        channel = conn.channel()
        channel.confirm_delivery()
        for round_no in range(1, MAX_DRAIN_ROUNDS + 1):
            moved_this_round = 0
            for queue in existing:
                while True:
                    result = redeliver_one(channel, queue)
                    if result == "empty":
                        break
                    if result == "failed":
                        failed = True
                        break
                    if result == "unresolved":
                        unreadable = True
                        break
                    moved_this_round += 1
                    retired += 1
                if failed or unreadable:
                    break
            if failed or unreadable:
                break
            if moved_this_round == 0:
                break
            log(f"  第 {round_no} 轮投回 {moved_this_round} 条"
                f"（wait 队列的 TTL 会持续把消息送进 republish，需要多轮）")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    if failed:
        err("\ndrain 阶段失败：有消息未能投回业务交换机。"
            "**没有删除任何实体**，修复后重跑本工具即可继续。")
        return EXIT_FAILED

    if unreadable:
        err("\ndrain 阶段中止：有消息无法判定目标队列（见上面的原因）。"
            "**没有删除任何实体**。请人工处理这些消息后重跑——"
            "猜一个 routing key 会把消息投给错误的消费者，比不投更糟。")
        return EXIT_FAILED

    log(f"\ndrain 完成：共投回 {retired} 条。"
        f"它们会像新事件一样被消费者处理（Inbox 去重保证不会重复产生副作用）。")
    return EXIT_OK


def phase_verify() -> int:
    log("=== 阶段 2/3：verify（确认残留队列已排空、保留拓扑仍在）===")
    ok = True

    for queue in RETIRED_QUEUES:
        depth = depth_of(queue)
        if depth < 0:
            log(f"  [OK] {queue}: 已不存在")
        elif depth == 0:
            log(f"  [OK] {queue}: 深度 0")
        else:
            log(f"  [FAIL] {queue}: 仍有 {depth} 条未投回")
            ok = False

    for queue in KEPT_QUEUES:
        depth = depth_of(queue)
        if depth < 0:
            log(f"  [FAIL] {queue} 不存在：这是保留队列，缺失说明拓扑没声明上")
            ok = False
        else:
            log(f"  [OK] {queue}: 深度 {depth}（保留队列）")

    for exchange in (EVENTS_EXCHANGE, DLX_EXCHANGE):
        if exchange_exists(exchange):
            log(f"  [OK] {exchange}: 存在（保留交换机）")
        else:
            log(f"  [FAIL] {exchange} 不存在：这是保留交换机，缺失说明拓扑没声明上")
            ok = False

    log("")
    if ok:
        log("verify 通过：残留队列已排空，保留拓扑就位，可以执行 purge。")
    else:
        err("verify 未通过：**不要执行 purge**，否则会删掉仍带消息的队列。")
    return EXIT_OK if ok else EXIT_FAILED


def phase_purge(assume_yes: bool) -> int:
    log("=== 阶段 3/3：purge（删除残留队列与交换机）===")

    # **purge 前必须重新检查深度**，不信任"上一次 verify 通过"。
    # 两次执行之间可能有新消息进来（例如旧实例还在跑），
    # 而删除带消息的队列是静默丢消息。
    blocked: list[str] = []
    for queue in RETIRED_QUEUES:
        depth = depth_of(queue)
        if depth > 0:
            blocked.append(f"{queue}（{depth} 条）")
    if blocked:
        err("  以下队列仍有消息，拒绝执行 purge：")
        for item in blocked:
            err(f"    - {item}")
        err("  请先跑 --phase drain 把它们投回业务交换机。")
        return EXIT_FAILED

    if not assume_yes:
        answer = input(
            f"  确认删除队列 {RETIRED_QUEUES} 与交换机 {RETIRED_EXCHANGES}？"
            "此操作不可逆，输入 yes 继续: ")
        if answer.strip().lower() != "yes":
            err("  用户取消，未做任何改动。")
            return EXIT_NEEDS_CONFIRM

    removed_queues: list[str] = []
    removed_exchanges: list[str] = []

    # 先删队列：queue_delete 会自动解除它们与交换机的 binding，
    # 这样删交换机时不会因为"还有绑定"而留下半删状态。
    for queue in RETIRED_QUEUES:
        conn = connect()
        try:
            channel = conn.channel()
            channel.queue_delete(queue=queue)
            removed_queues.append(queue)
            log(f"  已删除队列 {queue}")
        except Exception as exc:  # noqa: BLE001
            depth = depth_of(queue)
            if depth < 0:
                log(f"  {queue}: 已不存在，跳过")
            else:
                err(f"  删除队列 {queue} 失败：{exc}")
                return EXIT_FAILED
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    for exchange in RETIRED_EXCHANGES:
        conn = connect()
        try:
            channel = conn.channel()
            channel.exchange_delete(exchange=exchange)
            removed_exchanges.append(exchange)
            log(f"  已删除交换机 {exchange}")
        except Exception as exc:  # noqa: BLE001
            if not exchange_exists(exchange):
                log(f"  {exchange}: 已不存在，跳过")
            else:
                err(f"  删除交换机 {exchange} 失败：{exc}")
                return EXIT_FAILED
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    log(f"\npurge 完成：删除 {len(removed_queues)} 个队列、"
        f"{len(removed_exchanges)} 个交换机。")
    log("broker 上现在只剩 V3 拓扑：主任务队列 + 3 档 TTL 等待队列 + 留档队列 + DLX/DLQ。")
    return EXIT_OK


def phase_report() -> int:
    """只读报告：现存的全部队列与交换机，以及各自是否保留。"""
    log("=== 现状报告（只读，不做任何修改）===")

    log("\n-- 待退役实体 --")
    any_left = False
    for queue in RETIRED_QUEUES:
        depth = depth_of(queue)
        if depth < 0:
            log(f"  {queue}: 不存在")
        else:
            any_left = True
            log(f"  {queue}: 深度 {depth}  ← 待退役")
    for exchange in RETIRED_EXCHANGES:
        if exchange_exists(exchange):
            any_left = True
            log(f"  {exchange}: 存在  ← 待退役")
    if not any_left:
        log("  （无）已全部退役")

    log("\n-- 保留实体 --")
    for queue in KEPT_QUEUES:
        depth = depth_of(queue)
        if depth < 0:
            log(f"  [MISSING] {queue}")
        else:
            log(f"  {queue}: 深度 {depth}")
    for exchange in (EVENTS_EXCHANGE, DLX_EXCHANGE):
        log(f"  {exchange}: {'存在' if exchange_exists(exchange) else '[MISSING]'}")

    log("")
    return EXIT_OK


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="V1 重试拓扑的受控退役（drain → verify → purge）")
    parser.add_argument("--phase",
                        choices=["drain", "verify", "purge", "all", "report"],
                        default="report",
                        help="要执行的阶段；report 只读")
    parser.add_argument("--verify-only", action="store_true",
                        help="等价于 --phase report")
    parser.add_argument("--yes", action="store_true",
                        help="跳过人工确认（仅建议在已确认无积压时使用）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.verify_only:
        return phase_report()

    if args.phase == "report":
        return phase_report()
    if args.phase == "drain":
        return phase_drain(args.yes)
    if args.phase == "verify":
        return phase_verify()
    if args.phase == "purge":
        return phase_purge(args.yes)

    # all：严格按顺序，任何一步没通过就停下
    for step in (phase_drain, lambda _y: phase_verify(), phase_purge):
        code = step(args.yes)
        if code != EXIT_OK:
            err(f"\n阶段失败，停止后续步骤（exit={code}）。")
            return code
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
