"""原协程的进程内执行准入与扣除静止等待时间的时钟。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from time import monotonic
from typing import Literal


@dataclass(eq=False, slots=True)
class _Operation:
    deadline: float
    timer: asyncio.Timeout | None
    active: int = 0
    waiting_since: float | None = None


_LOCAL_BUDGET: ContextVar[_Operation | None] = ContextVar("backyard_tool_budget", default=None)


class ExecutionPause:
    def __init__(self) -> None:
        self.requested = False
        self.active_count = 0
        self.active_models = 0
        self.paused_at: str | None = None
        self.paused_duration_ms = 0
        self._quiet_since = 0.0
        self._external_waits = 0
        self._paused_at: float | None = None
        self._paused_seconds = 0.0
        self._changed = asyncio.Event()
        self._operations: set[_Operation] = set()
        self._last_progress = self.clock()

    @property
    def state(self) -> Literal["running", "pausing", "paused"]:
        if not self.requested:
            return "running"
        return "pausing" if self.active_count else "paused"

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def wait_state_change(self, state: str, *, in_flight: int | None = None) -> None:
        """先核对已读状态再等待，订阅期间跨过暂停边界也不会漏通知。"""
        while self.state == state and (in_flight is None or self.active_count == in_flight):
            changed = self._changed
            await changed.wait()

    def request(self) -> None:
        if not self.requested:
            self.requested = True
            self._update_clock()

    def resume(self) -> None:
        if self.requested:
            self.requested = False
            self._update_clock()

    def _update_clock(self) -> None:
        # 等待外部输入也可冻结执行预算，但不算用户暂停。
        if self.state == "paused":
            if self.paused_at is None:
                self.paused_at = datetime.now(UTC).isoformat()
                self._quiet_since = monotonic()
        elif self.paused_at is not None:
            self.paused_duration_ms += int((monotonic() - self._quiet_since) * 1000)
            self.paused_at = None
        if not self.active_count and (self.requested or self._external_waits):
            if self._paused_at is None:
                self._paused_at = monotonic()
        elif self._paused_at is not None:
            self._paused_seconds += monotonic() - self._paused_at
            self._paused_at = None
        for operation in self._operations:
            self._schedule(operation)
        self._notify()

    def _schedule(self, operation: _Operation) -> None:
        timer = operation.timer
        if timer is None or timer.expired():
            return
        # 兄弟仍在收尾时 Job 时钟照走。未获准启动的成员不应消耗这段预算。
        now = self.clock()
        if self.requested and not operation.active:
            if operation.waiting_since is None:
                operation.waiting_since = now
            timer.reschedule(None)
            return
        if operation.waiting_since is not None:
            operation.deadline += now - operation.waiting_since
            operation.waiting_since = None
        timer.reschedule(None if self._paused_at is not None else
                         asyncio.get_running_loop().time() + operation.deadline - now)

    @contextmanager
    def wait_for_external_input(self) -> Iterator[None]:
        """没有在途操作时扣除等待外部输入的时间，执行准入仍由显式暂停控制。"""
        self._external_waits += 1
        self._update_clock()
        try:
            yield
        finally:
            self._external_waits -= 1
            self._update_clock()

    def clock(self) -> float:
        now = self._paused_at if self._paused_at is not None else monotonic()
        return now - self._paused_seconds

    async def sleep_active(self, seconds: float) -> None:
        deadline = self.clock() + seconds
        await self.sleep_until(lambda: deadline)

    async def sleep_until(self, deadline: Callable[[], float]) -> None:
        while (remaining := deadline() - self.clock()) > 0:
            changed = self._changed
            if self._paused_at is not None:
                await changed.wait()
            else:
                try:
                    await asyncio.wait_for(changed.wait(), timeout=remaining)
                except TimeoutError:
                    pass

    def record_progress(self) -> None:
        self._last_progress = self.clock()
        self._notify()

    @property
    def last_progress(self) -> float:
        return self._last_progress

    @property
    def latest_operation_deadline(self) -> float | None:
        return max((operation.deadline for operation in self._operations), default=None)

    @contextmanager
    def bounded_operation(self, timeout_seconds: float, *, timer: asyncio.Timeout | None = None) -> Iterator[None]:
        """把已有超时监督的在途操作交给同一个 Job 时钟观察。"""
        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("在途操作的超时必须是有限正数")
        operation = _Operation(self.clock() + timeout_seconds, timer)
        self._operations.add(operation)
        token = _LOCAL_BUDGET.set(operation) if timer is not None else None
        if self.requested or self._paused_at is not None:
            self._schedule(operation)
        self._notify()
        try:
            yield
        finally:
            self._operations.remove(operation)
            if token is not None:
                _LOCAL_BUDGET.reset(token)
            self.record_progress()

    async def wait_until_resumed(self) -> None:
        while self.requested:
            await self._changed.wait()

    @asynccontextmanager
    async def boundary(self, *, model: bool = False) -> AsyncIterator[None]:
        await self.wait_until_resumed()
        operation = _LOCAL_BUDGET.get()
        if operation in self._operations:
            operation.active += 1
        self.active_count += 1
        self.active_models += int(model)
        if self._paused_at is not None:
            self._update_clock()
        try:
            yield
        finally:
            if operation in self._operations:
                operation.active -= 1
            self.active_count -= 1
            self.active_models -= int(model)
            if self.requested or (not self.active_count and self._external_waits):
                self._update_clock()


_CURRENT_PAUSE: ContextVar[ExecutionPause | None] = ContextVar(
    "backyard_execution_pause", default=None,
)


def current_execution_pause() -> ExecutionPause | None:
    return _CURRENT_PAUSE.get()


@contextmanager
def bind_execution_pause(pause: ExecutionPause | None) -> Iterator[None]:
    token = _CURRENT_PAUSE.set(pause)
    try:
        yield
    finally:
        _CURRENT_PAUSE.reset(token)


_ACTIVE_OPERATION: ContextVar[tuple[ExecutionPause, AsyncExitStack, bool] | None] = ContextVar(
    "backyard_active_operation", default=None,
)


async def recheck_execution_pause() -> None:
    """准备或退避期间收到暂停时，归还本操作的在途名额，在原门上重新准入。"""
    pause = current_execution_pause()
    if pause is None or not pause.requested:
        return
    operation = _ACTIVE_OPERATION.get()
    if operation is None or operation[0] is not pause:
        await pause.wait_until_resumed()
        return
    stack = operation[1]
    await stack.aclose()
    await stack.enter_async_context(pause.boundary(model=operation[2]))


@asynccontextmanager
async def execution_timeout(seconds: float) -> AsyncIterator[asyncio.Timeout]:
    """复用原 Job 活动时钟；静止期间取消定时唤醒，继续时只用剩余预算。"""
    async with asyncio.timeout(seconds) as timer:
        if pause := current_execution_pause():
            with pause.bounded_operation(seconds, timer=timer):
                yield timer
        else:
            yield timer


@asynccontextmanager
async def execution_pause_boundary(*, model: bool = False) -> AsyncIterator[None]:
    pause = current_execution_pause()
    if pause is None:
        yield
    else:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(pause.boundary(model=model))
            token = _ACTIVE_OPERATION.set((pause, stack, model))
            try:
                yield
            finally:
                _ACTIVE_OPERATION.reset(token)
