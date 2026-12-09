"""RabbitMQ 消费者：把消息当作"该干活了"的唤醒信号（TASK-013，V2 精简）。

设计核心：**消息不是任务，任务在后端数据库里。**

这条决定决定了整个模块的形状，必须先说清楚：

* ``run.ready`` 消息里只有一个 ``runId``。它**不携带**能力声明、租约令牌、
  超时配置、轨迹读取契约——真正的任务输入只有 ``/internal/v1/work/claim-one``
  （按 ID 点名抢占）或 ``/internal/v1/work/claim``（扫批领取）能给。
* 所以消费消息之后**不能**按消息内容直接执行，而是用消息去触发一次
  ``claim``：谁抢到任务、给什么租约、能领几个，全由后端按能力竞争决定。
* 这带来三个直接好处：
  1. **不可能双重执行**。同一任务永远只被一个 claim 拿到，
     即便同一条消息被投递两次、或消息与轮询同时触发。
  2. **不需要信任消息**。消息里的 runId 可能已过期、已取消、已分配给别人；
     claim 会按状态机过滤，Worker 无需自己判断。
  3. **降级天然可用**。消息丢了只是慢一个轮询周期，任务不会被"卡住"。

**ACK 时机**：唤醒已交给执行线程之后才 ACK。
ACK 表达的是"这条唤醒已经被可靠接住"，**不是**"任务已经执行完"：

* 任务本身在数据库里，由 claim + 租约决定谁执行；消息只是触发器。
* 执行线程已停止 → 交接失败 → 不 ACK，连接关闭后由 broker 重投。
* 本地待执行队列已满 → 交接失败 → 不 ACK，靠 ``prefetch=1`` 形成背压。
* 极端情况：ACK 之后进程被强杀，这次唤醒没被执行——任务仍是 QUEUED，
  ``WORKER_AUTOSTART=true``（默认）时由轮询兜底领走。

**长任务不占用消费者**：``on_wakeup`` 只把 ``(kind, id)`` 投进本地队列就返回，
真正的 Agent Run 由 ``runtime`` 里**唯一的执行线程**串行跑。
因此 ``prefetch=1`` 也不会让一个跑十分钟的任务把连接堵住——
消息在回调里几百微秒就处理完（解析 + 入队 + ACK）。

**不再有 Inbox 登记**（V2 Step 1）：原实现每条消息都会先
``POST /internal/v1/notifications/accept`` 写一条 ``inbox_events``，用来做
去重、版本校验、异内容检测。现在这条路删掉了：

* **去重不需要它**：去重的目的是"重放不产生重复副作用"，而副作用入口是 claim。
  claim-one 的条件更新天然跨进程互斥——同一条消息第二次来，任务已有
  ``active_attempt_id``，UPDATE 影响 0 行、返回 409，副作用不会发生第二次。
  把去重放在副作用入口，比放在消息入口更可靠。
* **版本校验不需要它**：``validate_envelope`` 在本地已经做了同一份校验
  （Worker 与后端共用 ``docs/architecture/05-event-contract.md`` 的字段定义）。
* **异内容检测的代价高于收益**：它需要一次 HTTP 往返，且写在 claim **之前**——
  后端抖一下，这条唤醒就变成"待重试"，而任务其实还在数据库里好好等着。

删掉之后留下的**唯一**代价是：同一条消息重复投递会多一次 409 往返。
那次往返发生在执行线程里，不占消费回调，也不产生副作用。

失败分类与结局（V2 只剩两种）
------------------------------

* **不可重试**（契约错误：非法 JSON、缺字段、未知版本）→
  ``basic_reject(requeue=False)``，由业务队列的 DLX 送进 DLQ。
  重投一万次结果一样，继续重试只是让坏消息在队列里空转；
  而"ACK 掉当没发生"会让坏消息彻底失去证据，排障时无从下手。

* **可重试**（基础设施错误：后端暂时不可用、依赖抖动）→ **直接 ACK**，
  计入 ``deferred``。退避**不在这里做**：
  任务的权威状态在后端数据库，``evaluation_runs.next_retry_at``
  才是"下次什么时候重试"的唯一答案，
  由 ``WorkService.maintain()`` 在退避到点时重新发出 ``*_ready`` 事件。
  这条唤醒丢了，任务最坏情况是慢一个扫描周期，不会消失。

V2 删掉了什么，以及为什么
--------------------------

V1 在 broker 侧维护了一套四层拓扑来实现指数退避：

    业务队列 → retry.v2 交换机（retry.tN 合成键）→ 3 个带 x-message-ttl 的
    等待队列 → TTL 到期死信到 republish 交换机 → 再发布队列 →
    消费者读 x-original-routing-key 复原 key 后重投业务交换机

它还带着两处实测踩出来的坑：``headers`` + ``x-match=all`` 会**忽略
``x-`` 前缀的绑定字段**（于是分档完全失效，详见
``docs/reviews/task-013-amqp-facts.md``），以及再发布**必须走 confirm 才能
ACK** 的脆弱顺序。

V2 全部删除，理由：

1. **两套退避时钟会打架**。数据库里已经有 ``next_retry_at``，
   broker 里再有一套 TTL，运维想回答"这条任务下次什么时候重试"
   得同时看两个互相独立的时间。
2. **队列 TTL 无法按失败原因区分**。所有进同一档的消息等一样久；
   而数据库字段可以按错误码算出不同的退避时长。
3. **消息本来就不需要保住**。它是唤醒信号不是任务，
   丢一条只是慢一个周期——这正是"MQ 是加速器、数据库扫描是恢复通道"的含义。
   为一条可丢的信号维护 3 个队列 + 2 个交换机 + 1 个再发布队列并不划算。
4. **少一处必须正确的失败路径**。"发布成功但 ACK 前崩溃"这种顺序依赖
   只有靠 confirm 才能兜住，而 confirm 通道本身又会因为未决 confirm
   串到下一条消息。删掉发布动作，这类失败模式直接不存在。

**死信队列保留**：它是契约错误的唯一留证处。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from app.common.logging import get_logger

log = get_logger("app.consumer")

# 与 Java 侧 RabbitTopology 保持一致的常量。
# 这里的重复定义是刻意的：Worker 是独立进程，不能依赖 Java 侧的类。
# 两侧的测试都断言这些值一致，改动时必须同步。
EVENTS_EXCHANGE = "repopilot.events"
DLX_EXCHANGE = "repopilot.events.dlx"


class ConsumerError(Exception):
    """消费失败。

    ``retryable`` 决定消息去向：可重试的 ACK 掉（退避交给数据库），
    不可重试的进死信队列。区分两者是为了避免"契约错误被无限重投"——
    一条 schema 不认识的消息，重投一万次也不会变合法。
    """

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class ConsumeSummary:
    """一轮消费的结果，供健康接口与测试断言。

    计数不变式：``delivered == acked + dead_lettered + reject_failed + held``。

    **V2 起没有 ``retried`` 与 ``republished``**：broker 侧退避拓扑已删除，
    一条消息投递进来只有 ACK、进 DLQ、拒绝失败、被背压扣住这四种结局。
    四种结局让等式闭合，不需要"重试"这个中间态。

    ``held`` 是 V2 Step 1 引入的：本地待执行队列满时消费者**故意不 ACK**
    （消息留在 unacked，prefetch 会让 broker 停止继续投递）。
    这是唯一能同时满足"不丢唤醒"和"不把任务堆在内存里干等"的做法，
    但它确实是一个没有结论的结局，必须自己占一个格子——
    否则等式不闭合，"delivered 比结局之和大"会被误读成计数器写漏了。

    ``deferred`` 与 ``wakeups`` / ``duplicates`` 一样**不参与等式**：
    它是 ``acked`` 的<b>子集</b>（失败但已 ACK 的那部分），
    单列出来是因为"ACK 了但没干活"必须在观测上可见——
    否则后端不可用导致的唤醒丢弃会伪装成一切正常。

    ``duplicates`` 自 V2 Step 1 起**恒为 0**：消费者不再写 Inbox，
    去重改由 claim-one 的条件更新承担（第二次抢占影响 0 行 → 409）。
    字段保留是为了上报结构稳定，以及"接上新去重源"时不必再改协议。
    """

    delivered: int = 0
    processed: int = 0
    acked: int = 0
    dead_lettered: int = 0
    # 交给执行线程的唤醒次数。
    #
    # **不是"领到几个任务"**：领取发生在执行线程里，消息通道看不到，
    # 也不该看到——在回调里 claim 会给任务一个租约，排队等待期间就会过期。
    wakeups: int = 0
    # V2 Step 1 起恒为 0（消费者不再写 Inbox），保留字段仅为上报结构稳定。
    duplicates: int = 0
    # 可重试失败但已 ACK 的条数（``acked`` 的子集，不参与不变式）。
    #
    # 这些唤醒没有产生任何执行：后端当时不可用，登记没成功。
    # 任务仍由数据库的 next_retry_at + WorkService.maintain() 兜底，
    # 所以 ACK 是安全的；但必须单列计数，否则"丢了多少次唤醒"无从得知。
    deferred: int = 0
    # 拒绝动作本身失败（连接已断、签名不匹配等）。消息停留在未确认状态，
    # 连接关闭后由 broker 重投。不单独计数的话，它会伪装成"已处理"。
    reject_failed: int = 0
    # 因本地队列已满而**故意不确认**的条数（背压）。
    #
    # 与 ``reject_failed`` 的区别：那个是"想拒绝但拒绝了失败"，
    # 这个是"主动选择先不结论"。两者都让消息留在 unacked，
    # 但一个是故障、一个是设计，混在一起会让背压看起来像事故。
    held: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "delivered": self.delivered,
            "processed": self.processed,
            "acked": self.acked,
            "deadLettered": self.dead_lettered,
            "wakeups": self.wakeups,
            "duplicates": self.duplicates,
            "deferred": self.deferred,
            "rejectFailed": self.reject_failed,
            "held": self.held,
            "errorCount": len(self.errors),
            "errors": self.errors[:10],
        }


def decode_envelope(body: bytes) -> dict[str, Any]:
    """把消息体解析成事件信封。

    解析失败算**不可重试**：同一段字节重投一万次结果一样。
    这类消息必须进死信队列让人来看，而不是在队列里空转。
    """
    try:
        envelope = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConsumerError(f"消息体不是合法 JSON: {exc}", retryable=False) from exc
    if not isinstance(envelope, dict):
        raise ConsumerError("消息体不是 JSON 对象", retryable=False)
    return envelope


def validate_envelope(envelope: dict[str, Any]) -> None:
    """按事件契约校验信封的**结构性**字段。

    刻意不校验业务内容（runId 是否真的存在、任务是否已完成）：
    那是后端状态机的事，在这里重做一遍只会产生第二套真相。
    """
    required = ("schemaVersion", "eventId", "eventType", "aggregateId")
    missing = [name for name in required if not envelope.get(name)]
    if missing:
        raise ConsumerError(f"信封缺少必填字段: {', '.join(missing)}", retryable=False)
    # schemaVersion 未知 = 生产者升级了而本 Worker 没跟上，是部署问题不是数据问题；
    # 但重投当前进程也不会变好，所以仍按不可重试处理，由人决定是否升级 Worker。
    if envelope["schemaVersion"] != 1:
        raise ConsumerError(
            f"不支持的信封版本 {envelope['schemaVersion']}，本 Worker 只支持 1",
            retryable=False)


def resolve_target(envelope: dict[str, Any]) -> tuple[str | None, str | None]:
    """从信封里解出消息点名的任务：``(kind, id)``。

    这是 V2 "按 ID 抢占"的入口数据来源。信封的 ``eventType`` 决定 kind，
    ``payload`` 里的业务 ID 决定 id——两者都是契约里的必填/约定字段，
    不需要额外查库就能知道"这条消息想让谁干活"。

    **解不出来时返回 ``(None, None)``，不是错误**：
    ``experiment.finished`` 这类事件本来就不点名任何任务
    （它只是"某个实验收口了，去扫一遍"），此时退回扫库兜底。
    把"不点名"当成契约错误会让正常事件进死信。

    **V3：``evaluation.ready`` 已退役**。一题一任务之后，评测不再有独立的唤醒链，
    所以这里不再解析出 ``("EVALUATION", jobId)``。旧消息如果还在队列里被投递进来，
    会落到"不点名"分支去扫库——那条 Run 早已被处理掉，扫库只会扫到空。
    把它当成契约错误拒进死信反而是错的：它是**历史上合法**的事件，
    只是现在的系统里已经没有对应的任务。

    为什么不用路由键推断 kind：投递键 ``task.ready`` 是**拓扑**概念
    （3 档延迟队列到期后也回流到同一个键），而队列名（``repopilot.tasks``）
    与 kind（``RUN``）不是同一个概念，混用迟早会漂移。
    """
    event_type = envelope.get("eventType")
    payload = envelope.get("payload")
    if not isinstance(payload, dict):
        return None, None
    if event_type in ("run.ready", "run.finished"):
        run_id = payload.get("runId")
        return ("RUN", run_id) if run_id else (None, None)
    return None, None


class RabbitConsumer:
    """在后台线程里消费 RabbitMQ 队列，每条消息触发一次领取。

    依赖 ``pika``。该库是同步的，所以放在独立线程里跑；
    消息处理（``on_message``）本身是同步的，符合 pika 的用法。
    """

    def __init__(self, settings: Any, on_wakeup: Callable[..., Any],
                 report_stats: Callable[[dict[str, int]], Any] | None = None) -> None:
        self.settings = settings
        # 唤醒回调。签名是 ``on_wakeup(kind, task_id)``，**两个参数可为 None**：
        #
        # * ``(kind, task_id)`` 不为空 → 执行线程拿这个 ID 去点名抢占，
        #   不用扫全表（V2 的按 ID claim-one）；
        # * 两个都是 None → 该事件不点名任何任务（如 ``experiment.finished``），
        #   退回扫库兜底。
        #
        # 返回值 ``False`` 表示**本地队列已满**，此时消费者不 ACK 以形成背压。
        # 返回值 ``None``/其它视为接住。
        self.on_wakeup = on_wakeup
        # 消费统计上报回调。默认 None 时不上报（仅用于纯协议测试）。
        # 上报失败绝不冒泡：统计是观测手段，不该把业务处理带崩。
        self.report_stats = report_stats
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.last_summary: ConsumeSummary | None = None
        self.connected = False
        # 当前连接：``release_held`` 需要它把"重试"调度回消费线程
        # （``add_callback_threadsafe`` 是 pika 给 BlockingConnection 的跨线程入口）。
        self._connection: Any = None
        # 因背压被扣下（未 ACK）的那条消息：(delivery_tag, channel, kind, task_id)。
        #
        # **必须记住它**。留着不 ACK 只是"让 broker 别再投新的"，
        # 但 broker 不会因为窗口空了就把这条 unacked 的消息重投给同一个消费者——
        # 它在等 ACK。prefetch=1 时那个唯一窗口被它占死，本地队列又已经空了，
        # 于是 Worker 进入"活着但不干活"的状态：队列里几百条 ready、一条 unacked、
        # 日志一行不再输出。实测就卡在这里（2026-12-09 端到端实验）。
        self._held: tuple[Any, Any, str, str] | None = None
        self._lock = threading.Lock()
        # 累计计数：last_summary 只描述最近一轮，重启与多轮之间无法对账。
        # 累计值存在这里，每轮结束时与后一轮的差值上报给后端。
        self._totals = ConsumeSummary()
        # 已成功上报的累计值：用来算增量。
        # 上报失败时**不推进**它，于是下一轮会把同一批计数再报一次——
        # 宁可后端多计一次（幂等性由"这是计数不是状态"消化），
        # 也不要少计（少计会让"处理了多少"对不上账）。
        self._reported: dict[str, int] = {
            "delivered": 0, "processed": 0, "acked": 0,
            "deadLettered": 0, "wakeups": 0, "duplicates": 0,
            "deferred": 0, "rejectFailed": 0, "held": 0,
        }

    # ------------------------------------------------------------------ 生命周期

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="rabbit-consumer", daemon=True)
        self._thread.start()
        log.info(
            "RabbitMQ 消费者已启动 queue=%s prefetch=%d",
            self.settings.rabbitmq_queue,
            self.settings.rabbitmq_prefetch,
        )

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, Any]:
        summary = self.last_summary.as_dict() if self.last_summary else None
        with self._lock:
            totals = self._totals.as_dict()
        return {
            "enabled": self.settings.rabbitmq_enabled,
            "connected": self.connected,
            "running": self.running,
            "queue": self.settings.rabbitmq_queue,
            "prefetch": self.settings.rabbitmq_prefetch,
            "lastSummary": summary,
            # 累计值：lastSummary 只描述最近一轮，多轮之间无法对账。
            # 排障时要问的是"这个进程一共处理了多少"，不是"上一轮处理了多少"。
            "totals": totals,
        }

    # ------------------------------------------------------------------ 主循环

    def _loop(self) -> None:
        """连接、订阅、消费，断线后退避重连。

        退避是必需的：broker 宕机期间如果立刻重连，会打空 CPU 并在 broker
        恢复的瞬间被大量连接打垮。1~30 秒的指数退避 + 抖动让重连变成温和探测。
        """
        attempt = 0
        while not self._stop.is_set():
            try:
                self._consume_once()
                attempt = 0
            except Exception as exc:  # noqa: BLE001 - 连接层任何异常都要能自愈
                self.connected = False
                if self._stop.is_set():
                    return
                attempt += 1
                delay = min(2 ** min(attempt, 5), 30)
                log.warning("RabbitMQ 消费中断（第 %d 次），%.0fs 后重连: %s", attempt, delay, exc)
                if self._stop.wait(delay):
                    return

    def _consume_once(self) -> None:
        import pika  # 延迟导入：未启用 RabbitMQ 时不必安装该依赖

        params = pika.ConnectionParameters(
            host=self.settings.rabbitmq_host,
            port=self.settings.rabbitmq_port,
            credentials=pika.PlainCredentials(
                self.settings.rabbitmq_user, self.settings.rabbitmq_password
            ),
            virtual_host=self.settings.rabbitmq_vhost,
            heartbeat=int(self.settings.rabbitmq_heartbeat),
            blocked_connection_timeout=30,
            # 连接风暴时优先复用而不是新建，防止 broker 被自己的重连打垮
            connection_attempts=1,
            retry_delay=0,
        )
        connection = pika.BlockingConnection(params)
        with self._lock:
            self._connection = connection
        try:
            channel = connection.channel()
            # prefetch=1：未处理的消息留在 broker，进程崩溃后自动回到队列。
            # prefetch 拉高只会让消息在客户端排队，断连时一起丢失。
            channel.basic_qos(prefetch_count=self.settings.rabbitmq_prefetch)
            # **本 channel 不开 confirm_delivery()**：消费侧只 ACK/reject。
            #
            # V3 之后 Worker 确实会发布消息（把可重试失败投进 TTL 等待队列），
            # 但那是 :mod:`app.retry_publisher` 用**独立连接**做的，不复用这条消费
            # channel。理由：confirm 是 channel 级状态，在消费 channel 上开它会让
            # "未决 confirm"与"未决 ACK"混在同一个 select 循环里，而消费侧
            # 一旦阻塞等 confirm 就可能卡住整个 prefetch 窗口。
            #
            # 历史上 V1 在这里开过 confirm，是因为它要在回调里把失败消息重发到
            # 重试交换机，且 mandatory=True 的投递只有 confirm 模式才会抛
            # UnroutableError（否则无 binding 的消息会被 broker 静默丢弃，
            # 而原件已被 ACK）。那条路径已经挪到独立 publisher 里去了。
            channel.basic_consume(
                queue=self.settings.rabbitmq_queue,
                on_message_callback=self._on_message,
                auto_ack=False,
            )
            self.connected = True
            log.info("已订阅队列 %s（manual ack, prefetch=%d）",
                     self.settings.rabbitmq_queue, self.settings.rabbitmq_prefetch)
            while not self._stop.is_set():
                # timeout 让 stop() 能及时生效：没有它，pika 会一直阻塞在 IO 上
                connection.process_data_events(time_limit=1.0)
        finally:
            self.connected = False
            with self._lock:
                # 连接断了，扣下的那条消息随 channel 一起失效；broker 会把它重投。
                # 这里不清掉的话，下一次"腾空"会去 ACK 一个已经作废的 tag。
                self._held = None
                self._connection = None
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - 关闭失败无需再处理
                pass

    # ------------------------------------------------------------------ 单条消息

    def _on_message(self, channel: Any, method: Any, properties: Any, body: bytes) -> None:
        summary = ConsumeSummary(delivered=1)
        try:
            self._handle(channel, method, properties, body, summary)
        finally:
            with self._lock:
                self.last_summary = summary
                self._accumulate(summary)
            self._flush_stats()

    def _accumulate(self, summary: ConsumeSummary) -> None:
        """把本轮计数累加到累计值里（调用方持有锁）。"""
        totals = self._totals
        totals.delivered += summary.delivered
        totals.processed += summary.processed
        totals.acked += summary.acked
        totals.dead_lettered += summary.dead_lettered
        totals.wakeups += summary.wakeups
        totals.duplicates += summary.duplicates
        totals.deferred += summary.deferred
        totals.reject_failed += summary.reject_failed
        totals.held += summary.held

    def _flush_stats(self) -> None:
        """把累计计数的变化量上报给后端。

        **上报的是增量而不是累计值**：后端把多次上报累加。
        传累计值的话，进程重启会让后端计数倒退——
        一个会倒退的计数器比没有计数器更危险，因为它看起来是对的。

        **失败绝不冒泡**：统计上报失败只记日志。观测手段坏了
        不该让业务处理跟着坏。
        """
        if self.report_stats is None:
            return
        with self._lock:
            totals = self._totals
            delta = {
                "delivered": totals.delivered - self._reported["delivered"],
                "processed": totals.processed - self._reported["processed"],
                "acked": totals.acked - self._reported["acked"],
                "deadLettered": totals.dead_lettered - self._reported["deadLettered"],
                "wakeups": totals.wakeups - self._reported["wakeups"],
                "duplicates": totals.duplicates - self._reported["duplicates"],
                "deferred": totals.deferred - self._reported["deferred"],
                "rejectFailed": totals.reject_failed - self._reported["rejectFailed"],
                "held": totals.held - self._reported["held"],
            }
            if not any(delta.values()):
                return
            try:
                self.report_stats(delta)
            except Exception as exc:  # noqa: BLE001 - 上报失败不影响业务
                log.warning("消费统计上报失败（不影响消费）: %s", exc)
                return
            for key, value in delta.items():
                self._reported[key] += value

    def _handle(self, channel: Any, method: Any, properties: Any, body: bytes,
                summary: ConsumeSummary) -> None:
        """处理单条消息并决定 ACK / 进死信。"""
        try:
            envelope = decode_envelope(body)
            validate_envelope(envelope)
            summary.processed += 1
            log.info("收到事件 %s (%s)", envelope["eventType"], envelope["eventId"])

            # 第一步：把"这条消息想让谁干活"交给执行线程，立即返回。
            #
            # **这里刻意不执行任务、也不 claim**：
            #   * 执行 Agent Run 可能几十分钟，放在回调里会把 AMQP 连接堵死；
            #   * claim 会给任务一个租约，领完排在执行线程队列里等待，
            #     等轮到它时租约可能已过期，任务被别的 Worker 领走。
            #
            # V2 起传的是 ``(kind, id)`` 而不是空唤醒：执行线程会拿这个 ID 去
            # ``/work/claim-one`` 点名抢占，避免"唤醒一次就全表扫一遍"。
            # 解不出 ID 的事件（``experiment.finished``）退回扫库兜底。
            #
            # **不再写 Inbox**（V2 重构 Step 1）：去重的需求已经被 claim-one 的条件更新
            # 彻底吸收——同一条消息投递两次，第二次的 UPDATE 影响 0 行，返回 409，
            # 副作用不会发生第二次。而 Inbox 那条额外代价不小：每条消息一次 HTTP 往返，
            # 且它写在 claim <b>之前</b>，后端抖一下这条唤醒就变成"待重试"，
            # 而任务本身其实还在数据库里好好等着。契约校验（``validate_envelope``）
            # 仍保留在本地，毒丸消息照样进死信。
            kind, task_id = resolve_target(envelope)
            accepted = self.on_wakeup(kind, task_id)
            summary.wakeups += 1
            if accepted is False:
                # **本地队列满 → 不 ACK**。消息留在 unacked，
                # prefetch 会让 broker 停止继续投递，这就是背压。
                #
                # 反过来做（照单全收再在内存里堆着）的问题是：内存里的任务
                # 没有租约，进程一崩，这些"答应了却没做"的活只剩一条消息要重投；
                # 而如果先 claim 再排队，任务会带着租约干等到过期。
                summary.held += 1
                summary.errors.append("本地待执行队列已满，保留消息形成背压")
                # 记下这条消息，等执行线程把本地队列腾空后由 ``release_held`` 重新交接。
                # 只留一条：prefetch=1 保证了同一时刻至多一条未确认消息。
                with self._lock:
                    self._held = (method.delivery_tag, channel, kind, task_id)
                return
            channel.basic_ack(method.delivery_tag)
            summary.acked += 1
        except ConsumerError as exc:
            self._settle_failure(channel, method, summary, exc.retryable, str(exc))
        except Exception as exc:  # noqa: BLE001 - 单条消息不能拖垮整个消费者
            log.exception("处理消息异常")
            self._settle_failure(channel, method, summary, True, f"消费异常: {exc}")

    def release_held(self) -> bool:
        """本地队列腾空后，把背压期间扣下的那条消息重新交接。

        调用方是执行线程（它刚把本地队列里的一批任务跑完），所以这里**不直接**
        动 channel：pika 的 ``BlockingConnection`` 不是线程安全的，ACK 必须回到
        消费线程。``add_callback_threadsafe`` 正是它给的跨线程入口——
        回调会被塞进 ``process_data_events`` 的循环里执行，1 秒内生效。

        @return 是否真的有一条被扣下的消息需要重交（没有就是无事可做）
        """
        with self._lock:
            held = self._held
            connection = self._connection
        if held is None or connection is None:
            return False
        try:
            connection.add_callback_threadsafe(self._retry_held)
        except Exception as exc:  # noqa: BLE001 - 连接正在关闭
            # 交不出去也不要紧：连接断了 broker 会重投这条未确认消息。
            log.warning("背压消息重交调度失败（留给 broker 重投）: %s", exc)
            return False
        return True

    def _retry_held(self) -> None:
        """在**消费线程**里重试被扣下的那条消息。

        计数口径：这里只 ACK，不重复记 ``acked``。这条消息的结局在第一次交接时
        已经记为 ``held`` 了，再记一次 ``acked`` 会让
        ``delivered == acked + dead_lettered + reject_failed + held`` 这个对账等式
        凭空多出一条。``held`` 的语义是"发生过多少次背压"，不会因为补上了就回退
        （Micrometer 的 Counter 也只增不减）。
        """
        with self._lock:
            held = self._held
        if held is None:
            return
        delivery_tag, channel, kind, task_id = held
        try:
            accepted = self.on_wakeup(kind, task_id)
        except Exception as exc:  # noqa: BLE001 - 执行线程已停：交给 broker 重投
            log.warning("背压消息重交失败（留给 broker 重投）: %s", exc)
            with self._lock:
                self._held = None
            return
        if accepted is False:
            # 又被填满了：保持未确认，等执行线程再腾一次空位再叫我们。
            return
        with self._lock:
            self._held = None
        try:
            channel.basic_ack(delivery_tag)
        except Exception as exc:  # noqa: BLE001 - channel 已随连接失效
            log.warning("背压消息补 ACK 失败（broker 会重投）: %s", exc)
            return
        log.info("背压解除：延后处理的唤醒已交接并确认 kind=%s id=%s", kind, task_id)

    def _settle_failure(self, channel: Any, method: Any,
                        summary: ConsumeSummary, retryable: bool, reason: str) -> None:
        """按可重试性决定消息结局：ACK（退避交给数据库）或进死信。

        **可重试失败为什么是 ACK 而不是 nack/reject**：

        * ``basic_nack(requeue=True)`` 会把消息立刻放回队首，形成
          "取出→失败→立刻取回"的热循环，一条消息能占住整个消费者；
        * ``basic_reject(requeue=False)`` 会把它送进 DLQ，
          于是后端一次短暂抖动就会让大量本来能自愈的唤醒变成"需要人工介入"的死信；
        * **ACK 才是符合本系统语义的选择**：消息只是唤醒信号，
          任务的重试权威是数据库的 ``next_retry_at``。
          ``WorkService.maintain()`` 会在退避到点时重新发 ``*_ready``，
          所以丢掉这条唤醒最坏只是慢一个扫描周期。

        代价必须被看见：ACK 掉的失败计入 ``summary.deferred``（``acked`` 的子集），
        并写进 ``errors``。否则"后端不可用导致唤醒全丢"会伪装成一切正常。

        不可重试的失败走 ``basic_reject(requeue=False)``：
        业务队列配了 ``x-dead-letter-exchange``，broker 会把它送进 DLQ。
        这类消息是契约错误，重投无意义，但**必须留证**——静默 ACK 掉
        坏消息等于让排障失去唯一的现场。
        """
        summary.errors.append(reason)

        if retryable:
            # ACK 让消息离开队列；退避由数据库 next_retry_at + 后端巡逻负责。
            try:
                channel.basic_ack(method.delivery_tag)
                summary.acked += 1
                summary.deferred += 1
                log.warning("唤醒未生效，已 ACK 交由数据库退避重试: %s", reason)
            except Exception:  # noqa: BLE001 - 连接已断时 ACK 失败
                # ACK 失败意味着消息停留在未确认状态：broker 会在连接关闭后重投。
                # 这其实是更安全的结果（唤醒不丢），但不能记成 acked。
                summary.reject_failed += 1
                log.exception("ACK 失败（连接可能已断开，消息将由 broker 重投）")
            return

        try:
            channel.basic_reject(method.delivery_tag, False)
            summary.dead_lettered += 1
            log.error("消息进入死信队列: %s", reason)
        except Exception:  # noqa: BLE001 - 连接已断时拒绝也会失败
            # 拒绝失败意味着消息停留在未确认状态：连接还在时 broker 会在连接关闭后
            # 自动重投。所以这里**不能**当作已处理——把错误显式记进 summary，
            # 让运维与测试都能看见，而不是"看起来处理完了"。
            summary.reject_failed += 1
            log.exception("拒绝消息失败（连接可能已断开，消息将由 broker 重投）")

    # ------------------------------------------------------------------ 运维

    def drain_once(self, timeout: float = 5.0) -> dict[str, Any]:
        """手动跑一轮消费，供演示脚本与集成测试用。

        真实消费由后台线程完成；这个方法用于"启动一个连接、处理一条、再退出"，
        这样测试不需要跟后台线程抢时间。
        """
        import pika

        params = pika.ConnectionParameters(
            host=self.settings.rabbitmq_host,
            port=self.settings.rabbitmq_port,
            credentials=pika.PlainCredentials(
                self.settings.rabbitmq_user, self.settings.rabbitmq_password
            ),
            virtual_host=self.settings.rabbitmq_vhost,
        )
        connection = pika.BlockingConnection(params)
        try:
            channel = connection.channel()
            channel.basic_qos(prefetch_count=self.settings.rabbitmq_prefetch)
            method, properties, body = channel.basic_get(
                queue=self.settings.rabbitmq_queue, auto_ack=False
            )
            if method is None:
                return {**ConsumeSummary().as_dict(), "empty": True}
            summary = ConsumeSummary(delivered=1)

            # 直接复用 _on_message 的处理逻辑，但不让它覆写 last_summary：
            # last_summary 描述的是**后台线程**的最近一轮，
            # 让一次手动 drain 把它覆盖掉会让人误以为后台在正常工作。
            self._handle(channel, method, properties, body, summary)
            with self._lock:
                self.last_summary = summary
                self._accumulate(summary)
            self._flush_stats()
            return {**summary.as_dict(), "empty": False}
        finally:
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass
