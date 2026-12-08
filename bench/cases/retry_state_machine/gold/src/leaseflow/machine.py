"""带租约的任务状态机。

**租约 + fencing 令牌**解决的是同一个问题：一个任务在某一时刻只应该被一个执行者
写结果。租约到期只代表"别人可以接手了"，它**不撤销**已经发生的工作——
真正决定"这次写入算不算数"的是**令牌是不是当前那个**。

于是有一条必须写死的规则：``complete`` / ``fail`` 除了看状态，还要看令牌。
少了这一步，下面这个时序就会静默地写坏数据：

    1. Worker A 领到任务，令牌 t1，随后卡住（进程假死 / GC 停顿）
    2. 租约到期，Worker B 接手，令牌换成 t2，开始执行
    3. Worker A 忽然醒过来，用 t1 调 complete
    4. 没有令牌校验 → A 的结果覆盖了 B 正在跑的任务状态
       B 跑完再用 t2 提交，只会撞上"状态已终态"

第 4 步是最糟的：数据看起来是"成功的"，而成功的那个结果是**已经过期的执行者**
写的，B 花掉的时间和费用全部白费，且报告里看不出来。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, replace
from typing import Callable

PENDING = "PENDING"
RUNNING = "RUNNING"
COMPLETED = "COMPLETED"
FAILED = "FAILED"
ATTEMPTS_EXHAUSTED = "ATTEMPTS_EXHAUSTED"

TERMINAL = frozenset({COMPLETED, FAILED, ATTEMPTS_EXHAUSTED})


class InvalidTransition(RuntimeError):
    """当前状态不允许这个操作。"""


class LeaseTakenError(RuntimeError):
    """租约还没过期，别人正在执行。"""


class StaleLeaseError(RuntimeError):
    """令牌不是当前租约——这次写入属于已经被接手的旧执行者。"""


class AttemptsExhausted(RuntimeError):
    """尝试次数用完。"""


@dataclass
class TaskState:
    task_id: str
    status: str = PENDING
    lease_token: str | None = None
    lease_expires_at: float = 0.0
    attempts: int = 0
    result: str | None = None
    error: str | None = None


class TaskStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 lease_ttl: float = 30.0, max_attempts: int = 3,
                 token_factory: Callable[[], str] | None = None) -> None:
        if lease_ttl <= 0:
            raise ValueError("lease_ttl 必须为正数")
        if max_attempts <= 0:
            raise ValueError("max_attempts 必须为正整数")
        self._clock = clock
        self._lease_ttl = lease_ttl
        self._max_attempts = max_attempts
        self._token_factory = token_factory or (lambda: secrets.token_hex(8))
        self._tasks: dict[str, TaskState] = {}

    # ---- 基础 ----------------------------------------------------------
    def create(self, task_id: str) -> TaskState:
        if task_id in self._tasks:
            raise InvalidTransition(f"{task_id} 已存在")
        state = TaskState(task_id=task_id)
        self._tasks[task_id] = state
        return replace(state)

    def get(self, task_id: str) -> TaskState:
        # 返回副本：把内部对象交出去，等于把状态机的不变量交给调用方维护。
        # 一个 `state.status = COMPLETED` 就能绕过所有迁移校验。
        return replace(self._require(task_id))

    def _require(self, task_id: str) -> TaskState:
        state = self._tasks.get(task_id)
        if state is None:
            raise KeyError(task_id)
        return state

    # ---- 状态迁移 ------------------------------------------------------
    def acquire(self, task_id: str) -> str:
        """领取任务，返回本次租约的令牌。"""
        state = self._require(task_id)
        now = self._clock()
        if state.status == RUNNING and state.lease_expires_at > now:
            raise LeaseTakenError(
                f"{task_id} 的租约还有 {state.lease_expires_at - now:.1f}s 到期")
        if state.status in TERMINAL:
            raise InvalidTransition(f"{task_id} 已终态 {state.status}，不能再领取")
        if state.attempts >= self._max_attempts:
            state.status = ATTEMPTS_EXHAUSTED
            raise AttemptsExhausted(f"{task_id} 尝试次数已用完（{state.attempts}）")

        state.status = RUNNING
        state.attempts += 1
        state.lease_token = self._token_factory()
        state.lease_expires_at = now + self._lease_ttl
        return state.lease_token

    def heartbeat(self, task_id: str, token: str) -> float:
        """续租，返回新的到期时间。"""
        state = self._require(task_id)
        if state.status != RUNNING:
            raise InvalidTransition(f"{task_id} 状态 {state.status} 不能续租")
        self._assert_current(state, token)
        if state.lease_expires_at <= self._clock():
            raise StaleLeaseError(f"{task_id} 的租约已到期")
        state.lease_expires_at = self._clock() + self._lease_ttl
        return state.lease_expires_at

    def complete(self, task_id: str, token: str, result: str) -> TaskState:
        state = self._require(task_id)
        if state.status != RUNNING:
            raise InvalidTransition(f"{task_id} 状态 {state.status} 不能完成")
        self._assert_current(state, token)
        state.status = COMPLETED
        state.result = result
        state.lease_token = None
        state.lease_expires_at = 0.0
        return replace(state)

    def fail(self, task_id: str, token: str, reason: str) -> TaskState:
        state = self._require(task_id)
        if state.status != RUNNING:
            raise InvalidTransition(f"{task_id} 状态 {state.status} 不能标记失败")
        self._assert_current(state, token)
        state.status = FAILED
        state.error = reason
        state.lease_token = None
        state.lease_expires_at = 0.0
        return replace(state)

    @staticmethod
    def _assert_current(state: TaskState, token: str) -> None:
        """fencing：令牌必须就是当前那个。

        注意这里**不**比较到期时间。租约过期只说明"别人可以接手"，
        而真正撤销这次执行的唯一动作是**接手时换掉令牌**。
        如果连过期也拒绝，一个只是慢了一点、但确实跑完的 Worker 会白干一场，
        而它的结果本来完全有效。
        """
        if state.lease_token is None or state.lease_token != token:
            raise StaleLeaseError(
                f"{state.task_id} 的写入令牌 {token!r} 不是当前租约 "
                f"{state.lease_token!r}，这次执行已被接手")
