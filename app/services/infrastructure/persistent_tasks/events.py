"""提交后按任务视图范围交接失效，查询仍回到原账本。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TypeVar, cast

from app.core.identifier import create_prefixed_id
from app.services.infrastructure.events.event_channel_service import (
    ChannelDelivery,
    EventChannel,
    EventChannelService,
    EventChannelSpec,
    EventChannelSubscription,
    channel_name,
)

logger = logging.getLogger(__name__)
Result = TypeVar("Result")


@dataclass(frozen=True, slots=True)
class PersistentTaskChanged:
    task_id: str | None = None
    run_id: str | None = None
    history_invalidated: bool = True


@dataclass(slots=True)
class TaskObservationScope:
    channel: EventChannel[PersistentTaskChanged]
    failures: int = 0
    reads: dict[tuple[object, ...], asyncio.Future[object]] = field(default_factory=dict)

    async def read(self, key: tuple[object, ...], query: Callable[[], Awaitable[Result]]) -> Result:
        pending = self.reads.get(key)
        if pending is None:
            pending = asyncio.ensure_future(query())
            self.reads[key] = pending

            def finished(result: asyncio.Future[object]) -> None:
                self.reads.pop(key)
                if not result.cancelled():
                    result.exception()

            pending.add_done_callback(finished)
        return cast(Result, await asyncio.shield(pending))

    async def deliveries(
        self, subscription: EventChannelSubscription[PersistentTaskChanged], failures: int,
    ) -> AsyncIterator[ChannelDelivery[PersistentTaskChanged] | None]:
        while True:
            if failures != self.failures:
                failures = self.failures
                yield None
                continue
            try:
                async with asyncio.timeout(2):
                    delivery = await subscription.next()
            except TimeoutError:
                # 仅核对内存交接状态。正常空闲时心跳不读 SQLite。
                continue
            yield delivery


class TaskObservation:
    def __init__(self, events: EventChannelService, workspace_id: str) -> None:
        self._events = events
        self._workspace_id = workspace_id
        self._scopes: dict[str | None, TaskObservationScope] = {}

    @property
    def observed_sessions(self) -> set[str]:
        return {session for session in self._scopes if session is not None}

    @contextmanager
    def subscribe(self, session_id: str | None) -> Iterator[
        tuple[TaskObservationScope, EventChannelSubscription[PersistentTaskChanged]]
    ]:
        scope = self._scopes.get(session_id)
        if scope is None:
            name = channel_name("task.lifecycle", f"{self._workspace_id}:{create_prefixed_id('scope')}")
            scope = TaskObservationScope(self._events.ensure_channel(EventChannelSpec(name=name)))
            self._scopes[session_id] = scope
        subscription = scope.channel.subscribe(label="persistent-task-management")
        try:
            yield scope, subscription
        finally:
            scope.channel.unsubscribe(subscription)
            if self._events.remove_channel_if_unused(scope.channel.name):
                del self._scopes[session_id]

    def publish(self, event: PersistentTaskChanged, sessions: AbstractSet[str] | None = None) -> None:
        scopes = self._scopes.values() if sessions is None else (
            self._scopes[key] for key in (None, *sessions) if key in self._scopes
        )
        for scope in scopes:
            try:
                scope.channel.publish(event)
            except Exception:
                # 提交已完成，发布错误只使该视图失效。
                scope.failures += 1
                logger.exception("持久任务通知交接失败: channel=%s", scope.channel.name)

    def invalidate(self) -> None:
        for scope in self._scopes.values():
            scope.failures += 1
