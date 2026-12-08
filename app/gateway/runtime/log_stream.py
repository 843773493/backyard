"""按实际日志文件共享追加观察；首次及重连只交付有界尾部快照。"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Literal
from uuid import uuid4

from watchfiles import awatch

from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.runtime.log_query import open_runtime_log
from app.gateway.runtime.log_window import (
    LogWindow,
    boundary_at,
    make_window,
    readable_end,
    take_before,
    trim_tail,
    verify_window,
)
from app.services.infrastructure.events.event_channel_service import (
    EventChannelService,
    EventChannelSpec,
    channel_name,
)

MAX_LOG_TAIL_BYTES = 256 * 1024


@dataclass(frozen=True)
class LogChunk:
    mode: Literal["snapshot", "append"]
    text: str
    size: int
    updated_at: str | None
    truncated: bool = False
    window: LogWindow | None = None
    observation_id: str = ""


class _LogSource:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.users = 0
        self.stop_requested = Event()
        self.ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.channel = EventChannelService().ensure_channel(EventChannelSpec(
            name=channel_name("resource.observe", hashlib.sha256(str(path).encode()).hexdigest()),
            overflow_policy="gap", max_queue_size=16, history_size=0,
        ))
        self.error: Exception | None = None
        self.snapshot = LogChunk("snapshot", "", 0, None)
        self._position: tuple[tuple[str, str], int, int] | None = None
        self._raw = b""
        self._observation_id = uuid4().hex
        self.task = asyncio.create_task(self._observe(), name="runtime-log-tail")

    def _read(self) -> tuple[LogChunk, LogChunk] | None:
        metadata = self.path.stat(follow_symlinks=False)
        identity = (str(metadata.st_dev), str(metadata.st_ino))
        if self._position == (identity, metadata.st_size, metadata.st_mtime_ns):
            return None
        with open_runtime_log(self.path) as (stream, current):
            position = (current.identity, current.size, current.modified_ns)
            if position == self._position:
                return None
            previous = self._position
            old = self.snapshot.window
            end = readable_end(stream, current.size)
            reset = old is None or previous is None or (
                previous[0] != current.identity or current.size < previous[1] or end < old.end.offset
                or boundary_at(stream, old.end.offset) != old.end
                or current.size == previous[1] and current.modified_ns != previous[2]
            )
            if reset and old is not None:
                self._observation_id = uuid4().hex
            updated_at = datetime.fromtimestamp(current.modified_ns / 1e9, UTC).isoformat()
            append = None
            if not reset and old is not None and end - old.end.offset <= MAX_LOG_TAIL_BYTES:
                stream.seek(old.end.offset)
                raw = stream.read(end - old.end.offset)
                append = make_window(stream, current.identity, old.end.offset, raw, readable=end)
                start, tail = trim_tail(old.start.offset, self._raw + raw, MAX_LOG_TAIL_BYTES)
            else:
                start, tail = take_before(stream, end, MAX_LOG_TAIL_BYTES)
            window = make_window(stream, current.identity, start, tail, readable=end)
            verify_window(self.path, stream, current, window)
            self._position, self._raw = position, tail
            snapshot = LogChunk("snapshot", window.text, current.size, updated_at, start > 0,
                                window, self._observation_id)
            if append is None:
                return snapshot, snapshot
            return snapshot, LogChunk("append", append.text, current.size, updated_at, start > 0,
                                      append, self._observation_id)

    async def _refresh(self) -> None:
        reading = await run_sync_shielded(self._read)
        if reading is None:
            return
        self.snapshot, chunk = reading
        self.channel.publish(chunk)

    async def _observe(self) -> None:
        try:
            await self._refresh()
            self.ready.set_result(None)
            async with aclosing(awatch(
                self.path.parent, recursive=False, stop_event=self.stop_requested,
                watch_filter=lambda _change, path: Path(path) == self.path,
                debounce=100, step=50, rust_timeout=1000, yield_on_timeout=True,
            )) as changes:
                async for _ in changes:
                    if self.stop_requested.is_set():
                        break
                    # timeout 只核文件元数据，补足 watch 建立窗口。
                    await self._refresh()
        except Exception as error:  # noqa: BLE001 - 向所有订阅端交付源故障
            self.error = error
            if not self.ready.done():
                self.ready.set_exception(error)
            else:
                self.channel.publish(error)


class RuntimeLogStreams:
    """同一文件的观察与读取不随窗口／工作区别名数量增加。"""

    def __init__(self) -> None:
        self._sources: dict[Path, _LogSource] = {}

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[RuntimeLogStreams]:
        try:
            yield self
        finally:
            sources = list(self._sources.values())
            for source in sources:
                source.stop_requested.set()
            await asyncio.gather(*(source.task for source in sources), return_exceptions=True)
            self._sources.clear()

    def _forget_source(self, source: _LogSource) -> None:
        if self._sources.get(source.path) is source:
            del self._sources[source.path]

    async def stream(self, path: Path) -> AsyncIterator[LogChunk]:
        # 旧观察停稳前保留文件归属。快速重连等待同一个 owner 释放。
        while (source := self._sources.get(path)) is not None and source.stop_requested.is_set():
            await asyncio.shield(source.task)
            self._forget_source(source)
        if source is None:
            source = self._sources[path] = _LogSource(path)
        source.users += 1
        subscription = None
        try:
            await asyncio.shield(source.ready)
            if source.error is not None:
                raise source.error
            subscription = source.channel.subscribe(label="output-log")
            # 无 await 地取得首次快照和订阅；增量只会在它之后进入队列。
            yield source.snapshot
            while True:
                delivery = await subscription.next()
                # 慢端的 gap 会合并通知；源故障仍须按源状态交付，不能被合并掉。
                if source.error is not None:
                    raise source.error
                if delivery.gap:
                    subscription.pending()
                    yield source.snapshot
                elif isinstance(delivery.event, Exception):
                    raise delivery.event
                elif delivery.event is not None:
                    yield delivery.event
        finally:
            if subscription is not None:
                source.channel.unsubscribe(subscription)
            source.users -= 1
            if not source.users:
                # 消费者取消可能重复到达。让原观察器正常退出，避免把取消传进 watchfiles。
                source.stop_requested.set()
                if source.task.done():
                    self._forget_source(source)
                else:
                    source.task.add_done_callback(lambda _task: self._forget_source(source))
                    await asyncio.shield(source.task)
