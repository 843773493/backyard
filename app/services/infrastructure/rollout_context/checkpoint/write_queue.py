"""一次执行的有界写入窗口。只有所属事件循环接纳和发布进度。"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from array import array
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from functools import lru_cache
from operator import attrgetter
from threading import get_ident
from typing import TYPE_CHECKING
from weakref import ref

from immutables import Map
from pyroaring import BitMap64

from app.core.execution_pause import current_execution_pause, recheck_execution_pause
from app.core.session_thread_context import current_session_thread_owner
from app.core.turn_execution_scope import get_current_turn_execution_scope
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.epoch.prefix_epoch import PrefixEpochState
from app.domain.itemized.hashing import is_frozen_json_container
from app.domain.itemized.history_pages import HistoryPages, trie_bytes
from app.domain.itemized.resource_activation import ResourceActivationSnapshotRef
from app.domain.itemized.selection import (
    AdoptedSelection,
    LocalRefIndex,
)
from app.services.infrastructure.rollout_context.checkpoint.durable.message_writes import (
    PendingMessageBatch,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )
    from app.services.infrastructure.rollout_context.checkpoint.seal.preparation import (
        PreparedProviderContext,
    )
    from app.services.infrastructure.rollout_context.storage.primitives import (
        ExecutionConnections,
    )

# 同步生产者可能占据默认线程池等待容量，写入不能与它们竞争最后一个 worker。
_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rollout-writer")
_BATCH_INTERVAL_SECONDS = 0.1
_LEAVES = (str, bytes, bytearray, int, float, Enum, type(None), type)
_CONTAINERS = (tuple, list, set, frozenset, deque)


def retained_bytes(value: object, *, measured: tuple[object, int] | None = None) -> int:
    """按实际引用计入容器、消息附加字段、图片和不可变正文，同一对象只计一次。"""
    return _measure([value], set(), measured)


@lru_cache(maxsize=128)
def _field_values(cls: type) -> Callable[[object], tuple[object, ...]]:
    # 只缓存读取方式。覆盖属性访问的快照可能返回正文副本，必须直接读取真实字段。
    names = tuple(field.name for field in fields(cls))
    if len(names) > 1 and cls.__getattribute__ is object.__getattribute__:
        return attrgetter(*names)
    return lambda item: tuple(object.__getattribute__(item, name) for name in names)


def _measure(
    pending: list[object], seen: set[int] | BitMap64, measured: tuple[object, int] | None = None,
    *, record: dict[int, int] | None = None,
) -> int:
    total = 0
    none_seen = id(None) in seen
    while pending:
        item = pending.pop()
        if item is None:
            if none_seen:
                continue
            none_seen = True
        key = id(item)
        if key in seen:
            continue
        seen.add(key)
        if measured is not None and item is measured[0]:
            total += measured[1]
            continue
        kind = type(item)
        width = trie_bytes(item) if kind is Map else sys.getsizeof(item)
        total += width
        if record is not None:
            record[key] = width
        if kind is str or kind is int or item is None or kind is bool:
            continue
        if kind is tuple or kind is list:
            pending.extend(item)
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, _LEAVES):
            continue
        elif isinstance(item, (tuple, list, HistoryPages)):
            pending.extend(item)
        elif isinstance(item, Mapping):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, _CONTAINERS):
            pending.extend(item)
        elif isinstance(item, memoryview):
            pending.append(item.obj)
        else:
            if hasattr(item, "__dict__"):
                pending.append(vars(item))
            if is_dataclass(item):
                pending.extend(_field_values(kind)(item))
                continue
            for cls in kind.__mro__:
                slots = cls.__dict__.get("__slots__", ())
                for name in (slots,) if isinstance(slots, str) else slots:
                    if name not in {"__weakref__", "__dict__"}:
                        pending.append(getattr(item, name, None))
    return total


@dataclass(slots=True)
class _MeasuredObjects:
    """只保留冻结对象的地址和按地址排序的宽度，不延长原对象寿命。"""

    keys: BitMap64
    widths: array[int]
    total: int

    @classmethod
    def capture(cls, items: list[object]) -> _MeasuredObjects:
        widths: dict[int, int] = {}
        total = _measure(items, set(), record=widths)
        keys = BitMap64(list(widths))
        return cls(keys, array("Q", (widths[key] for key in keys)), total)

    def include(self, seen: BitMap64) -> int:
        # rank 从 1 开始。只扣除新历史也持有的对象，整组地址一次并入本次计量。
        overlap = self.keys & seen
        seen |= self.keys
        return self.total - sum(self.widths[self.keys.rank(key) - 1] for key in overlap)


def _history_containers(state: PrefixEpochState, index: LocalRefIndex, seen: BitMap64) -> int:
    """帧和历史引用已计量。位置键值由同一批引用持有，来源另随 sources 计量。"""
    size = 0
    for container in (state.frames, state.frame_hashes, index.canonical, index.input_order,
                      index.refs, index.positions, index.inherited):
        if container is not None and id(container) not in seen:
            seen.add(id(container))
            size += trie_bytes(container) if type(container) is Map else sys.getsizeof(container)
    return size


@dataclass(slots=True)
class _PrefixSize:
    snapshot: ref[ContextAssemblySnapshot]
    seen: BitMap64
    size: int
    snapshot_size: int
    tools: _MeasuredObjects
    tool_size: int
    activation: tuple[ref[ResourceActivationSnapshotRef], _MeasuredObjects] | None = None
    position: int = 0


@dataclass(slots=True)
class _Write:
    context: Context
    operation: Callable[..., object]
    size: int
    metadata_only: bool
    accepts_preceding_writes: bool
    before_transaction: Callable[[], None] | None
    on_committed: Callable[[], None] | None


class ExecutionWrites:
    """每个窗口最多一个在途批次，排队和在途共用同一份额度。"""

    def __init__(
        self, saver: RolloutCheckpointSaver, session_id: str, thread_id: str,
        *, max_count: int = 64, max_bytes: int = 64 * 1024**2,
    ) -> None:
        from .active_selection import ActiveSelection
        from .graph_tail import GraphTail

        self.selection = ActiveSelection()
        self.predecessor = None
        self.graph = GraphTail(saver, self)
        self.graph_lock = asyncio.Lock()
        self.owner = session_id, thread_id
        self._saver = saver
        self._loop = asyncio.get_running_loop()
        self._thread = get_ident()
        self._pending: deque[_Write] = deque()
        self._timer: asyncio.TimerHandle | None = None
        self._admission = asyncio.Lock()
        self._changed = asyncio.Event()
        if max_count <= 0 or max_bytes <= 0:
            raise ValueError("Rollout 写入容量必须为正数")
        self._max_count = max_count
        self._max_bytes = max_bytes
        self._bytes = 0
        self._transferred: dict[int, int] = {}
        self._prefix_size: _PrefixSize | None = None
        self.position = 0
        self._committed = 0
        self._attempt_open = False
        self._last_group_end = self._dispatch_floor = 0
        self._closed = False
        self._failure: BaseException | None = None

    def check(self) -> None:
        if self._failure is not None:
            raise self._failure

    def close_provider_group(self) -> None:
        """下一份准备接纳写入之前固定整组位置。仅准备或重新准备不推进轮次。"""
        if self._attempt_open:
            self._dispatch_floor, self._last_group_end = self._last_group_end, self.position
            self._attempt_open = False
            # 写事务不能跨过闭合位置，继续等定时器也无法扩大这批。让它和下一请求准备并行。
            self._start_scheduled()

    def begin_provider_attempt(self) -> None:
        """只在物理发送已准入时推进，SDK 内部重试也需经过相同边界。"""
        self.check()
        if self._closed or self._attempt_open or self._committed < self._dispatch_floor:
            raise RuntimeError("模型派发尚未取得对应业务提交位置")
        self._attempt_open = True

    def cancel_unsent_attempt(self) -> None:
        """连接建立前失败，未向上游交付本组请求。"""
        self._attempt_open = False

    async def wait_provider_dispatch(self) -> None:
        # SDK 内部重试没有新的准备阶段，前一次发送在此处闭合。
        self.close_provider_group()
        scope = get_current_turn_execution_scope()
        signal = scope.effective_cancellation_signal if scope is not None else None
        pause = current_execution_pause()
        while True:
            self.check()
            if self._closed:
                raise RuntimeError("Rollout 写入窗口已经关闭")
            if signal is not None:
                signal.raise_if_cancelled()
            paused = pause is not None and pause.requested
            if self._committed < self._dispatch_floor:
                self._start_scheduled()
            elif not paused:
                return
            # 每次进度更新替换事件，保证等待任务真正运行前已经到达的通知不会丢失。
            if signal is None and pause is None:
                await self._changed.wait()
                continue
            waits = [asyncio.create_task(self._changed.wait())]
            if signal is not None:
                waits.append(asyncio.create_task(signal.wait()))
            if pause is not None:
                waits.append(asyncio.create_task(
                    recheck_execution_pause() if paused else pause.wait_state_change("running")
                ))
            try:
                done, _ = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                for wait in done:
                    wait.result()
            finally:
                for wait in waits:
                    wait.cancel()
                await asyncio.gather(*waits, return_exceptions=True)

    def wait_provider_dispatch_sync(self) -> None:
        if self._thread == get_ident():
            raise RuntimeError("事件循环内须异步等待模型派发")
        asyncio.run_coroutine_threadsafe(self.wait_provider_dispatch(), self._loop).result()

    async def submit(
        self, operation: Callable[..., object], *, retained: object, metadata_only: bool = False, accepts_preceding_writes: bool = False,
        measured: tuple[object, int] | None = None,
        inherited: tuple[int, int] | None = None,
        prefix_size: _PrefixSize | None = None,
        before_transaction: Callable[[], None] | None = None,
        on_accepted: Callable[[], None] | None = None,
        on_committed: Callable[[], None] | None = None,
    ) -> int:
        owner = current_session_thread_owner()
        if owner is not None and self.owner != (owner.session_id, owner.thread_id):
            raise RuntimeError("写入窗口与当前 SessionThread 不一致")
        async with self._admission:
            self.check()
            size = retained_bytes(retained, measured=measured)
            if size > self._max_bytes:
                raise ValueError(f"Rollout 单次写入超过容量: {size} > {self._max_bytes}")
            # 等待期间前驱可能已提交，或已被另一并发准备的后继接走。
            parent, prefix = inherited or (0, 0)
            while True:
                if self._closed:
                    raise RuntimeError("Rollout 写入窗口已经关闭")
                shared = prefix if parent > self._committed and parent not in self._transferred else 0
                if self.position - self._committed < self._max_count and self._bytes + size - shared <= self._max_bytes:
                    break
                self._start_scheduled()
                await self._changed.wait()
                self.check()
            if on_accepted is not None:
                on_accepted()
            context = detached_execution_context()
            self._pending.append(_Write(context, operation, size, metadata_only, accepts_preceding_writes, before_transaction, on_committed))
            if shared:
                self._transferred[parent] = shared
            self._bytes += size - shared
            if self.position == self._committed:
                # 让同一轮并发产生的图节点和 pending writes 共用写事务。
                self._timer = self._loop.call_later(_BATCH_INTERVAL_SECONDS, self._start)
            self.position += 1
            if prefix_size is not None:
                prefix_size.position = self.position
                self._prefix_size = prefix_size
            if self.position - self._committed == self._max_count or self._bytes == self._max_bytes:
                self._start_scheduled()
            return self.position

    def _sync_size(self, retained: object) -> tuple[int, _PrefixSize | None, tuple[int, int] | None]:
        if type(retained) is not tuple or not retained or type(retained[0]) is not ContextAssemblySnapshot:
            return retained_bytes(retained), None, None
        snapshot = retained[0]
        local = snapshot.selection.local_index if isinstance(snapshot.selection, AdoptedSelection) else None
        if snapshot.seal_binding is None or local is None:
            return retained_bytes(retained), None, None
        sealed = snapshot.seal_binding.prefix
        frames = sealed.state.frames
        tools = object.__getattribute__(snapshot, "tool_snapshot")
        old = self._prefix_size
        seen = BitMap64()
        size = frame_start = ref_start = 0
        inherited = None
        tool_sizes = None
        prior = None
        if old is not None and (previous := old.snapshot()) is not None:
            prior = previous.selection.local_index
            previous_seal = previous.seal_binding.prefix
            if ((sealed is previous_seal or sealed.extends_frames(previous_seal))
                    and (local is prior or local.extends(prior))):
                frame_start, ref_start = len(previous_seal.state.frames), len(prior.canonical)
                # 直接复制压缩位图，不逐个恢复 Python 整数。候选失败不能污染已采用前驱。
                seen, size = old.seen.copy(), old.size
                inherited = old.position, old.size
                previous_tools = object.__getattribute__(previous, "tool_snapshot")
                if len(tools) == len(previous_tools) and all(a is b for a, b in zip(tools, previous_tools, strict=True)):
                    tool_sizes = old.tools
                    inherited = old.position, old.size + old.tool_size
            else:
                prior = None
            if retained[-1] is previous:
                inherited = old.position, old.snapshot_size
        elif self.predecessor is not None:
            # 历史只继承冻结成员的总宽度。排队位置和抵扣额度均不得进入新窗口。
            previous = self.predecessor.snapshot
            previous_seal = previous.seal_binding.prefix
            prior = previous.selection.local_index
            if sealed.extends_frames(previous_seal) and local.extends(prior):
                frame_start, ref_start = len(previous_seal.state.frames), len(prior.canonical)
                size = self.predecessor.history_bytes
                # 目录的独立计量只覆盖这些仍由前驱强持有的冻结定义，交集按新窗口重新计算。
                previous_tools = object.__getattribute__(previous, "tool_snapshot")
                if len(tools) == len(previous_tools) and all(
                    a is b and is_frozen_json_container(a) for a, b in zip(tools, previous_tools, strict=True)
                ):
                    tool_sizes = self.predecessor.tool_sizes
            else:
                prior = None
        size += _measure([*frames[frame_start:], *sealed.state.frame_hashes[frame_start:],
                          *local.canonical[ref_start:]], seen)
        # 只有不可变的帧与历史引用能随前缀继承，隔离本次请求的临时地址。
        addresses = seen.copy()
        # 工具目录和历史独立变化。即使单个工具被替换，也不重算所有消息的对象图。
        if tool_sizes is None:
            tool_sizes = _MeasuredObjects.capture(list(tools))
        tool_size = tool_sizes.include(seen)
        snapshot_size = size + tool_size + _history_containers(sealed.state, local, seen) + _measure([snapshot], seen)
        total = snapshot_size
        if prior is not None and retained[-1] is previous:
            total += _history_containers(previous_seal.state, prior, seen)
        prefix = _PrefixSize(ref(snapshot), addresses, size, snapshot_size, tool_sizes, tool_size)
        # 各轮模型调用可共享执行级激活。单独量完整冻结图，不把上轮与历史重合的引用永久扣掉。
        for value in retained:
            if type(value) is ResourceActivationSnapshotRef:
                activation = value.parent or value
                if old is not None and old.activation is not None and old.activation[0]() is activation:
                    prefix.activation = old.activation
                else:
                    prefix.activation = ref(activation), _MeasuredObjects.capture([activation])
                total += prefix.activation[1].include(seen)
                break
        total += _measure([retained], seen)
        return total, prefix, inherited

    def publish_committed_selection(self, snapshot: ContextAssemblySnapshot, prepared: PreparedProviderContext) -> None:
        """同步采用已结清，无在途额度。首轮就记下不可变前缀，避免首次异步追加重算前驱。"""
        _, size, _ = self._sync_size((snapshot, prepared.activation))
        self.selection.publish(snapshot, prepared)
        self._prefix_size = size

    def submit_sync(
        self, operation: Callable[..., object], *, retained: object, accepts_preceding_writes: bool = False,
        on_accepted: Callable[[], None] | None = None,
        on_committed: Callable[[], None] | None = None, wait_for_commit: bool = False,
    ) -> int:
        if self._thread == get_ident():
            raise RuntimeError("事件循环内须使用 await queue.submit")
        # 同步生产者已冻结请求，在本线程计量；循环内仍按原顺序复核失败和容量。
        self.check()
        size, prefix_size, inherited = self._sync_size(retained)

        async def enqueue() -> int:
            position = await self.submit(
                operation, retained=retained, measured=(retained, size),
                prefix_size=prefix_size, inherited=inherited, accepts_preceding_writes=accepts_preceding_writes,
                on_accepted=on_accepted, on_committed=on_committed,
            )
            if wait_for_commit:
                await self.flush(position)
            return position

        return asyncio.run_coroutine_threadsafe(enqueue(), self._loop).result()

    def _start_scheduled(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._start()

    def _start(self) -> None:
        self._timer = None
        first = self._pending.popleft()
        batch = [first]
        # 一批最多带一份图正文。调用登记可与已排队的首段输出一起提交，不等待后续输入。
        if first.metadata_only or first.before_transaction is not None:
            has_body = not first.metadata_only
            # 未提交的组边界不能与后组捆成一笔，否则等待 A 会被 B 的慢写拖住。
            while (len(batch) < 16 and self._pending
                   and self._committed + len(batch) not in (self._dispatch_floor, self._last_group_end)):
                following = self._pending[0]
                # 流式正文和普通请求采用各自持有事务，先在原连接上写完同批检查点。
                if following.accepts_preceding_writes:
                    batch.append(self._pending.popleft())
                    break
                if batch[-1].on_committed is not None:
                    break
                if not following.metadata_only:
                    if has_body or following.before_transaction is None:
                        break
                    has_body = True
                batch.append(self._pending.popleft())
        size = sum(write.size for write in batch)
        count = len(batch)
        callbacks = tuple(write.on_committed for write in batch if write.on_committed is not None)
        try:
            future = self._loop.run_in_executor(_workers, self._commit, batch)
        except RuntimeError as error:
            # 线程池关闭时也须结算已接纳位置，避免作用域退出一直等待。
            self._failed(error)
            return
        future.add_done_callback(lambda result: self._finish(result, count, size, callbacks))

    def _commit(self, batch: list[_Write]) -> BaseException | None:
        try:
            for write in batch:
                if write.before_transaction is not None:
                    write.context.run(write.before_transaction)
            if len(batch) == 1 and not batch[0].metadata_only and batch[0].before_transaction is None:
                write = batch[0]
                write.context.run(write.operation)
            elif batch[-1].accepts_preceding_writes:
                last = batch[-1]
                last.context.run(last.operation, preceding_writes=lambda conn: self._write_batch(batch[:-1], conn))
            else:
                batch[0].context.copy().run(self._commit_batch, batch)
        except BaseException as error:  # noqa: BLE001 - 唤醒所有等待者并原样传播写入错误。
            # 返回原异常，保留 SQLite 错误及其 cause，不经 Future 跨线程改写。
            return error
        return None

    def _commit_batch(self, batch: list[_Write]) -> None:
        # 批内唯一 checkpoint 正文仍由原 writer 负责 fsync，失败时同一连接回滚全部增量。
        storage = self._saver._storage.storage
        with storage.write_connection(*self.owner, append_only=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._write_batch(batch, connection)
            storage._commit_connection(connection)

    @staticmethod
    def _write_batch(batch: list[_Write], connection: sqlite3.Connection) -> None:
        messages = PendingMessageBatch(connection)
        for write in batch:
            write.context.run(messages.apply, write.operation)
        messages.finish()

    def _finish(
        self, result: asyncio.Future[BaseException | None], count: int, size: int,
        callbacks: tuple[Callable[[], None], ...],
    ) -> None:
        try:
            if (failure := result.result()) is not None:
                self._failed(failure)
                return
            for callback in callbacks:
                callback()
        except BaseException as error:  # noqa: BLE001 - 唤醒所有等待者并原样传播回执错误。
            self._failed(error)
            return
        # 批次内和在途前驱都只释放独占部分，前缀由最后一个持有它的位置结清。
        if self._transferred:
            for position in range(self._committed + 1, self._committed + count + 1):
                size -= self._transferred.pop(position, 0)
        self._bytes -= size
        self._committed += count
        self._changed.set()
        self._changed = asyncio.Event()
        if self._pending:
            self._start()

    def _failed(self, error: BaseException) -> None:
        error.add_note(f"Rollout {self.owner} 最后确认位置={self._committed}，未确认范围={self._committed + 1}..{self.position}")
        self._failure = error
        self._pending.clear()
        self._transferred.clear()
        self._prefix_size = None
        self._bytes = 0
        self._changed.set()

    async def flush(self, position: int | None = None) -> None:
        target = self.position if position is None else position
        if self._committed < target <= self.position:
            self._start_scheduled()
        await self.wait_committed(target)

    async def wait_committed(self, target: int) -> None:
        """展示只观察已接纳的位置，不能催促业务写入。"""
        if not 0 <= target <= self.position:
            raise ValueError(f"未接纳的 Rollout 写入位置: {target}")
        while self._committed < target:
            self.check()
            await self._changed.wait()

    def flush_sync(self, position: int | None = None) -> None:
        if self._thread == get_ident():
            raise RuntimeError("事件循环内须使用 await queue.flush")
        asyncio.run_coroutine_threadsafe(self.flush(position), self._loop).result()

    async def close(self, connections: ExecutionConnections | None = None) -> None:
        self._closed = True
        self._changed.set()
        self._changed = asyncio.Event()
        size, self._prefix_size = self._prefix_size, None
        try:
            await self.flush()
            self.check()
            if (connections is not None and size is not None and size.snapshot() is self.selection.previous
                    and connections.selection_layout is not None
                    and connections.completed_assembly_id == connections.selection_layout.assembly_id):
                prefix = self.selection.detach(connections.selection_layout, size.snapshot_size, size.size, size.tools)
                if prefix is not None and prefix.size <= self._saver._committed_prefixes.maxsize:
                    with self._saver._prefix_lock:
                        self._saver._committed_prefixes[self.owner] = prefix
        finally:
            self.selection.projections.clear()
            self.predecessor = None


_active: ContextVar[ExecutionWrites | None] = ContextVar("rollout_execution_writes", default=None)


def detached_execution_context() -> Context:
    """保留当前 Job 绑定，后台写入与观察不继承前台的写入窗口。"""
    context = copy_context()
    context.run(_active.set, None)
    return context


def current_execution_writes() -> ExecutionWrites | None:
    return _active.get()


async def flush_execution_writes() -> None:
    """工具进入不可重复操作之前，等待当前执行已接纳的写入。"""
    if (queue := _active.get()) is not None:
        await queue.flush()


class ExecutionWriteMixin:
    @asynccontextmanager
    async def preparation_connections(
        self, session_id: str, thread_id: str,
    ) -> AsyncIterator[AbstractAsyncContextManager[None]]:
        """同一次执行只借用空闲连接。仅在实际进入图后才开放写入窗口。"""
        token = _active.set(None)
        try:
            async with self._storage.storage.execution_connections(session_id, thread_id) as connections:
                yield self._graph_write_scope(connections)
        finally:
            _active.reset(token)

    @asynccontextmanager
    async def execution_connections(self, session_id: str, thread_id: str) -> AsyncIterator[None]:
        async with self.preparation_connections(session_id, thread_id) as graph, graph:
            yield

    @asynccontextmanager
    async def _graph_write_scope(self, connections: ExecutionConnections) -> AsyncIterator[None]:
        """在原连接与路径租约释放前结清同一执行已接纳的写入。"""
        from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

        writes = ExecutionWrites(self, *connections.owner)
        writes.selection.activation = connections.committed_activation
        connections.committed_activation = None
        with self._prefix_lock:
            writes.predecessor = self._committed_prefixes.pop(writes.owner, None)
        token = _active.set(writes)
        completed = None
        try:
            yield
            completed = connections
        finally:
            _active.reset(token)
            await run_cleanup_shielded(lambda: writes.close(completed), propagate_cancel=True)
    def active_writes(self) -> ExecutionWrites | None:
        queue = _active.get()
        return queue if queue is not None and queue._saver is self else None

    def check_write_failure(self) -> None:
        if (queue := self.active_writes()) is not None:
            queue.check()

    async def flush_writes(self, position: int | None = None) -> None:
        if (queue := self.active_writes()) is not None:
            await queue.flush(position)
        elif position:
            raise RuntimeError("等待指定 Rollout 位置必须绑定原执行窗口")
