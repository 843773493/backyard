"""提交线程向文件 owner 的事件循环交接有界变化。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from threading import Lock
from typing import Generic, TypeVar

from app.services.infrastructure.events.event_channel_service import (
    EventChannel,
    EventChannelSpec,
    channel_name,
)

logger = logging.getLogger(__name__)
Key = TypeVar("Key")


@dataclass(frozen=True, slots=True)
class _Batch(Generic[Key]):
    changes: tuple[Key, ...] | None


class CommittedFileChanges(Generic[Key]):
    """只暂存变化标识。None 表示订阅应从权威数据重新确认范围。"""

    def __init__(self, source: str, *, delay: float = 0.05) -> None:
        self._channel: EventChannel[_Batch[Key]] = EventChannel(
            spec=EventChannelSpec(channel_name("workspace.files", source), max_queue_size=4),
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = Lock()
        self._pending: set[Key] = set()
        self._bytes = 0
        self._gap = False
        self._scheduled = False
        self._failure = 0
        self._delay = delay

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()

    def stop(self) -> None:
        with self._lock:
            self._loop = None
            self._take()
        self._channel.publish(_Batch(None))

    @property
    def generation(self) -> tuple[int, int]:
        with self._lock:
            return self._channel.last_sequence, self._failure

    @property
    def has_subscribers(self) -> bool:
        return bool(self._channel.subscriber_ids)

    def offer(self, *changes: Key) -> None:
        with self._lock:
            if self._loop is None or not changes:
                return
            if not self._gap:
                for change in changes:
                    if change in self._pending:
                        continue
                    self._bytes += len(str(change).encode("utf-8"))
                    if len(self._pending) >= 64 or self._bytes > 32 * 1024:
                        self._pending.clear()
                        self._gap = True
                        break
                    self._pending.add(change)
            if self._scheduled:
                return
            self._scheduled = True
            try:
                self._loop.call_soon_threadsafe(self._arm)
            except RuntimeError:
                # 提交已成立。存活订阅在自己的下一次等待边界发现缺口。
                self._take()
                self._failure += 1
                logger.exception("文件变化交接失败: channel=%s", self._channel.name)

    def _arm(self) -> None:
        asyncio.get_running_loop().call_later(self._delay, self._publish)

    def _take(self) -> tuple[Key, ...] | None:
        changes = None if self._gap else tuple(self._pending)
        self._pending.clear()
        self._bytes = 0
        self._scheduled = self._gap = False
        return changes

    def _publish(self) -> None:
        with self._lock:
            batch = self._take()
        if batch != ():
            try:
                self._channel.publish(_Batch(batch))
            except Exception:
                # 已提交的版本由订阅者从原账本补读。
                with self._lock:
                    self._failure += 1
                logger.exception("文件变化投递失败: channel=%s", self._channel.name)

    async def subscribe(self) -> AsyncIterator[tuple[int, tuple[Key, ...] | None]]:
        subscriber = self._channel.subscribe(label=self._channel.name)
        with self._lock:
            failure = self._failure
        try:
            # 首次就绪时，订阅已经登记，随后权威读取期间仍可接收变化。
            yield 0, None
            while True:
                with self._lock:
                    current_failure = self._failure
                if failure != current_failure:
                    failure = current_failure
                    yield 0, None
                try:
                    delivery = await asyncio.wait_for(subscriber.next(), timeout=2)
                except TimeoutError:
                    # 只检查线程交接状态，空闲时不读库、不重订阅。
                    continue
                yield delivery.sequence, None if delivery.gap else delivery.event.changes
        finally:
            self._channel.unsubscribe(subscriber)
