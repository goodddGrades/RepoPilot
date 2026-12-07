"""把「可重试失败」投进对应的 TTL 等待队列（V3 Phase 2）。

**这一步不是可靠性必需的**，理解这点才能理解为什么这里所有异常都只记日志：

* 重试的权威时间点在数据库 ``evaluation_runs.retry_not_before``，
  后端在 ``/fail`` 的同一事务里把它写成「现在 + 档位延迟 + 保护余量」。
* 这里的消息只是**提前叫醒**。它丢了，``RunMaintenanceScheduler`` 会在
  保护余量到点后重新投一条 ``task.ready``——最坏情况是多等一个巡逻周期。
* 所以投递失败不该让 Worker 崩掉，也不该让任务判失败。反过来，
  如果把它当必需步骤（失败就抛），就等于把"加速器坏了"升级成"任务做不了"。

为什么由 Worker 投而不是后端写 Outbox
--------------------------------------

后端在 ``/fail`` 事务里写一条带档位信息的 Outbox 也是可行的，但那要往
``outbox_events`` 加一列"投递档位"，或者扩展事件类型枚举。而 Worker 本来就
连着 broker（它在消费），发一条消息的边际成本接近零，且回执里已经拿到了
后端算好的 ``retryRoutingKey``——路由决策只有一处（Java 的 ``RabbitTopology``），
Worker 只负责照抄。

消息为什么还要带完整信封
------------------------

消费者把消息当**触发器**，靠信封里的 ``runId`` 去库里抢占，而不是把任务内容
塞进消息体。所以这里构造的是最小但合法的信封：字段缺失会让消费者按契约错误
reject 进 DLQ，而这条消息本来只是"叫醒"，没必要为它造一个死信。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any

from app.common.logging import get_logger

log = get_logger("app.retry_publisher")

# 与 Java 侧 RabbitTopology.EVENTS_EXCHANGE 一致。
EVENTS_EXCHANGE = "repopilot.events"
HEADER_RETRY_TIER = "x-retry-tier"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class RetryPublisher:
    """延迟重试消息发布器（懒连接，失败只记日志）。

    一个进程一个实例：``pika.BlockingConnection`` 不是线程安全的，
    而 poller 的失败回传可能来自多个执行线程，所以用锁串行化。
    串行化的代价可以接受——只有当 Worker 真的失败时才会走到这里。
    """

    def __init__(self, settings: Any) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._connection: Any = None
        self._channel: Any = None

    # ------------------------------------------------------------------ 对外

    def publish(self, run_id: str, routing_key: str, tier: int) -> bool:
        """投一条延迟唤醒。返回是否真的投出去了（供测试与日志用）。

        不抛异常：调用方在失败回传路径上，那里再抛一次只会把
        "任务已经记下重试"变成"Worker 崩了"。
        """
        if not routing_key:
            # 后端没给键就是"这一轮不排延迟"（比如纯评测重评失败）
            return False
        if not run_id:
            log.warning("延迟重试缺少 runId，跳过投递（档位 %s）", tier)
            return False
        try:
            with self._lock:
                channel = self._ensure_channel()
                channel.basic_publish(
                    exchange=EVENTS_EXCHANGE,
                    routing_key=routing_key,
                    body=json.dumps(self._envelope(run_id), ensure_ascii=False).encode("utf-8"),
                    properties=self._properties(tier),
                    mandatory=True,
                )
            log.info("已投递延迟重试 run=%s 档位=%s key=%s", run_id, tier, routing_key)
            return True
        except Exception as exc:  # noqa: BLE001 - 见模块文档：这不是必需路径
            # 连接坏了要重建，否则后面每次投递都会撞同一个坏连接
            self._reset()
            log.warning("投递延迟重试失败（run=%s 档位=%s）：%s；"
                        "数据库 retry_not_before 仍是权威时间点，后端巡逻会补投",
                        run_id, tier, exc)
            return False

    def close(self) -> None:
        with self._lock:
            self._reset()

    # ------------------------------------------------------------------ 内部

    def _envelope(self, run_id: str) -> dict[str, Any]:
        """最小合法信封：消费者只读 aggregateId/runId 去抢占。"""
        return {
            "schemaVersion": 1,
            "eventId": _ulid_like(),
            "eventType": "run.ready",
            "occurredAt": _now_iso(),
            "aggregateType": "RUN",
            "aggregateId": run_id,
            # correlationId 缺省回落到聚合自身，与 Java 侧 OutboxWriter 一致：
            # 排查时"这条消息因为什么发生"必须始终有答案。
            "correlationId": run_id,
            "payload": {"runId": run_id},
        }

    def _properties(self, tier: int) -> Any:
        import pika

        return pika.BasicProperties(
            delivery_mode=2,  # persistent：broker 重启后消息还在
            content_type="application/json",
            headers={HEADER_RETRY_TIER: int(tier)},
        )

    def _ensure_channel(self) -> Any:
        import pika

        if self._channel is not None and getattr(self._connection, "is_open", False):
            return self._channel
        self._reset()
        params = pika.ConnectionParameters(
            host=self._settings.rabbitmq_host,
            port=self._settings.rabbitmq_port,
            credentials=pika.PlainCredentials(
                self._settings.rabbitmq_user, self._settings.rabbitmq_password
            ),
            virtual_host=self._settings.rabbitmq_vhost,
            heartbeat=int(self._settings.rabbitmq_heartbeat),
            blocked_connection_timeout=30,
            connection_attempts=1,
            retry_delay=0,
        )
        self._connection = pika.BlockingConnection(params)
        channel = self._connection.channel()
        # 开 confirm 才能信任"投出去了"：basic_publish 只是写进本地缓冲，
        # 连接在这之前断掉的话消息其实没到 broker。
        channel.confirm_delivery()
        self._channel = channel
        return channel

    def _reset(self) -> None:
        connection, self._connection, self._channel = self._connection, None, None
        if connection is not None:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响后续重建
                pass


def _ulid_like() -> str:
    """生成一个 26 位 Crockford Base32 的 ULID 形态字符串。

    不引入第三方 ulid 包（Worker 依赖面被锁定）：消费者只把 eventId 当去重键，
    只要**足够唯一且与后端信封长度形态一致**即可。用时间戳 + 随机数拼装。
    """
    import os
    import time

    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    value = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10), "big")
    chars = []
    for _ in range(26):
        chars.append(alphabet[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))
