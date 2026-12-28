"""原协程的进程内执行准入与扣除静止等待时间的时钟。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from math import isfinite
from time import monotonic
from typing import Literal


class ExecutionPause:
    def __init__(self) -> None:
        self.requested = False
        self.active_count = 0
        self._external_waits = 0
        self._paused_at: float | None = None
        self._paused_seconds = 0.0
        self._changed = asyncio.Event()
        self._operation_deadlines: dict[object, float] = {}
        self._last_progress = self.clock()

    @property
    def state(self) -> Literal["running", "pausing", "paused"]:
        if not self.requested:
            return "running"
        return "pausing" if self.active_count else "paused"

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def wait_state_change(self, state: str) -> None:
        """先核对已读状态再等待，订阅期间跨过暂停边界也不会漏通知。"""
        while self.state == state:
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
        if not self.active_count and (self.requested or self._external_waits):
            if self._paused_at is None:
                self._paused_at = monotonic()
        elif self._paused_at is not None:
            self._paused_seconds += monotonic() - self._paused_at
            self._paused_at = None
        self._notify()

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
        return max(self._operation_deadlines.values(), default=None)

    @contextmanager
    def bounded_operation(self, timeout_seconds: float) -> Iterator[None]:
        """把已有超时监督的在途操作交给同一个 Job 时钟观察。"""
        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("在途操作的超时必须是有限正数")
        operation = object()
        self._operation_deadlines[operation] = self.clock() + timeout_seconds
        self._notify()
        try:
            yield
        finally:
            del self._operation_deadlines[operation]
            self.record_progress()

    @asynccontextmanager
    async def boundary(self) -> AsyncIterator[None]:
        while self.requested:
            await self._changed.wait()
        self.active_count += 1
        if self._paused_at is not None:
            self._update_clock()
        try:
            yield
        finally:
            self.active_count -= 1
            if not self.active_count and (self.requested or self._external_waits):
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


_ACTIVE_OPERATION: ContextVar[tuple[ExecutionPause, AsyncExitStack] | None] = ContextVar(
    "backyard_active_operation", default=None,
)


async def recheck_execution_pause() -> None:
    """准备或退避期间收到暂停时，归还本操作的在途名额，在原门上重新准入。"""
    pause = current_execution_pause()
    if pause is None or not pause.requested:
        return
    operation = _ACTIVE_OPERATION.get()
    if operation is None or operation[0] is not pause:
        while pause.requested:
            await pause.wait_state_change(pause.state)
        return
    stack = operation[1]
    await stack.aclose()
    await stack.enter_async_context(pause.boundary())


@asynccontextmanager
async def execution_pause_boundary() -> AsyncIterator[None]:
    pause = current_execution_pause()
    if pause is None:
        yield
    else:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(pause.boundary())
            token = _ACTIVE_OPERATION.set((pause, stack))
            try:
                yield
            finally:
                _ACTIVE_OPERATION.reset(token)
