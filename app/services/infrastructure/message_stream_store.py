from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import sys
from collections import OrderedDict, deque
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    ExitStack,
    aclosing,
    asynccontextmanager,
)
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any, Generic, TypeVar
from uuid import uuid4

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.tool_ui import ToolUi
from pydantic_core import from_json

from app.abstractions.turn_terminal_status import (
    ToolResultCompletion,
    TurnTerminalStatusWriter,
)
from app.core.bounded_json import bound_json_value
from app.core.exceptions import NotFoundError
from app.core.failures import report_failure
from app.core.filesystem import (
    atomic_write,
    fsync_directory,
    fsync_file,
    native_io_path,
)
from app.core.identifier import create_prefixed_id, validate_thread_id
from app.core.key_lock_pool import KeyLockPool
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionTerminalResult,
)
from app.domain.itemized.identity.item_projection import ToolExecutionEvidence
from app.domain.message_stream.errors import MessageStreamError
from app.domain.message_stream.projection import (
    apply_event,
    backfill_lifecycle_metadata,
    validate_event_payload,
)
from app.protocol.codecs.message_stream import message_stream_payload_field
from app.schemas.internal_v2.message_stream import (
    TranscriptHistoryVersionDTO,
    TranscriptPositionDTO,
    TranscriptSettledDTO,
)
from app.schemas.internal_v2.thread_notices import ThreadActivityNoticePage
from app.schemas.internal_v2.turn import TranscriptContextNoticesDTO
from app.services.infrastructure.message_stream_index import (
    MessageStreamIndex,
    StreamRecord,
)

logger = logging.getLogger(__name__)
_ReadError = TypeVar("_ReadError", bound=RuntimeError)
_Frame = TypeVar("_Frame")


class MessageStreamRead:
    """一次公开读取的原占用，长订阅可由存储 owner 主动结清。"""

    def __init__(self) -> None:
        self.scope = ExitStack()
        self.ready = asyncio.Event()
        self.scope.callback(self.ready.set)
        self._close_observation: Callable[[], Awaitable[None]] | None = None

    def observe(self, source: AsyncGenerator[_Frame, None]) -> _PublicObservation[_Frame]:
        observation = _PublicObservation(source, self.scope)
        self._close_observation = observation.aclose
        self.ready.set()
        return observation

    async def drain(self) -> None:
        # 有限读取自然释放。尚在构造的订阅一旦交付，也能立即由服务端结束。
        await self.ready.wait()
        if self._close_observation is not None:
            await self._close_observation()


class _PublicObservation(AsyncIterator[_Frame], Generic[_Frame]):
    def __init__(self, source: AsyncGenerator[_Frame, None], scope: ExitStack) -> None:
        self._source = source
        self._scope = scope
        self._next: asyncio.Task[object] | None = None
        self._closed = False
        self._closing = asyncio.Lock()

    def __aiter__(self) -> _PublicObservation[_Frame]:
        return self

    async def __anext__(self) -> _Frame:
        if self._closed:
            raise StopAsyncIteration
        self._next = asyncio.current_task()
        try:
            return await anext(self._source)
        except asyncio.CancelledError:
            if self._closed:
                raise StopAsyncIteration from None
            raise
        finally:
            self._next = None

    async def aclose(self) -> None:
        async with self._closing:
            if self._closed:
                return
            self._closed = True

            async def finish() -> None:
                try:
                    if self._next is not None:
                        self._next.cancel()
                        await asyncio.gather(self._next, return_exceptions=True)
                    await self._source.aclose()
                finally:
                    self._scope.close()

            await run_cleanup_shielded(finish)


def _report_read_failure(
    error: _ReadError, *, diagnostic: str, cause: BaseException | None = None,
) -> _ReadError:
    """读取拒绝共用诊断出口，日志次错不能替换原校验或原生错误。"""
    original = cause if cause is not None else error
    original.add_note(diagnostic)
    error.args = (report_failure(original, detail=str(error), diagnostic_logger=logger),)
    return error


TERMINAL_STREAM_STATUSES = frozenset({"completed", "interrupted", "failed"})
MESSAGE_STREAM_EVENT_MAX_PAYLOAD_BYTES = 256 * 1024
MESSAGE_STREAM_MAX_BYTES = 64 * 1024 * 1024
MESSAGE_STREAM_RETAINED_BYTES = 8 * 1024 * 1024
MESSAGE_STREAM_TERMINAL_CACHE_MAX_ENTRIES = 16
MESSAGE_STREAM_TERMINAL_CACHE_MAX_BYTES = 16 * 1024 * 1024
# 普通文字逐条 flush，快照边界之前最多有 31 条尚未同步。
MESSAGE_STREAM_SNAPSHOT_INTERVAL_EVENTS = 32
MESSAGE_STREAM_REPLAY_BATCH_EVENTS = 256
MESSAGE_STREAM_TRANSCRIPT_REPLAY_EVENTS = 32
MESSAGE_STREAM_MAINTENANCE_SESSIONS = 32
MESSAGE_STREAM_MAINTENANCE_STREAMS = 64
MESSAGE_STREAM_MAINTENANCE_SECONDS = 1.0
TRANSCRIPT_SETTLED_CACHE_MAX_THREADS = 256
COMPOSER_PREDICTION_EVENT_SECONDS = 30
RECOVERED_TOOL_RESULT_UNKNOWN = "工作区后端重启，工具执行结果未知；未确认执行完成，不会自动重放。"
INTERRUPTING_ALLOWED_EVENT_TYPES = frozenset(
    {
        "block.completed",
        "model.completed",
        "model.usage",
        "model.failed",
        "tool_call.completed",
        "tool.completed",
        "tool.items_committed",
        "block.items_committed",
        "stream.interrupted",
        "stream.failed",
        "stream.snapshot",
    }
)



class MessageStreamNotFoundError(MessageStreamError):
    """请求的消息流不存在。"""


class MessageStreamExpiredError(MessageStreamError):
    def __init__(self, turn_stream_id: str) -> None:
        self.turn_stream_id = turn_stream_id
        super().__init__(f"消息流原始过程已过期: turn_stream_id={turn_stream_id}")


class MessageStreamMissingProcessError(RuntimeError):
    """仍应存在的原过程文件缺失。"""


class MessageStreamCursorGoneError(MessageStreamError):
    def __init__(self, *, turn_stream_id: str, after_seq: int, first_seq: int) -> None:
        self.turn_stream_id = turn_stream_id
        self.after_seq = after_seq
        self.first_seq = first_seq
        super().__init__(
            "消息流游标早于可恢复事件范围: "
            "turn_stream_id="
            f"{turn_stream_id} after_seq={after_seq} first_seq={first_seq}"
        )


class MessageStreamCursorAheadError(MessageStreamError):
    """精确读取拒绝超前游标。掉电后的 Thread 观察从接管流的快照另行建立基线。"""

    def __init__(
        self, *, turn_stream_id: str, after_seq: int, high_water_seq: int
    ) -> None:
        self.turn_stream_id = turn_stream_id
        self.after_seq = after_seq
        self.high_water_seq = high_water_seq
        super().__init__(
            "消息流游标越过已持久化的最高事件序号: "
            "turn_stream_id="
            f"{turn_stream_id} after_seq={after_seq} high_water_seq={high_water_seq}"
        )


class MessageStreamTerminalError(MessageStreamError):
    """终态消息流拒绝新的业务事件。"""


class MessageStreamSubscriptionOverflowError(MessageStreamError):
    """订阅消费速度低于原流的短期保留窗口。"""


@dataclass(slots=True)
class _ActiveStream:
    stream_id: str
    created_here: bool


@dataclass(slots=True)
class _StreamLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


@dataclass(slots=True)
class MessageStreamRetirementBatch:
    catalog_nodes: int = 0
    sessions: int = 0
    candidates: int = 0
    expired: int = 0
    cleaned: int = 0
    released_bytes: int = 0


@dataclass(slots=True)
class _ThreadObservation:
    listeners: set[asyncio.Event] = field(default_factory=set)
    live_listeners: set[asyncio.Event] = field(default_factory=set)
    prediction: ComposerPredictionEvent | None = None
    generation: int = 0
    internal_execution_id: str | None = None
    history_read: asyncio.Task[TranscriptHistoryVersionDTO | None] | None = None
    pending_reads: set[asyncio.Task[object]] = field(default_factory=set)

    # 活动观察者共用定点投影；不是事件账本，完整重放仍从原历史按流帧读取。
    notice_reads: OrderedDict[tuple[str, int, str], asyncio.Task[TranscriptContextNoticesDTO | None]] = field(default_factory=OrderedDict)

    async def read_notices(
        self, event: dict[str, Any],
        read: Callable[[dict[str, Any]], Awaitable[TranscriptContextNoticesDTO | None]],
    ) -> TranscriptContextNoticesDTO | None:
        key = (str(event["turn_stream_id"]), int(event["event_seq"]), str(event["type"]))
        task = self.notice_reads.get(key)
        if task is None:
            task = asyncio.create_task(read(event))
            self.pending_reads.add(task)
            task.add_done_callback(self.pending_reads.discard)
            def finish(finished: asyncio.Task[TranscriptContextNoticesDTO | None]) -> None:
                if (finished.cancelled() or finished.exception() is not None) and self.notice_reads.get(key) is finished:
                    del self.notice_reads[key]

            task.add_done_callback(finish)
            self.notice_reads[key] = task
            if len(self.notice_reads) > 4:
                self.notice_reads.popitem(last=False)
        return await asyncio.shield(task)

    async def read_version(
        self, read: Callable[[], Awaitable[TranscriptHistoryVersionDTO]],
    ) -> TranscriptHistoryVersionDTO | None:
        task = self.history_read
        if task is None or task.done():
            generation = self.generation

            async def read_once() -> TranscriptHistoryVersionDTO | None:
                version = await read()
                return version if self.generation == generation else None

            task = asyncio.create_task(read_once())
            self.pending_reads.add(task)
            task.add_done_callback(self.pending_reads.discard)
            task.add_done_callback(self._finish_read)
            self.history_read = task
        return await asyncio.shield(task)

    def _finish_read(self, task: asyncio.Task[TranscriptHistoryVersionDTO | None]) -> None:
        if self.history_read is task:
            self.history_read = None
        if not task.cancelled():
            task.exception()


@dataclass(frozen=True, slots=True)
class MessageStreamRecord:
    event: dict[str, Any]
    checkpoint: dict[str, Any]
    applied_event: dict[str, Any] | None = None


class MessageStreamSubscription:
    def __init__(self, *, turn_stream_id: str, maxsize: int = 256) -> None:
        self.turn_stream_id = turn_stream_id
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self.closed = False

    def offer(self, event: dict[str, Any]) -> bool:
        if self.closed:
            return False
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.closed = True
            return False
        return True

    async def get(self) -> dict[str, Any]:
        if self.closed and self.queue.empty():
            raise MessageStreamSubscriptionOverflowError(
                f"消息流订阅已关闭: turn_stream_id={self.turn_stream_id}"
            )
        return await self.queue.get()


class MessageStreamWriter:
    """一个 TurnStream 的串行提交入口。"""

    def __init__(
        self,
        store: MessageStreamStore,
        *,
        session_id: str,
        thread_id: str,
        turn_id: str,
        turn_stream_id: str,
        job_id: str | None = None,
    ) -> None:
        self._store = store
        self.session_id = session_id
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.turn_stream_id = turn_stream_id
        self.job_id = job_id

    async def get_event(self, event_id: str) -> dict[str, Any] | None:
        return await self._store.get_event(self.turn_stream_id, event_id)

    async def commit(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        *,
        model_call_id: str | None = None,
        block_id: str | None = None,
        tool_execution_id: str | None = None,
        tool_call_id: str | None = None,
        tool_invocation_id: str | None = None,
        tool_attempt_id: str | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._store.commit(
            self.turn_stream_id,
            event_type,
            dict(payload or {}),
            model_call_id=model_call_id,
            block_id=block_id,
            tool_execution_id=tool_execution_id,
            tool_call_id=tool_call_id,
            tool_invocation_id=tool_invocation_id,
            tool_attempt_id=tool_attempt_id,
            job_id=self.job_id,
            event_id=event_id,
        )

    async def bind_tool_ui(self, execution_id: str, ui: ToolUi) -> None:
        await self._store.bind_tool_ui(self.turn_stream_id, execution_id, ui)

    async def snapshot(self) -> dict[str, Any]:
        """返回不消耗 event_seq 的 snapshot 控制帧。"""
        return await self._store.snapshot_event(self.turn_stream_id)

    async def close_from_execution(self, owner: TurnTerminalStatusWriter, admission: ExecutionAdmission) -> dict[str, Any] | None:
        """收尾只消费 rollout 已提交事实，失败落盘失败时不会发布成功镜像。"""
        terminal = await run_sync_shielded(owner.execution_terminal_result, admission)
        if terminal is None:
            raise RuntimeError("消息流收尾缺少已提交 terminal convergence")
        return await self._store.mirror_terminal_result(self.turn_stream_id, admission, terminal)

@dataclass(frozen=True, slots=True)
class ComposerPredictionEvent:
    event_id: str
    job_id: str
    turn_id: str
    expires_at: float
    observers: set[asyncio.Event] = field(compare=False, repr=False)
    closed: asyncio.Future[None] = field(compare=False, repr=False)

    def close(self) -> None:
        if not self.closed.done():
            self.closed.set_result(None)



class MessageStreamStore:
    """工作区内的消息流事件日志、checkpoint 和临时订阅。"""

    def __init__(
        self,
        *,
        path_resolver: SessionCatalogPathResolver,
        workspace_id: str | None = None,
        subscriber_queue_size: int = 256,
    ) -> None:
        self._path_resolver = path_resolver
        self._workspace_id = workspace_id
        self._subscriber_queue_size = subscriber_queue_size
        self._locks: dict[str, _StreamLock] = {}
        self._index_locks = KeyLockPool()
        self._failed_activity_indexes: set[str] = set()
        self._pending_snapshots: dict[str, Mapping[str, Any]] = {}
        self._snapshot_tasks: dict[str, asyncio.Task[None]] = {}
        self._states: dict[str, dict[str, Any]] = {}
        # 终态统一核算快照与幂等/重放共用的事件正文，只在发布新版本时计费。
        self._terminal_state_sizes: dict[str, tuple[dict[str, Any], int]] = {}
        self._subscriptions: dict[str, set[MessageStreamSubscription]] = {}
        self._readers: dict[str, int] = {}
        self._public_reads: dict[tuple[str, str], set[MessageStreamRead]] = {}
        self._maintenance_after_session = ""
        self._maintenance_after_stream: tuple[str, int, str] | None = None
        self._active_thread_streams: dict[tuple[str, str], _ActiveStream] = {}
        self._thread_observers: dict[tuple[str, str], _ThreadObservation] = {}
        # 只为短暂断线保留每个近期 Thread 的最后一次实时收敛，不是历史或未读存储。
        self._settled_threads: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._thread_replies: set[tuple[str, str]] = set()
        self._event_ids: dict[str, dict[str, dict[str, Any]]] = {}
        self._event_ids_loaded: set[str] = set()
        # 仅索引仍在保留窗口内的事件，正文与幂等缓存共享；归档幂等事实不能用于续播。
        self._replay_events: dict[str, dict[int, dict[str, Any]]] = {}

    @staticmethod
    def _cached_stream_size_bytes(
        state: Mapping[str, Any], event_ids: Mapping[str, Mapping[str, Any]],
    ) -> int:
        # 核算共享 JSON 对象，不为计算预算再编码出一份完整历史正文。
        pending: list[object] = [state, event_ids]
        seen: set[int] = set()
        size = 0
        while pending:
            value = pending.pop()
            identity = id(value)
            if identity in seen:
                continue
            seen.add(identity)
            size += sys.getsizeof(value)
            if isinstance(value, Mapping):
                pending.extend(value.keys())
                pending.extend(value.values())
            elif isinstance(value, (list, tuple)):
                pending.extend(value)
        return size

    def _evict_stream_cache(self, turn_stream_id: str) -> None:
        self._states.pop(turn_stream_id, None)
        self._terminal_state_sizes.pop(turn_stream_id, None)
        self._event_ids.pop(turn_stream_id, None)
        self._event_ids_loaded.discard(turn_stream_id)
        self._replay_events.pop(turn_stream_id, None)
        # 被淘汰的流不再需要串行锁；锁字典必须随缓存一起收敛，否则每处理一个
        # 历史 Turn 都会永久留下 asyncio.Lock，进程内存随会话总量无界增长。
        # 锁被持有时说明仍有协程在提交或等待同一 Turn，此时绝不能移除，否则
        # 等待者与新锁会并行进入同一临界区，重新破坏 event_seq 串行性。
        lock = self._locks.get(turn_stream_id)
        if lock is not None and not lock.users:
            self._locks.pop(turn_stream_id, None)

    def _touch_cached_state(
        self,
        turn_stream_id: str,
        state: dict[str, Any],
        *,
        size_bytes: int | None = None,
    ) -> None:
        # dict 的插入顺序就是进程内 LRU。业务事实始终在 JSONL/state snapshot，
        # 这里的终态状态只用于加速最近访问，不能随着历史会话无限增长。
        self._states.pop(turn_stream_id, None)
        self._states[turn_stream_id] = state
        if size_bytes is not None:
            self._terminal_state_sizes[turn_stream_id] = (state, size_bytes)
        elif str(state.get("stream_status")) not in TERMINAL_STREAM_STATUSES:
            self._terminal_state_sizes.pop(turn_stream_id, None)
        self._prune_terminal_cache(protected_stream_id=turn_stream_id)

    def _prune_terminal_cache(self, *, protected_stream_id: str | None) -> None:
        terminal_entries: list[tuple[str, int]] = []
        for stream_id, state in self._states.items():
            if str(state.get("stream_status")) not in TERMINAL_STREAM_STATUSES:
                continue
            cached_size = self._terminal_state_sizes.get(stream_id)
            if cached_size is None or cached_size[0] is not state:
                raise RuntimeError(
                    "消息流终态缓存大小与状态对象不一致: "
                    f"turn_stream_id={stream_id}"
                )
            terminal_entries.append((stream_id, cached_size[1]))
        total_bytes = sum(size for _, size in terminal_entries)
        while (
            len(terminal_entries) > MESSAGE_STREAM_TERMINAL_CACHE_MAX_ENTRIES
            or total_bytes > MESSAGE_STREAM_TERMINAL_CACHE_MAX_BYTES
        ):
            candidate_index = next(
                (
                    index
                    for index, (stream_id, _) in enumerate(terminal_entries)
                    if stream_id != protected_stream_id
                    and not self._subscriptions.get(stream_id)
                    and not self._readers.get(stream_id)
                ),
                None,
            )
            if candidate_index is None:
                # 当前请求使用中的单个超大终态允许暂留；下一条流进入时会把它淘汰。
                break
            stream_id, size = terminal_entries.pop(candidate_index)
            total_bytes -= size
            self._evict_stream_cache(stream_id)


    @asynccontextmanager
    async def _lock_for(self, turn_stream_id: str) -> AsyncIterator[None]:
        state = self._locks.get(turn_stream_id)
        if state is None:
            state = self._locks[turn_stream_id] = _StreamLock()
        state.users += 1
        try:
            async with state.lock:
                yield
        finally:
            state.users -= 1
            if not state.users and turn_stream_id not in self._states:
                del self._locks[turn_stream_id]

    async def _persist_state_snapshot(
        self,
        session_id: str,
        turn_stream_id: str,
    ) -> None:
        # 每条流只有一个 writer；写入期间仅保留最新待写版本，不积压历史快照。
        while (state := self._pending_snapshots.pop(turn_stream_id, None)) is not None:
            await run_sync_shielded(
                self._write_state_snapshot, session_id, turn_stream_id, state,
            )

    def _on_snapshot_task_done(
        self,
        turn_stream_id: str,
        task: asyncio.Task[None],
    ) -> None:
        if self._snapshot_tasks.get(turn_stream_id) is task:
            self._snapshot_tasks.pop(turn_stream_id, None)
            self._pending_snapshots.pop(turn_stream_id, None)
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception:
            # 事件日志已经是恢复事实；快照失败不能静默吞掉，后续恢复会重放
            # 快照尾部事件，同时把具体异常保留在后端日志中。
            logger.exception(
                "消息流状态快照异步写入失败: turn_stream_id=%s",
                turn_stream_id,
            )

    def _schedule_state_snapshot(
        self,
        session_id: str,
        turn_stream_id: str,
        state: Mapping[str, Any],
    ) -> asyncio.Task[None]:
        # 已提交状态只被整体替换；合并派生快照不改变事件日志的恢复边界。
        self._pending_snapshots[turn_stream_id] = state
        running = self._snapshot_tasks.get(turn_stream_id)
        if running is not None and not running.done():
            return running
        task = asyncio.create_task(
            self._persist_state_snapshot(
                session_id,
                turn_stream_id,
            )
        )
        self._snapshot_tasks[turn_stream_id] = task
        task.add_done_callback(
            lambda finished: self._on_snapshot_task_done(
                turn_stream_id,
                finished,
            )
        )
        return task

    def _stream_dir(self, session_id: str) -> Path:
        return (
            self._path_resolver.resolve_session_node_for_runtime(session_id)
            / "message_streams"
        )

    @staticmethod
    def _validate_stream_id(turn_stream_id: str, *, context: str) -> None:
        """逻辑流标识只作单一文件名，不解释路径、不归一或回退。"""
        if (
            not isinstance(turn_stream_id, str)
            or not turn_stream_id
            or turn_stream_id in {".", ".."}
            or any(char in turn_stream_id for char in ("/", "\\", ":"))
            or any(ord(char) < 32 or ord(char) == 127 for char in turn_stream_id)
        ):
            raise _report_read_failure(
                MessageStreamError(f"消息流标识必须是单一不透明文件名: {context} field=turn_stream_id"),
                diagnostic=f"消息流标识非法: value={turn_stream_id!r}",
            )

    def _stream_path(self, session_id: str, turn_stream_id: str) -> Path:
        self._validate_stream_id(turn_stream_id, context=f"session_id={session_id} artifact=events")
        return self._stream_dir(session_id) / f"{turn_stream_id}.jsonl"

    def _state_path(self, session_id: str, turn_stream_id: str) -> Path:
        self._validate_stream_id(turn_stream_id, context=f"session_id={session_id} artifact=state")
        return self._stream_dir(session_id) / f"{turn_stream_id}.state.json"

    def _index_path(self, session_id: str) -> Path:
        return self._stream_dir(session_id) / "index.json"

    def _stream_index(self, session_id: str) -> MessageStreamIndex:
        return MessageStreamIndex(self._stream_dir(session_id))

    def _publish_current_stream(
        self, session_id: str, mapping: Mapping[str, dict[str, str]], state: Mapping[str, Any],
    ) -> None:
        activities = self._stream_index(session_id)
        if not activities.available():
            activities.prepare()
        self._write_index(session_id, mapping)
        try:
            activities.recover(state, current=True)
        except Exception:
            # 原定位已发布，索引失效时不能把旧候选或空页当作新流的事实。
            self._failed_activity_indexes.add(session_id)
            raise

    def _applied_event_ids_path(self, session_id: str, turn_stream_id: str) -> Path:
        self._validate_stream_id(turn_stream_id, context=f"session_id={session_id} artifact=applied_event_ids")
        return self._stream_dir(session_id) / f"{turn_stream_id}.applied-event-ids.json"

    def _read_applied_event_ids_file(
        self,
        session_id: str,
        turn_stream_id: str,
        *,
        thread_id: str,
        turn_id: str,
    ) -> dict[str, dict[str, Any]]:
        path = native_io_path(self._applied_event_ids_path(session_id, turn_stream_id))
        context = f"session_id={session_id} turn_stream_id={turn_stream_id} artifact=applied_event_ids"
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise _report_read_failure(
                MessageStreamError(f"消息流已应用 event_id 记录损坏: {context}"),
                cause=error, diagnostic=f"消息流已应用event_id读取失败: path={path}",
            ) from error
        if not isinstance(raw, dict):
            raise _report_read_failure(
                MessageStreamError(f"消息流已应用 event_id 记录必须是对象: {context}"),
                diagnostic=f"消息流已应用event_id记录非法: path={path} record={raw!r}",
            )
        entries: dict[str, dict[str, Any]] = {}
        for key, value in raw.items():
            try:
                if not isinstance(value, dict):
                    raise MessageStreamError(f"消息流已应用 event_id 记录项非法: {context}")
                event_id, *_ = self._validate_event_record(
                    value,
                    context=context,
                    expected_session_id=session_id,
                    expected_thread_id=thread_id,
                    expected_turn_id=turn_id,
                    expected_turn_stream_id=turn_stream_id,
                )
                if key != event_id:
                    raise MessageStreamError(f"消息流已应用 event_id 与索引键不一致: {context}")
            except MessageStreamError as error:
                _report_read_failure(error, diagnostic=f"消息流已应用event_id记录校验失败: path={path} event_id={key!r} record={value!r}")
                raise
            entries[key] = value
        return entries

    def _write_applied_event_ids_file(
        self,
        session_id: str,
        turn_stream_id: str,
        entries: Mapping[str, Mapping[str, Any]],
    ) -> None:
        path = self._applied_event_ids_path(session_id, turn_stream_id)
        atomic_write(path, json.dumps(
            dict(entries), ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8"))

    def _event_ids_from_records(
        self,
        session_id: str,
        turn_stream_id: str,
        records: Sequence[MessageStreamRecord],
        *,
        thread_id: str,
        turn_id: str,
    ) -> dict[str, dict[str, Any]]:
        """构成唯一的 event_id 幂等查找表。

        保留窗口裁剪会物理移除旧事件记录；显式 event_id 的已应用事实由
        ``*.applied-event-ids.json`` 在裁剪时归档，必须与保留日志合并，否则旧
        id 会被遗忘并静默重复应用副作用。保留记录是权威正文，优先采用。
        """
        event_ids = {
            str(record.event["event_id"]): record.applied_event or record.event
            for record in records
        }
        for event_id, event in self._read_applied_event_ids_file(
            session_id,
            turn_stream_id,
            thread_id=thread_id,
            turn_id=turn_id,
        ).items():
            event_ids.setdefault(event_id, event)
        return event_ids

    def _empty_state(
        self,
        *,
        session_id: str,
        thread_id: str,
        turn_id: str,
        turn_stream_id: str,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "turn_stream_id": turn_stream_id,
            "job_id": job_id,
            "workspace_id": self._workspace_id,
            "snapshot_seq": 0,
            "stream_status": "open",
            "agent_loop_status": "running",
            "current_model_call_id": None,
            "current_attempt": 0,
            "blocks": [],
            "tool_calls": [],
            "tool_executions": [],
            "model_calls": [],
            "activities": [],
            "resource_refs": [],
            "active_state": None,
            "interrupt_state": None,
            "failure": None,
            "recovery": None,
            "resumable": True,
        }


    @staticmethod
    def _validate_event_identity_fields(
        payload: Mapping[str, Any],
        identity_fields: Mapping[str, Any],
        *,
        context: str = "",
    ) -> None:
        """校验信封身份与 payload 身份一致，禁止同一事件出现两套归属。"""
        location = f" {context}" if context else ""
        for field_name, envelope_value in identity_fields.items():
            payload_value = payload.get(field_name)
            for value, source in (
                (envelope_value, "信封"),
                (payload_value, "payload"),
            ):
                if value is not None and (
                    not isinstance(value, str) or not value
                ):
                    raise MessageStreamError(
                        "消息流身份字段必须是非空字符串: "
                        f"field={field_name} source={source}{location}"
                    )
            if (
                envelope_value is not None
                and payload_value is not None
                and envelope_value != payload_value
            ):
                raise MessageStreamError(
                    "消息流信封与 payload 身份不一致: "
                    f"field={field_name}{location}"
                )

    @staticmethod
    def _validate_event_record(
        event: Mapping[str, Any],
        *,
        context: str,
        expected_session_id: str | None = None,
        expected_turn_id: str | None = None,
        expected_thread_id: str | None = None,
        expected_turn_stream_id: str | None = None,
    ) -> tuple[str, str, str, int, str]:
        event_id = event.get("event_id")
        session_id = event.get("session_id")
        thread_id = event.get("thread_id")
        turn_id = event.get("turn_id")
        turn_stream_id = event.get("turn_stream_id")
        event_seq = event.get("event_seq")
        event_type = event.get("type")
        payload = event.get("payload")
        if not isinstance(event_id, str) or not event_id:
            raise MessageStreamError(f"消息流事件缺少 event_id: {context}")
        if not isinstance(session_id, str) or not session_id:
            raise MessageStreamError(f"消息流事件缺少 session_id: {context}")
        if not isinstance(thread_id, str) or not thread_id:
            raise MessageStreamError(f"消息流事件缺少 thread_id: {context}")
        if not isinstance(turn_id, str) or not turn_id:
            raise MessageStreamError(f"消息流事件缺少 turn_id: {context}")
        if not isinstance(turn_stream_id, str) or not turn_stream_id:
            raise MessageStreamError(f"消息流事件缺少 turn_stream_id: {context}")
        if (
            isinstance(event_seq, bool)
            or not isinstance(event_seq, int)
            or event_seq <= 0
        ):
            raise MessageStreamError(f"消息流事件序号非法: {context}")
        if not isinstance(event_type, str) or not event_type:
            raise MessageStreamError(f"消息流事件缺少 type: {context}")
        if not isinstance(payload, dict):
            raise MessageStreamError(
                f"消息流事件 payload 必须是对象: {context}"
            )
        MessageStreamStore._validate_event_identity_fields(
            payload,
            {
                field_name: event.get(field_name)
                for field_name in (
                    "model_call_id",
                    "block_id",
                    "tool_call_id",
                    "tool_invocation_id",
                    "tool_attempt_id",
                    "tool_execution_id",
                    "workspace_id",
                )
            },
            context=context,
        )
        expected_values = (
            ("session_id", session_id, expected_session_id),
            ("thread_id", thread_id, expected_thread_id),
            ("turn_id", turn_id, expected_turn_id),
            ("turn_stream_id", turn_stream_id, expected_turn_stream_id),
        )
        for field_name, actual, expected in expected_values:
            if expected is not None and actual != expected:
                raise MessageStreamError(
                    "消息流事件关联键不匹配: "
                    f"{context} field={field_name}"
                )
        return event_id, session_id, turn_id, event_seq, turn_stream_id

    @staticmethod
    def _incomplete_record(line: bytes, error: ValueError) -> bool:
        # 仅在无换行的错误路径区分 JSON 意外 EOF 和语法损坏。
        if isinstance(error, UnicodeDecodeError) and error.reason != "unexpected end of data":
            return False
        if not line.startswith(b"{"):
            return False
        try:
            from_json(line)
        except ValueError as syntax:
            return str(syntax).startswith("EOF while parsing")
        return False

    def _iter_records(
        self,
        path: Path,
        *,
        expected_session_id: str,
        expected_turn_stream_id: str,
    ) -> Iterator[MessageStreamRecord]:
        context = f"session_id={expected_session_id} turn_stream_id={expected_turn_stream_id} artifact=events"
        if not path.is_file():
            return
        seen_event_ids: set[str] = set()
        expected_turn_id: str | None = None
        expected_thread_id: str | None = None
        previous_event_seq: int | None = None
        valid_offset = 0
        raw = None
        try:
            with path.open("rb") as stream:
                for line in stream:
                    next_offset = valid_offset + len(line)
                    if not line.strip():
                        valid_offset = next_offset
                        continue
                    try:
                        raw = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError) as error:
                        if line.endswith(b"\n") or not self._incomplete_record(line, error):
                            raise MessageStreamError(f"消息流事件日志记录损坏: {context}") from error
                        with path.open("r+b") as repair_stream:
                            repair_stream.truncate(valid_offset)
                        logger.warning("已丢弃消息流日志末尾未提交记录: path=%s", path)
                        break
                    if not isinstance(raw, dict):
                        raise MessageStreamError(f"消息流记录必须是对象: {context}")
                    event = raw.get("event")
                    checkpoint = raw.get("checkpoint")
                    if not isinstance(event, dict) or not isinstance(checkpoint, dict):
                        raise MessageStreamError(
                            f"消息流记录缺少 event/checkpoint: {context}"
                        )
                    event_id, _, event_turn_id, event_seq, _ = self._validate_event_record(
                        event,
                        context=context,
                        expected_session_id=expected_session_id,
                        expected_turn_id=expected_turn_id,
                        expected_thread_id=expected_thread_id,
                        expected_turn_stream_id=expected_turn_stream_id,
                    )
                    if expected_thread_id is None:
                        expected_thread_id = event["thread_id"]
                    if expected_turn_id is None:
                        expected_turn_id = event_turn_id
                    if previous_event_seq is not None and event_seq != previous_event_seq + 1:
                        raise MessageStreamError(
                            "消息流事件序号不连续: "
                            f"{context} previous={previous_event_seq} current={event_seq}"
                        )
                    if event_id in seen_event_ids:
                        raise MessageStreamError(
                            f"消息流日志包含重复 event_id: {context}"
                        )
                    applied_event = raw.get("applied_event")
                    if applied_event is not None:
                        if not isinstance(applied_event, dict):
                            raise MessageStreamError(f"消息流幂等事件必须是对象: {context}")
                        self._validate_event_record(
                            applied_event,
                            context=context,
                            expected_session_id=expected_session_id,
                            expected_thread_id=expected_thread_id,
                            expected_turn_id=expected_turn_id,
                            expected_turn_stream_id=expected_turn_stream_id,
                        )
                        if self._event_for_log(applied_event) != event:
                            raise MessageStreamError(f"消息流幂等事件与展示事件不一致: {context}")
                    if not line.endswith(b"\n"):
                        # 完整末条先通过身份、顺序及幂等校验，补齐分隔后才交付。
                        with path.open("ab") as repair_stream:
                            repair_stream.write(b"\n")
                    yield MessageStreamRecord(
                        event=event,
                        checkpoint=checkpoint,
                        applied_event=applied_event,
                    )
                    if not line.endswith(b"\n"):
                        break
                    seen_event_ids.add(event_id)
                    previous_event_seq = event_seq
                    valid_offset = next_offset
        except MessageStreamError as error:
            _report_read_failure(error, diagnostic=f"消息流事件日志校验失败: path={path} record={raw!r}")
            raise
        except (OSError, UnicodeDecodeError) as error:
            raise _report_read_failure(
                MessageStreamError(f"消息流事件日志读取失败: {context} error_type={type(error).__name__} errno={getattr(error, 'errno', None)}"),
                cause=error, diagnostic=f"消息流事件日志读取失败: path={path}",
            ) from error

    def _read_records(
        self,
        path: Path,
        *,
        expected_session_id: str,
        expected_turn_stream_id: str,
    ) -> list[MessageStreamRecord]:
        return list(
            self._iter_records(
                path,
                expected_session_id=expected_session_id,
                expected_turn_stream_id=expected_turn_stream_id,
            )
        )

    def _read_state_snapshot(
        self,
        session_id: str,
        turn_stream_id: str,
    ) -> dict[str, Any] | None:
        path = self._state_path(session_id, turn_stream_id)
        context = f"session_id={session_id} turn_stream_id={turn_stream_id} artifact=state"
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise _report_read_failure(
                MessageStreamError(f"消息流状态快照损坏: {context} error_type={type(error).__name__}"),
                cause=error, diagnostic=f"消息流状态快照读取失败: path={path}",
            ) from error
        if not isinstance(raw, dict):
            raise _report_read_failure(
                MessageStreamError(f"消息流状态快照必须是对象: {context}"),
                diagnostic=f"消息流状态快照必须是对象: path={path} record={raw!r}",
            )
        return raw

    @staticmethod
    def _validate_state_snapshot(
        state: Mapping[str, Any],
        *,
        session_id: str,
        thread_id: str,
        turn_id: str,
        turn_stream_id: str,
        last_event_seq: int,
    ) -> int:
        context = f"session_id={session_id} turn_stream_id={turn_stream_id} artifact=state"
        for field_name, expected in (
            ("session_id", session_id),
            ("thread_id", thread_id),
            ("turn_id", turn_id),
            ("turn_stream_id", turn_stream_id),
        ):
            if state.get(field_name) != expected:
                raise _report_read_failure(
                    MessageStreamError(f"消息流状态快照关联键不匹配: {context} field={field_name}"),
                    diagnostic=f"消息流快照关联键不匹配: field={field_name} expected={expected!r} actual={state.get(field_name)!r}",
                )
        snapshot_seq = state.get("snapshot_seq")
        if (
            isinstance(snapshot_seq, bool)
            or not isinstance(snapshot_seq, int)
            or snapshot_seq < 0
            or snapshot_seq > last_event_seq
        ):
            raise _report_read_failure(
                MessageStreamError(f"消息流状态快照序号非法: {context} field=snapshot_seq last_event_seq={last_event_seq}"),
                diagnostic=f"消息流快照序号非法: snapshot_seq={snapshot_seq!r} last_event_seq={last_event_seq}",
            )
        return snapshot_seq

    def _write_state_snapshot(
        self,
        session_id: str,
        turn_stream_id: str,
        state: Mapping[str, Any],
    ) -> None:
        atomic_write(
            self._state_path(session_id, turn_stream_id),
            lambda stream: json.dump(dict(state), stream, ensure_ascii=False, separators=(",", ":")),
            sync_directory=False,
        )

    def _write_index(self, session_id: str, mapping: Mapping[str, dict[str, str]]) -> None:
        atomic_write(
            self._index_path(session_id),
            lambda stream: json.dump({"format_version": 2, "threads": dict(mapping)}, stream,
                                     ensure_ascii=False, separators=(",", ":")),
            sync_directory=False,
        )

    @staticmethod
    def _event_for_log(event: Mapping[str, Any]) -> dict[str, Any]:
        return {
            **dict(event),
            "payload": bound_json_value(
                event.get("payload", {}),
                max_bytes=MESSAGE_STREAM_EVENT_MAX_PAYLOAD_BYTES,
            ),
        }

    @staticmethod
    def _encode_record(event: Mapping[str, Any], applied_event: Mapping[str, Any] | None) -> bytes:
        raw: dict[str, Any] = {"event": event, "checkpoint": {}}
        if applied_event is not None:
            # 展示正文仍有界；显式重试必须保留原事件，不能把截断后的正文当作输入。
            raw["applied_event"] = applied_event
        return json.dumps(
            raw,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"

    def _compact_stream_log(
        self,
        session_id: str,
        path: Path,
        turn_stream_id: str,
        *,
        thread_id: str,
        turn_id: str,
    ) -> None:
        """保留最近事件，使用最新 state snapshot 继续完整恢复。"""
        retained: deque[tuple[MessageStreamRecord, int]] = deque()
        retained_bytes = 0
        records_before = 0
        archived = self._read_applied_event_ids_file(
            session_id, turn_stream_id, thread_id=thread_id, turn_id=turn_id,
        )
        archive_changed = False
        for record in self._iter_records(
            path, expected_session_id=session_id, expected_turn_stream_id=turn_stream_id,
        ):
            records_before += 1
            encoded_size = len(self._encode_record(record.event, record.applied_event))
            retained.append((record, encoded_size))
            retained_bytes += encoded_size
            while len(retained) > 1 and retained_bytes > MESSAGE_STREAM_RETAINED_BYTES:
                removed, removed_size = retained.popleft()
                retained_bytes -= removed_size
                if removed.applied_event is not None:
                    archived[str(removed.applied_event["event_id"])] = removed.applied_event
                    archive_changed = True
        retained_records = [record for record, _ in retained]
        # 先发布被移出日志的幂等事实；失败时原日志仍完整，可以沿同一恢复入口重试。
        if archive_changed:
            self._write_applied_event_ids_file(session_id, turn_stream_id, archived)
        temp_path = path.with_name(f".{path.name}.compact.tmp")
        with temp_path.open("wb") as stream:
            for record in retained_records:
                stream.write(self._encode_record(record.event, record.applied_event))
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(path)
        self._event_ids[turn_stream_id] = archived
        self._event_ids[turn_stream_id].update(
            (str(record.event["event_id"]), record.applied_event or record.event)
            for record in retained_records
        )
        self._event_ids_loaded.add(turn_stream_id)
        self._replay_events[turn_stream_id] = {
            int(record.event["event_seq"]): record.applied_event or record.event
            for record in retained_records
        }
        logger.warning(
            "消息流超过保留上限，已保留尾部事件并依赖 snapshot 恢复: "
            "turn_stream_id=%s records_before=%d records_after=%d bytes_after=%d",
            turn_stream_id,
            records_before,
            len(retained_records),
            retained_bytes,
        )

    def _append_event(
        self,
        path: Path,
        record: MessageStreamRecord,
    ) -> bool:
        """在线程中完成事件追加，确保 fsync 不阻塞消息流事件循环。"""
        event = self._event_for_log(record.event)
        encoded = self._encode_record(event, record.applied_event)
        path.parent.mkdir(parents=True, exist_ok=True)
        needs_compaction = (
            path.is_file()
            and path.stat().st_size + len(encoded) > MESSAGE_STREAM_MAX_BYTES
        )
        with path.open("ab") as stream:
            stream.write(encoded)
            stream.flush()
            # 仅规范化且有界投影无损的普通文字可推迟同步。关键事件一并同步此前的尾文。
            payload = event["payload"]
            ordinary_text = (
                record.applied_event is None
                and event["type"] == "block.delta"
                and payload == record.event["payload"]
                and payload.get("operation") == "append"
                and payload.get("carrier_type") in ("text", "output_text", "reasoning", "reasoning_content", "thinking")
                and isinstance(payload.get("text"), str) and payload["text"]
                and payload.keys() <= {"model_call_id", "block_id", "block_index", "local_seq", "carrier_type", "operation", "text"}
                and isinstance(payload.get("block_id"), str)
                and isinstance(payload.get("model_call_id", ""), str)
                and all(type(payload.get(field, 0)) is int for field in ("block_index", "local_seq"))
            )
            if needs_compaction or not ordinary_text or self._should_write_state_snapshot(event["type"], event["event_seq"]):
                os.fsync(stream.fileno())
        return needs_compaction

    async def _persist_event(
        self, session_id: str, turn_stream_id: str, record: MessageStreamRecord,
    ) -> bool:
        path = self._stream_path(session_id, turn_stream_id)
        if not await asyncio.to_thread(self._append_event, path, record):
            return False
        # 裁剪与后台快照共用同一 writer：先结算旧版本，再写当前版本，
        # 才能移除旧事件。提交锁持有至整条链路结算，不会插入后续版本。
        await self._schedule_state_snapshot(
            session_id, turn_stream_id, record.checkpoint,
        )
        await asyncio.to_thread(
            self._compact_stream_log, session_id, path, turn_stream_id,
            thread_id=str(record.checkpoint["thread_id"]),
            turn_id=str(record.checkpoint["turn_id"]),
        )
        return True

    @staticmethod
    def _should_write_state_snapshot(event_type: str, event_seq: int) -> bool:
        return (
            event_type == "stream.opened"
            or event_type in {
                "stream.completed",
                "stream.interrupted",
                "stream.failed",
            }
            or event_seq % MESSAGE_STREAM_SNAPSHOT_INTERVAL_EVENTS == 0
        )

    def _read_index(self, session_id: str) -> dict[str, dict[str, str]]:
        path = self._index_path(session_id)
        context = f"session_id={session_id} artifact=index"
        if not path.is_file():
            return {}
        raw = None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("format_version") != 2:
                raise MessageStreamError(f"消息流索引格式不兼容，需要显式 thread 索引: {context}")
            threads = raw.get("threads")
            if not isinstance(threads, dict):
                raise MessageStreamError(f"消息流索引 threads 必须是对象: {context}")
            for thread_id, turns in threads.items():
                validate_thread_id(thread_id)
                if not isinstance(turns, dict):
                    raise MessageStreamError(f"消息流 thread 索引损坏: {context}")
                for turn_id, stream_id in turns.items():
                    if not isinstance(turn_id, str) or not turn_id:
                        raise MessageStreamError(f"消息流 thread 索引损坏: {context}")
                    self._validate_stream_id(stream_id, context=context)
        except MessageStreamError as error:
            _report_read_failure(error, diagnostic=f"消息流索引校验失败: path={path} record={raw!r}")
            raise
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise _report_read_failure(
                MessageStreamError(f"消息流索引读取失败: {context} error_type={type(error).__name__}"),
                cause=error, diagnostic=f"消息流索引读取失败: path={path} record={raw!r}",
            ) from error
        return threads

    async def _load_state_locked(self, session_id: str, turn_stream_id: str) -> dict[str, Any]:
        cached = self._states.get(turn_stream_id)
        if cached is None:
            await self._load_state_from_disk(session_id, turn_stream_id)
            cached = self._states[turn_stream_id]
        else:
            self._touch_cached_state(turn_stream_id, cached)
        return cached

    async def _load_state_from_disk(self, session_id: str, turn_stream_id: str) -> None:
        # 调用方持有原 Turn 锁；worker 完整校验后，缓存只在事件循环中统一发布。
        state, event_ids, replay_events = await run_sync_shielded(self._read_state_from_disk, session_id, turn_stream_id)
        size_bytes = (
            await run_sync_shielded(self._cached_stream_size_bytes, state, event_ids)
            if state["stream_status"] in TERMINAL_STREAM_STATUSES else None
        )
        self._event_ids[turn_stream_id] = event_ids
        self._event_ids_loaded.add(turn_stream_id)
        self._replay_events[turn_stream_id] = replay_events
        self._touch_cached_state(turn_stream_id, state, size_bytes=size_bytes)

    def _read_state_from_disk(
        self,
        session_id: str,
        turn_stream_id: str,
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
        path = self._stream_path(session_id, turn_stream_id)
        records = self._read_records(
            path,
            expected_session_id=session_id,
            expected_turn_stream_id=turn_stream_id,
        )
        if not records:
            raise MessageStreamNotFoundError(
                f"消息流不存在: session_id={session_id} turn_stream_id={turn_stream_id}"
            )
        state = self._read_state_snapshot(session_id, turn_stream_id)
        if state is None:
            if int(records[0].event["event_seq"]) != 1:
                raise MessageStreamError(
                    "消息流状态快照缺失且事件日志已经被裁剪: "
                    f"session_id={session_id} turn_stream_id={turn_stream_id}"
                )
            first_event = records[0].event
            if first_event.get("type") != "stream.opened":
                raise MessageStreamError(
                    "消息流状态快照缺失且事件日志不是完整流: "
                    f"session_id={session_id} turn_stream_id={turn_stream_id}"
                )
            state = self._empty_state(
                session_id=session_id,
                thread_id=str(first_event["thread_id"]),
                turn_id=str(first_event["turn_id"]),
                turn_stream_id=turn_stream_id,
                job_id=(
                    str(first_event["job_id"])
                    if first_event.get("job_id") is not None
                    else None
                ),
            )
            for record in records:
                state = apply_event(state, record.event)
                state["snapshot_seq"] = int(record.event["event_seq"])
        else:
            snapshot_seq = self._validate_state_snapshot(
                state,
                session_id=session_id,
                thread_id=str(records[0].event["thread_id"]),
                turn_id=str(records[0].event["turn_id"]),
                turn_stream_id=turn_stream_id,
                last_event_seq=int(records[-1].event["event_seq"]),
            )
            if (
                int(records[-1].event["event_seq"]) > snapshot_seq
                and int(records[0].event["event_seq"]) > snapshot_seq + 1
            ):
                raise MessageStreamError(
                    "消息流状态快照与事件日志之间存在不可恢复间隙: "
                    f"session_id={session_id} turn_stream_id={turn_stream_id} "
                    f"snapshot_seq={snapshot_seq} first_event_seq={records[0].event['event_seq']}"
                )
            for record in records:
                event_seq = int(record.event.get("event_seq", 0))
                if event_seq > snapshot_seq:
                    state = apply_event(state, record.event)
                    state["snapshot_seq"] = event_seq
        stored_workspace_id = state.get("workspace_id")
        if (
            self._workspace_id is not None
            and stored_workspace_id is not None
            and stored_workspace_id != self._workspace_id
        ):
            raise _report_read_failure(
                MessageStreamError("消息流状态快照 workspace_id 不匹配: "
                                   f"session_id={session_id} turn_stream_id={turn_stream_id} expected={self._workspace_id}"),
                diagnostic=f"消息流快照工作区不匹配: actual={stored_workspace_id!r}",
            )
        if self._workspace_id is not None:
            state["workspace_id"] = self._workspace_id
        backfill_lifecycle_metadata(state, [record.event for record in records])
        event_ids = self._event_ids_from_records(
            session_id,
            turn_stream_id,
            records,
            thread_id=str(state["thread_id"]),
            turn_id=str(state["turn_id"]),
        )
        return state, event_ids, {
            int(record.event["event_seq"]): record.applied_event or record.event
            for record in records
        }

    def _load_event_ids_from_disk(
        self, session_id: str, turn_stream_id: str, *, thread_id: str, turn_id: str,
    ) -> None:
        if turn_stream_id in self._event_ids_loaded:
            return
        records = self._read_records(
            self._stream_path(session_id, turn_stream_id),
            expected_session_id=session_id,
            expected_turn_stream_id=turn_stream_id,
        )
        self._event_ids[turn_stream_id] = self._event_ids_from_records(
            session_id,
            turn_stream_id,
            records,
            thread_id=thread_id,
            turn_id=turn_id,
        )
        self._event_ids_loaded.add(turn_stream_id)
        self._replay_events[turn_stream_id] = {
            int(record.event["event_seq"]): record.applied_event or record.event
            for record in records
        }

    async def open(
        self,
        *,
        session_id: str,
        thread_id: str,
        turn_id: str,
        turn_stream_id: str | None = None,
        job_id: str | None = None,
        execution_id: str | None = None,
        started_at: str | None = None,
    ) -> MessageStreamWriter:
        validate_thread_id(thread_id)
        self._path_resolver.resolve_thread_node(session_id, thread_id)
        if turn_stream_id is not None:
            self._validate_stream_id(turn_stream_id, context=f"session_id={session_id} artifact=request")
        async with self._index_locks.lock_for(session_id):
            index = await run_sync_shielded(self._read_index, session_id)
            activities = self._stream_index(session_id)
            exact = None
            if execution_id is not None and turn_stream_id is None and activities.available():
                exact = await run_sync_shielded(activities.execution_stream, thread_id, turn_id, execution_id)
            resolved_stream_id = turn_stream_id or (exact.stream_id if exact else index.get(thread_id, {}).get(turn_id))
            if resolved_stream_id is not None:
                async with self._lock_for(resolved_stream_id):
                    record = await run_sync_shielded(activities.stream, resolved_stream_id) if activities.available() else None
                    if record is not None and record.expired:
                        self._require_stream_scope(record, thread_id, turn_id, execution_id if turn_stream_id else None)
                        if turn_stream_id or execution_id is None or record.execution_id == execution_id:
                            raise MessageStreamExpiredError(resolved_stream_id)
                        # 回收前已由原执行 owner 核验精确终态。新准入只创建自己的流。
                        resolved_stream_id = None
                    else:
                        previous = await self._load_retained_state(session_id, resolved_stream_id, record)
                        if (previous["session_id"], previous["thread_id"], previous["turn_id"]) != (session_id, thread_id, turn_id):
                            raise MessageStreamError("消息流关联键不匹配")
                        previous_execution = record.execution_id if record else previous.get("execution_id")
                        if execution_id is not None and previous_execution != execution_id:
                            if turn_stream_id is not None or previous["stream_status"] not in TERMINAL_STREAM_STATUSES:
                                raise MessageStreamError("前序消息流尚未结束或指定流属于其它 execution")
                            resolved_stream_id = None
            if resolved_stream_id is None:
                resolved_stream_id = create_prefixed_id("strm")
                self._validate_stream_id(resolved_stream_id, context=f"session_id={session_id} artifact=generated")
                state = self._empty_state(
                    session_id=session_id,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    turn_stream_id=resolved_stream_id,
                    job_id=job_id,
                )
                self._states[resolved_stream_id] = state
                writer = MessageStreamWriter(
                    self,
                    session_id=session_id,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    turn_stream_id=resolved_stream_id,
                    job_id=job_id,
                )
                opened = {"status": "open"}
                if execution_id is not None:
                    opened["execution_id"] = execution_id
                if started_at is not None:
                    opened["started_at"] = started_at
                await writer.commit("stream.opened", opened)
                index.setdefault(thread_id, {})[turn_id] = resolved_stream_id
                await run_sync_shielded(self._publish_current_stream, session_id, index, self._cached_state(resolved_stream_id))
                self._set_active_thread_stream(session_id, thread_id, resolved_stream_id, created_here=True)
                return writer
            if not self._is_terminal_snapshot(previous):
                self._set_active_thread_stream(session_id, thread_id, resolved_stream_id)
            return MessageStreamWriter(
                self, session_id=session_id, thread_id=thread_id, turn_id=turn_id,
                turn_stream_id=resolved_stream_id, job_id=job_id or previous.get("job_id"),
            )

    @staticmethod
    def _require_stream_scope(record: StreamRecord, thread_id: str, turn_id: str | None, execution_id: str | None) -> None:
        if (record.thread_id, record.turn_id) != (thread_id, turn_id) or (
            execution_id is not None and record.execution_id != execution_id
        ):
            raise MessageStreamNotFoundError("消息流关联键不匹配，请核对 Thread、Turn 和执行身份")

    async def _load_retained_state(
        self, session_id: str, stream_id: str, record: StreamRecord | None,
    ) -> dict[str, Any]:
        if record is not None and record.expired:
            raise MessageStreamExpiredError(stream_id)
        if record is not None and stream_id not in self._states:
            await run_sync_shielded(self._require_process_files, session_id, stream_id, record.process_files or 1)
        return await self._load_state_locked(session_id, stream_id)

    def _pin_stream(self, stream_id: str, scope: ExitStack) -> None:
        self._readers[stream_id] = self._readers.get(stream_id, 0) + 1

        def release() -> None:
            self._readers[stream_id] -= 1
            if not self._readers[stream_id]:
                del self._readers[stream_id]

        scope.callback(release)

    async def admit_public_read(
        self, session_id: str, thread_id: str, read: MessageStreamRead, *,
        admission: AbstractAsyncContextManager[None],
    ) -> None:
        """逻辑可读性检查和登记占用共用原目录准入，随后才读取正文。"""
        key = session_id, thread_id
        async with admission:
            await run_sync_shielded(self._path_resolver.resolve_readable_thread_node, session_id, thread_id)
            readers = self._public_reads.setdefault(key, set())
            readers.add(read)

            def release() -> None:
                readers.remove(read)
                if not readers:
                    del self._public_reads[key]

            read.scope.callback(release)

    async def drain_thread_reads(self, session_id: str, thread_id: str) -> None:
        """目录拒绝新读后，结束目标订阅并等待原有限读取完成。"""
        readers = tuple(self._public_reads.get((session_id, thread_id), ()))
        await asyncio.gather(*(read.drain() for read in readers))

    async def open_existing(
        self,
        *,
        session_id: str,
        thread_id: str,
        turn_id: str,
        turn_stream_id: str | None = None,
        execution_id: str | None = None,
        read_scope: ExitStack | None = None,
    ) -> MessageStreamWriter:
        """只读取已持久化的消息流，不为历史查询创建空流。"""
        validate_thread_id(thread_id)
        self._path_resolver.resolve_thread_node(session_id, thread_id)
        if turn_stream_id is not None:
            self._validate_stream_id(turn_stream_id, context=f"session_id={session_id} artifact=request")
        activities = self._stream_index(session_id)
        async with self._index_locks.lock_for(session_id):
            available = activities.available()
            exact = None
            if turn_stream_id is None and execution_id is not None and available:
                exact = await run_sync_shielded(activities.execution_stream, thread_id, turn_id, execution_id)
            resolved_stream_id = turn_stream_id or (exact.stream_id if exact else None)
            if resolved_stream_id is None:
                index = await run_sync_shielded(self._read_index, session_id)
                resolved_stream_id = index.get(thread_id, {}).get(turn_id)
        if resolved_stream_id is None:
            raise MessageStreamNotFoundError(
                f"消息流不存在: session_id={session_id} turn_id={turn_id}"
            )
        async with self._lock_for(resolved_stream_id):
            record = await run_sync_shielded(activities.stream, resolved_stream_id) if available else None
            if record is not None:
                self._require_stream_scope(record, thread_id, turn_id, execution_id)
                if record.expired:
                    raise MessageStreamExpiredError(resolved_stream_id)
            state = await self._load_retained_state(session_id, resolved_stream_id, record)
            if record is None and execution_id is not None and state.get("execution_id") != execution_id:
                raise MessageStreamNotFoundError(f"execution 消息流尚未建立: execution_id={execution_id}")
            if (state["session_id"], state["thread_id"], state["turn_id"]) != (session_id, thread_id, turn_id):
                raise MessageStreamError("消息流关联键不匹配")
            if read_scope is not None:
                self._pin_stream(resolved_stream_id, read_scope)
            return MessageStreamWriter(
                self, session_id=session_id, thread_id=thread_id, turn_id=turn_id,
                turn_stream_id=resolved_stream_id, job_id=state.get("job_id"),
            )

    async def requested_interrupt_id(self, admission: ExecutionAdmission) -> str | None:
        """冷恢复读取原 execution 的中断请求，无流时不创建记录。"""
        if admission.turn_id is None:
            return None
        with ExitStack() as scope:
            try:
                stream = await self.open_existing(
                    session_id=admission.session_id, thread_id=admission.thread_id,
                    turn_id=admission.turn_id, execution_id=admission.execution_id, read_scope=scope,
                )
            except (MessageStreamNotFoundError, MessageStreamExpiredError):
                return None
            state = await self.get_state(stream.turn_stream_id)
        interrupt = state.get("interrupt_state")
        return interrupt["request_id"] if isinstance(interrupt, Mapping) and interrupt.get("status") == "requested" else None

    async def publish_interrupt_terminal(
        self, owner: TurnTerminalStatusWriter, admission: ExecutionAdmission,
    ) -> None:
        turn_id = admission.turn_id
        if turn_id is None:
            raise ValueError("中断终态消息流需要真实 Turn")
        try:
            stream = await self.open_existing(
                session_id=admission.session_id, thread_id=admission.thread_id,
                turn_id=turn_id, execution_id=admission.execution_id,
            )
        except MessageStreamExpiredError as expired:
            stream = MessageStreamWriter(
                self, session_id=admission.session_id, thread_id=admission.thread_id, turn_id=turn_id,
                turn_stream_id=expired.turn_stream_id, job_id=admission.job_id,
            )
        await stream.close_from_execution(owner, admission)

    async def get_event(self, turn_stream_id: str, event_id: str) -> dict[str, Any] | None:
        """沿原消息流幂等事实查已提交事件，不产生新的事件或副作用。"""
        async with self._lock_for(turn_stream_id):
            state = self._cached_state(turn_stream_id)
            self._load_event_ids_from_disk(
                str(state["session_id"]), turn_stream_id,
                thread_id=str(state["thread_id"]), turn_id=str(state["turn_id"]),
            )
            return copy.deepcopy(self._event_ids[turn_stream_id].get(event_id))

    async def commit(
        self,
        turn_stream_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        model_call_id: str | None = None,
        block_id: str | None = None,
        tool_execution_id: str | None = None,
        tool_call_id: str | None = None,
        tool_invocation_id: str | None = None,
        tool_attempt_id: str | None = None,
        job_id: str | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        async with self._lock_for(turn_stream_id):
            return await self._commit_locked(
                turn_stream_id,
                event_type,
                payload,
                model_call_id=model_call_id,
                block_id=block_id,
                tool_execution_id=tool_execution_id,
                tool_call_id=tool_call_id,
                tool_invocation_id=tool_invocation_id,
                tool_attempt_id=tool_attempt_id,
                job_id=job_id,
                event_id=event_id,
            )

    async def _commit_locked(
        self,
        turn_stream_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        model_call_id: str | None = None,
        block_id: str | None = None,
        tool_execution_id: str | None = None,
        tool_call_id: str | None = None,
        tool_invocation_id: str | None = None,
        tool_attempt_id: str | None = None,
        job_id: str | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        """在已持有 Turn 锁的前提下提交单个业务事件。"""
        if message_stream_payload_field(event_type) is None:
            raise MessageStreamError(f"消息流事件类型未注册: {event_type}")
        if event_type == "stream.snapshot":
            raise MessageStreamError(
                "stream.snapshot 是控制帧，不得作为业务事件提交或消耗 event_seq"
            )
        payload = dict(payload)
        identity_fields = {
            "model_call_id": model_call_id,
            "block_id": block_id,
            "tool_call_id": tool_call_id,
            "tool_invocation_id": tool_invocation_id,
            "tool_attempt_id": tool_attempt_id,
            "tool_execution_id": tool_execution_id,
            "workspace_id": self._workspace_id,
        }
        for field_name, field_value in tuple(identity_fields.items()):
            if field_value is None:
                identity_fields[field_name] = payload.get(field_name)
        validate_event_payload(event_type, payload)
        self._validate_event_identity_fields(payload, identity_fields)
        for field_name, field_value in identity_fields.items():
            if field_value is not None and (
                field_name != "workspace_id" or event_type == "stream.snapshot"
            ):
                payload.setdefault(field_name, field_value)
        # 必须在 Turn 锁内读取缓存；模型生命周期事件和 provider delta
        # 可能并发提交，锁外捕获的旧 state 会让两个提交复用同一个 event_seq。
        cached = self._states.get(turn_stream_id)
        if cached is None:
            raise MessageStreamNotFoundError(
                f"消息流不存在: turn_stream_id={turn_stream_id}"
            )
        # 投影负责复制会改写的分支；这里只隔离 workspace_id 等顶层字段。
        # 每个 delta 预先深拷贝整棵历史状态，会抵消 block.delta 的局部复制。
        state = dict(cached)
        incoming_workspace_id = identity_fields["workspace_id"]
        stored_workspace_id = state.get("workspace_id")
        if (
            incoming_workspace_id is not None
            and stored_workspace_id is not None
            and incoming_workspace_id != stored_workspace_id
        ):
            raise MessageStreamError(
                "消息流事件 workspace_id 与当前流不匹配: "
                f"turn_stream_id={turn_stream_id} "
                f"expected={stored_workspace_id} actual={incoming_workspace_id}"
            )
        if stored_workspace_id is None and incoming_workspace_id is not None:
            state["workspace_id"] = incoming_workspace_id
        if event_id is not None:
            self._load_event_ids_from_disk(
                str(state["session_id"]),
                turn_stream_id,
                thread_id=str(state["thread_id"]),
                turn_id=str(state["turn_id"]),
            )
            previous = self._event_ids.get(turn_stream_id, {}).get(event_id)
            previous_payload = previous.get("payload") if previous is not None else None
            allowed_interrupt_duplicate = (
                event_type == "interrupt.requested"
                and previous is not None
                and previous.get("type") == "interrupt.rejected"
                and isinstance(previous_payload, dict)
                and previous_payload.get("interrupt_request_id")
                == payload.get("interrupt_request_id")
                and previous_payload.get("reason")
                in {"already_interrupting", "already_terminal"}
            )
            identity_conflict = (
                previous is not None
                and (
                    previous.get("type") != event_type
                    or previous.get("payload") != payload
                    or any(
                        field_value is not None
                        and (
                            previous.get(field_name)
                            or (
                                previous_payload.get(field_name)
                                if isinstance(previous_payload, Mapping)
                                else None
                            )
                        ) != field_value
                        for field_name, field_value in identity_fields.items()
                    )
                )
            )
            if identity_conflict and not allowed_interrupt_duplicate:
                raise MessageStreamError(
                    "重复 event_id 的消息流事件内容不一致: "
                    f"turn_stream_id={turn_stream_id} event_id={event_id}"
                )
            if previous is not None:
                return copy.deepcopy(previous)
        current_status = state["stream_status"]
        if current_status == "interrupting":
            if event_type == "interrupt.requested":
                event_type = "interrupt.rejected"
                payload = {
                    **dict(payload),
                    "reason": "already_interrupting",
                }
            elif event_type not in INTERRUPTING_ALLOWED_EVENT_TYPES and not (
                event_type == "stream.completed" and isinstance(payload.get("terminal_commit_id"), int)
                and payload.get("terminal_outcome") in {"completed", "completed_empty"}
            ):
                raise MessageStreamTerminalError(
                    "中断闸门拒绝新的消息流事件: "
                    "turn_stream_id="
                    f"{turn_stream_id} type={event_type}"
                )
        control_correction = (
            current_status == "failed" and state.get("terminal_outcome") == "execution_lost"
            and event_type == "stream.interrupted" and payload.get("terminal_outcome") in {"cancelled", "interrupted"}
            and isinstance(state.get("terminal_commit_id"), int)
            and isinstance(payload.get("terminal_commit_id"), int)
            and payload["terminal_commit_id"] > state["terminal_commit_id"]
        )
        if current_status in TERMINAL_STREAM_STATUSES and not control_correction and event_type not in {
            "interrupt.rejected",
            "stream.snapshot",
        }:
            if event_type == "interrupt.requested":
                event_type = "interrupt.rejected"
                payload = {
                    **dict(payload),
                    "reason": "already_terminal",
                }
            else:
                raise MessageStreamTerminalError(
                    "终态消息流拒绝新事件: "
                    "turn_stream_id="
                    f"{turn_stream_id} status={current_status} type={event_type}"
                )
        if event_type == "stream.completed":
            # stream.completed 是整条消息流的原子终态边界。provider delta
            # hook 与 LangChain callback event 可能在 model.completed 后仍
            # 有一个调度窗口，此时 state 中仍残留 running block。它们必须在
            # 同一把 Turn 锁内以真实的 block.completed 公共事件闭合，事件路径
            # 与快照路径才会看到同一份终态事实；不得依赖内部标记绕过协议。
            await self._close_running_blocks_locked(
                turn_stream_id,
                job_id=job_id,
            )
            state = self._states[turn_stream_id]
        next_seq = int(state["snapshot_seq"]) + 1
        event: dict[str, Any] = {
            "event_id": event_id or create_prefixed_id("evt"),
            "session_id": state["session_id"],
            "thread_id": state["thread_id"],
            "turn_id": state["turn_id"],
            "turn_stream_id": turn_stream_id,
            "event_seq": next_seq,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "type": event_type,
            "payload": copy.deepcopy(dict(payload)),
        }
        for field_name, field_value in identity_fields.items():
            if field_value is not None:
                event[field_name] = field_value
        if state.get("workspace_id") is not None:
            event["workspace_id"] = state["workspace_id"]
        resolved_job_id = job_id or state.get("job_id")
        if resolved_job_id is not None:
            event["job_id"] = resolved_job_id
        execution_id = state.get("execution_id") or (payload.get("execution_id") if event_type == "stream.opened" else None)
        if execution_id is not None:
            event["execution_id"] = execution_id
        next_state = apply_event(state, event)
        if event_type == "stream.completed":
            self._validate_completed_state(next_state)
        if resolved_job_id is not None:
            next_state["job_id"] = resolved_job_id
        next_state["snapshot_seq"] = next_seq
        # checkpoint 仅供持久化和裁剪；实时队列只持有事件，不滞留历史状态。
        record = MessageStreamRecord(
            event=event, checkpoint=next_state,
            # 自动ID无需跨保留窗口记忆；显式ID随同一条日志提交，裁剪时再归档。
            applied_event=event if event_id is not None else None,
        )
        session_id = str(state["session_id"])
        affects_notices = event_type.startswith("activity.") or self._is_terminal_event(event)
        try:
            append_task = asyncio.create_task(
                self._persist_event(session_id, turn_stream_id, record)
            )

            async def settle_append() -> None:
                await append_task

            try:
                snapshot_persisted = await asyncio.shield(append_task)
                if affects_notices:
                    await run_sync_shielded(self._stream_index(session_id).update, state, next_state, payload.get("activity_id"))
                size_bytes = (
                    await run_sync_shielded(self._cached_stream_size_bytes, next_state, {
                        **self._event_ids.get(turn_stream_id, {}), event["event_id"]: event,
                    }) if next_state["stream_status"] in TERMINAL_STREAM_STATUSES else None
                )
            finally:
                # 持有 Turn 锁直到追加、必要快照和裁剪全部结算；重复取消
                # 也不能让下一提交复用旧 checkpoint 的序号。
                await run_cleanup_shielded(settle_append)
        except (Exception, asyncio.CancelledError) as error:
            # append/fsync 失败或取消后，磁盘可能已经包含完整记录，也可能只包含
            # 半条记录。重新扫描并截断未完成尾部，避免进程内继续沿用旧
            # checkpoint，下一次提交复用已经写过的 event_seq。
            self._evict_stream_cache(turn_stream_id)

            async def recover_append() -> None:
                # 失败后完整可读的记录不代表已同步。再次同步成功后才恢复可查询的幂等事实。
                if not append_task.cancelled() and append_task.exception() is not None:
                    await run_sync_shielded(fsync_file, self._stream_path(session_id, turn_stream_id))
                await self._load_state_from_disk(session_id, turn_stream_id)
                if self._is_terminal_snapshot(self._states[turn_stream_id]):
                    key = (session_id, str(state["thread_id"]))
                    if (active := self._active_thread_streams.get(key)) and active.stream_id == turn_stream_id:
                        self._set_active_thread_stream(*key, None)
                if affects_notices:
                    await run_sync_shielded(self._stream_index(session_id).recover, self._states[turn_stream_id])

            try:
                await run_cleanup_shielded(recover_append)
            except Exception as recovery_error:
                if affects_notices:
                    self._failed_activity_indexes.add(session_id)
                raise error from recovery_error
            raise
        self._event_ids.setdefault(turn_stream_id, {})[event["event_id"]] = event
        self._event_ids_loaded.add(turn_stream_id)
        self._replay_events.setdefault(turn_stream_id, {})[next_seq] = event
        self._touch_cached_state(turn_stream_id, next_state, size_bytes=size_bytes)
        if self._is_terminal_event(event):
            thread_key = (session_id, str(state["thread_id"]))
            if (active := self._active_thread_streams.get(thread_key)) and active.stream_id == turn_stream_id:
                if any(
                    not block.get("redacted")
                    and block.get("projection") not in {"intermediate", "superseded"}
                    and block.get("carrier_type") not in {
                        "redacted_thinking", "reasoning", "reasoning_content", "thinking", "reasoning_items",
                    }
                    and (str(block.get("text") or "").strip() or block.get("items"))
                    for block in next_state["blocks"]
                ):
                    self._thread_replies.add(thread_key)
                self._set_active_thread_stream(*thread_key, None)
        subscribers = self._subscriptions.get(turn_stream_id, set())
        overflowed: list[MessageStreamSubscription] = []
        for subscription in tuple(subscribers):
            try:
                offered = subscription.offer(event)
            except Exception:
                subscription.closed = True
                logger.exception(
                    "消息流订阅 fanout 失败并关闭: turn_stream_id=%s",
                    turn_stream_id,
                )
                offered = False
            if not offered:
                overflowed.append(subscription)
        for subscription in overflowed:
            subscribers.discard(subscription)
            logger.error(
                "消息流订阅队列溢出并关闭: turn_stream_id=%s",
                turn_stream_id,
            )
        if not snapshot_persisted and self._should_write_state_snapshot(event_type, next_seq):
            self._schedule_state_snapshot(
                session_id,
                turn_stream_id,
                next_state,
            )
        return copy.deepcopy(event)

    async def _close_running_blocks_locked(
        self,
        turn_stream_id: str,
        *,
        job_id: str | None,
    ) -> None:
        """用规范的 block.completed 事件闭合终态边界上仍在 running 的 block。"""
        pending = [
            item
            for item in self._states[turn_stream_id].get("blocks", [])
            if isinstance(item, Mapping)
            and item.get("status") == "running"
            and isinstance(item.get("block_id"), str)
        ]
        for item in pending:
            await self._commit_locked(
                turn_stream_id,
                "block.completed",
                {
                    "block_id": str(item["block_id"]),
                    "block_index": int(item.get("block_index") or 0),
                    "carrier_type": str(item.get("carrier_type") or "text"),
                    "status": "completed",
                    "completion_reason": "stream_completed",
                    "partial": False,
                },
                model_call_id=(
                    str(item["model_call_id"])
                    if isinstance(item.get("model_call_id"), str)
                    else None
                ),
                block_id=str(item["block_id"]),
                job_id=job_id,
            )

    async def bind_tool_ui(self, turn_stream_id: str, execution_id: str, ui: ToolUi) -> None:
        async with self._lock_for(turn_stream_id):
            state = self._states[turn_stream_id]
            self._states[turn_stream_id] = {**state, "tool_executions": [
                {**item, "ui": ui.model_dump(mode="json", exclude_none=True)}
                if item["tool_execution_id"] == execution_id else item
                for item in state["tool_executions"]
            ]}

    async def snapshot_event(self, turn_stream_id: str) -> dict[str, Any]:
        """构造与 checkpoint 高水位一致的控制帧，不追加事件日志。"""
        state = await self.get_state(turn_stream_id)
        snapshot_seq = int(state["snapshot_seq"])
        return {
            "event_id": create_prefixed_id("snapshot"),
            "session_id": state["session_id"],
            "thread_id": state["thread_id"],
            "turn_id": state["turn_id"],
            "turn_stream_id": turn_stream_id,
            "event_seq": snapshot_seq,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "type": "stream.snapshot",
            "payload": state,
            **(
                {"workspace_id": state["workspace_id"]}
                if state.get("workspace_id")
                else {}
            ),
            **({"job_id": state["job_id"]} if state.get("job_id") else {}),
            **({"execution_id": state["execution_id"]} if state.get("execution_id") else {}),
        }

    @staticmethod
    def _validate_completed_state(state: Mapping[str, Any]) -> None:
        active_entities = {
            "model_calls": {
                str(item.get("model_call_id"))
                for item in state.get("model_calls", [])
                if isinstance(item, Mapping) and item.get("status") == "running"
            },
            "blocks": {
                str(item.get("block_id"))
                for item in state.get("blocks", [])
                if isinstance(item, Mapping) and item.get("status") == "running"
            },
            "tool_calls": {
                str(item.get("tool_call_id"))
                for item in state.get("tool_calls", [])
                if isinstance(item, Mapping)
                and item.get("status") in {"accumulating", "streaming", "running"}
            },
            "tool_executions": {
                str(item.get("tool_execution_id"))
                for item in state.get("tool_executions", [])
                if isinstance(item, Mapping)
                and item.get("status") in {"running", "waiting", "stopping"}
            },
            "activities": {
                str(item.get("activity_id"))
                for item in state.get("activities", [])
                if isinstance(item, Mapping)
                and item.get("status") in {"running", "waiting", "stopping"}
            },
        }
        unfinished = {
            entity_type: sorted(entity_ids)
            for entity_type, entity_ids in active_entities.items()
            if entity_ids
        }
        if unfinished:
            raise MessageStreamError(
                "stream.completed 前仍存在未闭合消息流实体: "
                f"{unfinished}"
            )






















    def _cached_state(self, turn_stream_id: str) -> dict[str, Any]:
        """store 内部只读访问；检查水位和状态无需复制整份正文。"""
        cached = self._states.get(turn_stream_id)
        if cached is None:
            raise MessageStreamNotFoundError(
                f"消息流不存在: turn_stream_id={turn_stream_id}"
            )
        self._touch_cached_state(turn_stream_id, cached)
        return cached

    def _readable_stream_index(self, session_id: str) -> MessageStreamIndex | None:
        index = self._stream_index(session_id)
        available = index.available()
        if session_id in self._failed_activity_indexes or not available and self._index_path(session_id).is_file():
            raise MessageStreamError(f"消息流活动索引不可用，需重启工作区后端恢复: session_id={session_id}")
        return index if available else None

    async def failed_activity_notices(
        self, session_id: str, thread_id: str, turn_id: str, *,
        execution_id: str | None = None,
    ) -> ThreadActivityNoticePage:
        index = self._readable_stream_index(session_id)
        if index is None:
            return ThreadActivityNoticePage()
        return await run_sync_shielded(index.first_page, thread_id, turn_id, execution_id)

    async def adjacent_activity_notices(
        self, session_id: str, thread_id: str, notice_id: str, *, newer: bool,
    ) -> ThreadActivityNoticePage:
        kind, _, source = notice_id.partition(":")
        stream_id, separator, activity_id = source.partition(":")
        if kind != "activity" or not separator or not activity_id:
            raise MessageStreamNotFoundError("活动提醒位置不存在")
        try:
            self._validate_stream_id(stream_id, context=f"session_id={session_id} artifact=request")
        except MessageStreamError as error:
            raise MessageStreamNotFoundError("活动提醒位置不存在") from error
        index = self._readable_stream_index(session_id)
        page = await run_sync_shielded(index.adjacent_page, thread_id, stream_id, notice_id, newer=newer) if index else None
        if page is None:
            raise MessageStreamNotFoundError("活动提醒位置不存在")
        return page

    async def verify_activity_notices(
        self, session_id: str, thread_id: str, stream_id: str, notice_ids: set[str],
    ) -> set[str]:
        # 重试可能已替换 Turn 的当前流。确认仍须查点击时那次运行。
        try:
            self._validate_stream_id(stream_id, context=f"session_id={session_id} artifact=request")
        except MessageStreamError:
            return set()
        index = self._readable_stream_index(session_id)
        if index is None or not notice_ids:
            return set()
        return await run_sync_shielded(index.verify, thread_id, stream_id, notice_ids)

    async def get_state(self, turn_stream_id: str) -> dict[str, Any]:
        # 提交整体替换缓存状态；线程复制捕获的版本，不阻塞事件循环或重复复制控制帧。
        return await asyncio.to_thread(copy.deepcopy, self._cached_state(turn_stream_id))

    async def reconcile_job_tools(
        self, *, admission: ExecutionAdmission, terminal_status_writer: TurnTerminalStatusWriter,
    ) -> int:
        """先持久化原 attempt 的真实终态，再闭合它的消息流镜像。"""
        if admission.turn_id is None:
            return 0
        session_id, thread_id, job_id = admission.session_id, admission.thread_id, admission.job_id
        try:
            stream = await self.open_existing(
                session_id=session_id, thread_id=thread_id,
                turn_id=admission.turn_id, execution_id=admission.execution_id,
            )
        except (MessageStreamNotFoundError, MessageStreamExpiredError):
            return 0
        stream_id = stream.turn_stream_id
        state = await self.get_state(stream_id)
        if state["job_id"] != job_id:
            raise MessageStreamError("工具恢复的持久消息流与原 Job owner 不一致")
        if state["stream_status"] in TERMINAL_STREAM_STATUSES:
            return 0
        reconciled = 0
        for attempt in state["tool_executions"]:
            if attempt["status"] != "running":
                continue
            completion = ToolResultCompletion(
                model_call_id=attempt.get("model_call_id"),
                tool_call_id=attempt.get("tool_call_id"),
                tool_invocation_id=attempt.get("tool_invocation_id"),
                tool_attempt_id=attempt.get("tool_attempt_id"),
                tool_name=attempt.get("tool_name"), content=RECOVERED_TOOL_RESULT_UNKNOWN,
                tool_outcome="unknown",
                tool_execution=replace(
                    ToolExecutionEvidence.from_started_snapshot(state, attempt),
                    status="failed", outcome="outcome_unknown",
                ),
            )
            if completion.tool_attempt_id != attempt.get("tool_execution_id"):
                raise MessageStreamError("工具恢复的 execution/attempt 身份不一致")
            item = await asyncio.to_thread(
                terminal_status_writer.commit_tool_result,
                session_id=session_id, thread_id=thread_id, job_id=job_id,
                completion=completion, recovery=True,
            )
            payload = item.payload
            outcome = payload["tool_outcome"]
            stream_outcome = (
                "outcome_unknown" if outcome == "unknown"
                else "success" if outcome == "success"
                else "provider_error"
            )
            evidence = item.tool_execution
            await self.commit(
                stream_id, "tool.completed", {
                    **({"execution_completed_at": evidence.execution_completed_at}
                       if evidence is not None else {}),
                    "tool_execution_id": completion.tool_attempt_id,
                    "tool_call_id": completion.tool_call_id,
                    "tool_invocation_id": completion.tool_invocation_id,
                    "tool_attempt_id": completion.tool_attempt_id,
                    "tool_name": attempt["tool_name"],
                    "status": "completed" if outcome in {"success", "unknown"} else "failed",
                    "outcome": stream_outcome,
                    "completion_reason": (
                        "execution_lost" if outcome == "unknown"
                        else "user_interrupt" if outcome == "cancelled"
                        else "tool_completed"
                    ),
                    "result": payload["content"],
                }, model_call_id=completion.model_call_id,
                tool_execution_id=completion.tool_attempt_id,
                tool_call_id=completion.tool_call_id,
                tool_invocation_id=completion.tool_invocation_id,
                tool_attempt_id=completion.tool_attempt_id, job_id=job_id,
                event_id=f"tool-terminal:{item.item_id}",
            )
            reconciled += 1
        return reconciled

    def _process_paths(self, session_id: str, stream_id: str) -> tuple[Path, Path, Path]:
        events = native_io_path(self._stream_path(session_id, stream_id))
        return (
            events, events.with_suffix(".state.json"), events.with_suffix(".applied-event-ids.json"),
        )

    def _require_process_files(self, session_id: str, stream_id: str, files: int) -> None:
        for bit, path in enumerate(self._process_paths(session_id, stream_id)):
            if files & (1 << bit) and (not path.is_file() or path.stat().st_size == 0):
                raise _report_read_failure(
                    MessageStreamMissingProcessError(f"保留期内消息流原件缺失: session_id={session_id} turn_stream_id={stream_id}"),
                    diagnostic=f"消息流原件缺失: path={path}",
                )

    def _settle_stream(
        self, activities: MessageStreamIndex, stream_id: str, admission: ExecutionAdmission,
        terminal: ExecutionTerminalResult,
    ) -> None:
        files = sum(1 << bit for bit, path in enumerate(self._process_paths(admission.session_id, stream_id))
                    if path.is_file())
        self._require_process_files(admission.session_id, stream_id, 1)
        settled_at = int(datetime.now(UTC).timestamp() * 1_000_000)
        activities.settle(stream_id, admission.execution_id, admission.job_id, terminal.commit_id,
                          terminal.outcome, settled_at, files)

    async def mirror_terminal_result(
        self, turn_stream_id: str, admission: ExecutionAdmission, terminal: ExecutionTerminalResult,
    ) -> dict[str, Any] | None:
        """只把原 convergence 已提交结果镜像为原消息事件，稳定 ID 绑定提交。"""
        async with self._lock_for(turn_stream_id):
            activities = self._stream_index(admission.session_id)
            record = await run_sync_shielded(activities.stream, turn_stream_id)
            if record is not None and record.expired:
                self._require_stream_scope(record, admission.thread_id, admission.turn_id, admission.execution_id)
                if (record.job_id != admission.job_id or record.terminal_commit_id is None
                        or terminal.commit_id < record.terminal_commit_id):
                    raise MessageStreamError("迟到结算与已经回收的原执行提交冲突")
                # 终态仍由 rollout 持有，过期后不生成新的过程事件或序号。
                return None
            state = await self._load_retained_state(admission.session_id, turn_stream_id, record)
            if (state["session_id"], state["thread_id"], state.get("job_id")) != (
                admission.session_id, admission.thread_id, admission.job_id,
            ):
                raise MessageStreamError("消息流与 terminal execution admission 归属冲突")
            if state.get("execution_id") not in (None, admission.execution_id):
                raise MessageStreamError("消息流与 terminal execution identity 不一致")
            if admission.turn_id is not None and state["turn_id"] != admission.turn_id:
                raise MessageStreamError("消息流与 terminal Turn 归属冲突")
            event_id = f"terminal:{admission.execution_id}:{terminal.commit_id}"
            previous = self._event_ids.get(turn_stream_id, {}).get(event_id)
            payload: dict[str, Any] = {
                "terminal_commit_id": terminal.commit_id, "terminal_outcome": terminal.outcome,
            }
            if terminal.outcome in {"completed", "completed_empty"}:
                event_type = "stream.completed"
                payload["status"] = "completed"
            elif terminal.outcome in {"cancelled", "interrupted"}:
                event_type = "stream.interrupted"
                interrupt = state.get("interrupt_state")
                # 已提交镜像保留当时的中断身份，迟到的 rejected 不能改写它。
                request_id = (previous["payload"].get("interrupt_request_id") if previous is not None else
                              terminal.interrupt_request_id or (interrupt.get("request_id") if isinstance(interrupt, Mapping) else None))
                if request_id:
                    payload["interrupt_request_id"] = request_id
                payload["status"] = "interrupted"
            else:
                event_type = "stream.failed"
                payload.update(terminal.failure or {"code": terminal.outcome, "message": "此执行未记录失败详情"})
                payload["resumable"] = False
                interrupt = state.get("interrupt_state")
                payload["after_interrupt_requested"] = terminal.after_interrupt_requested or (
                    bool(previous["payload"].get("after_interrupt_requested")) if previous is not None else
                    isinstance(interrupt, Mapping) and interrupt.get("status") == "requested"
                )
            if record is None:
                current = self._read_index(admission.session_id).get(admission.thread_id, {}).get(state["turn_id"])
                await run_sync_shielded(activities.recover, state, current=current == turn_stream_id)
            event = await self._commit_locked(
                turn_stream_id, event_type, payload, job_id=admission.job_id, event_id=event_id,
            )
            if (admission.turn_id is not None and admission.session_id not in self._failed_activity_indexes
                    and (record is None or record.terminal_commit_id != terminal.commit_id)):
                # 裁剪所需快照已经随事件提交；可选快照仍沿原异步 writer。
                await run_sync_shielded(self._settle_stream, activities, turn_stream_id, admission, terminal)
            return event

    def _indexes_to_prepare(self) -> Iterator[tuple[str, MessageStreamIndex]]:
        for node in self._path_resolver.list_nodes(kind="session"):
            activities = self._stream_index(node.node_id)
            if activities.available() or activities.path.parent.is_dir():
                yield node.node_id, activities

    def preview_stream_index_upgrade(self) -> int | None:
        """由原索引预检报告仍需迁移的最早版本。"""
        return min((version for _, index in self._indexes_to_prepare()
                    if (version := index.preview()) is not None), default=None)

    async def prepare_activity_indexes(self) -> list[str]:
        """在恢复任何执行前预检全部版本，再准备已知索引，保留过程原件。"""
        def prepare() -> list[str]:
            indexes = list(self._indexes_to_prepare())
            for _, index in indexes:
                index.preview()
            for _, index in indexes:
                if not index.published:
                    index.prepare()
            return [session_id for session_id, _ in indexes]

        return await run_sync_shielded(prepare)

    def _recovery_stream_ids(
        self, session_id: str, activities: MessageStreamIndex, locations: Mapping[str, Mapping[str, str]],
    ) -> list[tuple[str, StreamRecord | None]]:
        retained = activities.retained_streams()
        paths = {path.stem for path in native_io_path(activities.path.parent).glob("*.jsonl")}
        missing = {sid for turns in locations.values() for sid in turns.values()} - paths
        expired = activities.expired_streams((paths | missing) - retained.keys())
        for stream_id, stream in retained.items():
            self._require_process_files(session_id, stream_id, stream.process_files or 1)
        for stream_id in missing - expired - retained.keys():
            self._require_process_files(session_id, stream_id, 1)
        return [(stream_id, retained.get(stream_id)) for stream_id in sorted(paths - expired)]

    @staticmethod
    def _canonical_settlement(
        owner: TurnTerminalStatusWriter, session_id: str, thread_id: str, job_id: str,
    ) -> tuple[ExecutionAdmission | None, ExecutionTerminalResult | None]:
        admission = owner.execution_admission_for_job(session_id, thread_id=thread_id, job_id=job_id)
        terminal = owner.execution_terminal_result(admission) if admission is not None else None
        return admission, terminal

    async def reconcile_unfinished_streams(
        self, *, terminal_status_writer: TurnTerminalStatusWriter | None = None,
        resumed_job_ids: frozenset[str] | set[str] = frozenset(),
        prepared_sessions: list[str] | None = None,
    ) -> int:
        """启动恢复只打开仍保留的流，结算未结束的执行并交接已核实的旧流。"""
        reconciled = 0
        sessions = await self.prepare_activity_indexes() if prepared_sessions is None else prepared_sessions
        for session_id in sessions:
            locations = await run_sync_shielded(self._read_index, session_id)
            activities = self._stream_index(session_id)
            for turn_stream_id, indexed in await run_sync_shielded(
                self._recovery_stream_ids, session_id, activities, locations,
            ):
                # 交接索引在终态事件落盘后发布；原件存在性已检查，正文由首次读取校验。
                if (indexed is not None and indexed.terminal_commit_id is not None
                        and indexed.execution_id is not None and indexed.job_id is not None
                        and indexed.terminal_outcome not in {None, "execution_lost"}):
                    self._evict_stream_cache(turn_stream_id)
                    continue
                try:
                    async with self._lock_for(turn_stream_id):
                        await self._load_state_from_disk(session_id, turn_stream_id)
                        state = self._states[turn_stream_id]
                        current = locations.get(state["thread_id"], {}).get(state["turn_id"]) == turn_stream_id
                        await run_sync_shielded(activities.recover, state, current=current)
                except MessageStreamNotFoundError:
                    # 创建中断留下的空日志没有已提交事件。
                    logger.info("启动恢复跳过空消息流: session_id=%s turn_stream_id=%s", session_id, turn_stream_id)
                    continue
                closed = state["stream_status"] in TERMINAL_STREAM_STATUSES
                terminal = admission = None
                if terminal_status_writer is not None and state.get("job_id"):
                    try:
                        admission, terminal = await run_sync_shielded(
                            self._canonical_settlement, terminal_status_writer, session_id, state["thread_id"], state["job_id"],
                        )
                    except KeyError:
                        if not closed:
                            raise
                if terminal is not None and admission is not None and (not closed or admission.turn_id == state["turn_id"]) and (
                    not closed or state.get("terminal_commit_id") == terminal.commit_id
                    or state.get("terminal_outcome") == "execution_lost" and terminal.outcome in {"cancelled", "interrupted"}
                ):
                    await self.mirror_terminal_result(turn_stream_id, admission, terminal)
                    reconciled += int(state.get("terminal_commit_id") != terminal.commit_id)
                elif closed:
                    logger.warning("保留无法确认精确结算交接的消息流: session_id=%s turn_stream_id=%s", session_id, turn_stream_id)
                elif state.get("job_id") in resumed_job_ids:
                    continue
                else:
                    if terminal_status_writer is None or admission is None:
                        raise RuntimeError("未闭合消息流恢复缺少精确 canonical execution admission")
                    await run_sync_shielded(
                        terminal_status_writer.mark_job_terminal_status,
                        session_id=admission.session_id, thread_id=admission.thread_id,
                        job_id=admission.job_id, status="execution_lost",
                    )
                    terminal = await run_sync_shielded(terminal_status_writer.execution_terminal_result, admission)
                    if terminal is None:
                        raise RuntimeError("消息流恢复未取得已提交 terminal convergence")
                    await self.mirror_terminal_result(turn_stream_id, admission, terminal)
                    reconciled += 1
                if closed:
                    self._evict_stream_cache(turn_stream_id)
            self._failed_activity_indexes.discard(session_id)
        return reconciled

    async def retire_settled_streams(
        self, owner: TurnTerminalStatusWriter, admit_session: Callable[[str], AbstractAsyncContextManager[None]],
    ) -> MessageStreamRetirementBatch:
        """按两级持久索引推进，每周期只访问有限目录节点和候选。"""
        batch = MessageStreamRetirementBatch()
        errors: list[Exception] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + MESSAGE_STREAM_MAINTENANCE_SECONDS
        nodes = await run_sync_shielded(
            self._path_resolver.maintenance_node_range,
            after=self._maintenance_after_session, limit=MESSAGE_STREAM_MAINTENANCE_SESSIONS,
        )
        batch.catalog_nodes = len(nodes)
        for session_id, active in nodes:
            if loop.time() >= deadline or batch.candidates >= MESSAGE_STREAM_MAINTENANCE_STREAMS:
                break
            partial_session = False
            if active:
                batch.sessions += 1
                try:
                    async with AsyncExitStack() as scope:
                        try:
                            # 让忙碌的 Session 让出本批次，原删会话流程继续持有其准入。
                            async with asyncio.timeout_at(min(deadline, loop.time() + 0.05)):
                                await scope.enter_async_context(admit_session(session_id))
                        except (TimeoutError, NotFoundError, SessionDeletionPendingError):
                            self._maintenance_after_session = session_id
                            self._maintenance_after_stream = None
                            continue
                        index = self._readable_stream_index(session_id)
                        if index is not None:
                            partial_session = await self._retire_session_candidates(
                                owner, session_id, index, deadline, batch, errors,
                            )
                except Exception as error:  # noqa: BLE001 — 单个 Session 故障不阻塞后续候选。
                    error.add_note(f"消息流回收无法读取 Session 候选: session_id={session_id}")
                    errors.append(error)
            if partial_session:
                break
            self._maintenance_after_session = session_id
            self._maintenance_after_stream = None
        else:
            if len(nodes) < MESSAGE_STREAM_MAINTENANCE_SESSIONS:
                self._maintenance_after_session = ""
                self._maintenance_after_stream = None
        logger.info(
            "消息流回收批次: catalog_nodes=%d sessions=%d candidates=%d expired=%d cleaned=%d released_bytes=%d",
            batch.catalog_nodes, batch.sessions, batch.candidates, batch.expired, batch.cleaned, batch.released_bytes,
        )
        if errors:
            raise ExceptionGroup("消息流回收存在失败，保留现场并继续后续批次", errors)
        return batch

    async def _retire_session_candidates(
        self, owner: TurnTerminalStatusWriter, session_id: str, index: MessageStreamIndex,
        deadline: float, batch: MessageStreamRetirementBatch, errors: list[Exception],
    ) -> bool:
        cursor = self._maintenance_after_stream
        after = (cursor[1], cursor[2]) if cursor is not None and cursor[0] == session_id else (-1, "")
        remaining = MESSAGE_STREAM_MAINTENANCE_STREAMS - batch.candidates
        rows = await run_sync_shielded(index.retirement_candidates, after=after, limit=remaining)
        loop = asyncio.get_running_loop()
        for retire_after, stream_id in rows:
            if loop.time() >= deadline:
                return True
            batch.candidates += 1
            try:
                await self._retire_stream(owner, session_id, index, stream_id, batch)
            except Exception as error:  # noqa: BLE001 — 故障沿原维护入口集中报告。
                error.add_note(f"消息流回收失败: session_id={session_id} turn_stream_id={stream_id}")
                errors.append(error)
            self._maintenance_after_stream = (session_id, retire_after, stream_id)
        return len(rows) == remaining

    async def _retire_stream(
        self, owner: TurnTerminalStatusWriter, session_id: str, index: MessageStreamIndex,
        stream_id: str, batch: MessageStreamRetirementBatch,
    ) -> None:
        lock = self._locks.get(stream_id)
        if lock is not None and lock.users:
            return
        async with self._lock_for(stream_id):
            if (self._readers.get(stream_id) or self._subscriptions.get(stream_id)
                    or stream_id in self._snapshot_tasks or stream_id in self._pending_snapshots):
                return
            record = await run_sync_shielded(index.stream, stream_id)
            if record is None or record.retirement_state == 2 or record.retire_after is None:
                return
            if not record.expired:
                active = self._active_thread_streams.get((session_id, record.thread_id))
                if active and active.stream_id == stream_id:
                    return
                if record.job_id is None or record.execution_id is None or record.terminal_commit_id is None:
                    raise MessageStreamError("回收候选缺少精确的结算交接身份")
                admission, terminal = await run_sync_shielded(
                    self._canonical_settlement, owner, session_id, record.thread_id, record.job_id,
                )
                if (admission is None or terminal is None or
                        (admission.session_id, admission.thread_id, admission.job_id, admission.turn_id, admission.execution_id)
                        != (session_id, record.thread_id, record.job_id, record.turn_id, record.execution_id)
                        or (terminal.commit_id, terminal.outcome) != (record.terminal_commit_id, record.terminal_outcome)):
                    raise MessageStreamError("回收候选与原执行权威终态不一致")
                await run_sync_shielded(self._require_process_files, session_id, stream_id, record.process_files or 1)
                try:
                    await run_sync_shielded(index.publish_expiry, record)
                    batch.expired += 1
                finally:
                    # 取消也可能已提交过期，原缓存不得继续接受迟到写入。
                    self._evict_stream_cache(stream_id)
        # 过期已持久可见。继续持有 Session 删除等待的 holder，物理删除只访问旧流文件。
        released, errors = await run_sync_shielded(self._remove_process_files, session_id, stream_id)
        batch.released_bytes += released
        if errors:
            raise ExceptionGroup("消息流原件部分清理失败", errors)
        await run_sync_shielded(index.finish_cleanup, stream_id)
        batch.cleaned += 1

    async def delete_thread(self, session_id: str, thread_id: str) -> None:
        """原执行排空后，结算目标在 Session 共享目录中的流和索引。"""
        async with self._index_locks.lock_for(session_id):
            locations = await run_sync_shielded(self._read_index, session_id)
            activities = self._readable_stream_index(session_id)
            if activities is None:
                return
            streams = await run_sync_shielded(activities.begin_thread_cleanup, thread_id)
            if not set(locations.get(thread_id, {}).values()) <= streams:
                raise MessageStreamError(f"Thread 删除缺少已登记的流身份: {thread_id}")
            self._set_active_thread_stream(session_id, thread_id, None)
            self._forget_thread_settlement((session_id, thread_id))
            self._thread_replies.discard((session_id, thread_id))
            for stream_id in sorted(streams):
                if task := self._snapshot_tasks.get(stream_id):
                    await asyncio.shield(task)
                async with self._lock_for(stream_id):
                    if self._readers.get(stream_id) or self._subscriptions.get(stream_id):
                        raise MessageStreamError(f"Thread 消息流仍有读者: {stream_id}")
                    _, errors = await run_sync_shielded(self._remove_process_files, session_id, stream_id)
                    if errors:
                        raise ExceptionGroup("Thread 消息流原件清理失败", errors)
                    self._evict_stream_cache(stream_id)
            if locations.pop(thread_id, None) is not None:
                await run_sync_shielded(self._write_index, session_id, locations)
                await run_sync_shielded(fsync_directory, self._stream_dir(session_id))
            await run_sync_shielded(activities.finish_thread_cleanup, thread_id)

    def _remove_process_files(self, session_id: str, stream_id: str) -> tuple[int, list[OSError]]:
        paths = self._process_paths(session_id, stream_id)
        released = 0
        errors = []
        for path in paths:
            try:
                size = path.lstat().st_size
                path.unlink()
                released += size
            except FileNotFoundError:
                continue
            except OSError as error:
                errors.append(error)
        if not errors:
            try:
                fsync_directory(paths[0].parent)
            except OSError as error:
                errors.append(error)
        return released, errors

    async def list_events(
        self,
        *,
        session_id: str,
        turn_stream_id: str,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """返回已校验保留窗口中的事件；仅复制本页正文，不重扫磁盘历史。"""
        # 原 Turn 锁覆盖选页、正文复制及取消结算，不与裁剪或后续追加交错。
        async with self._lock_for(turn_stream_id):
            if turn_stream_id not in self._states:
                activities = self._stream_index(session_id)
                record = await run_sync_shielded(activities.stream, turn_stream_id) if activities.available() else None
                await self._load_retained_state(session_id, turn_stream_id, record)
            state = self._cached_state(turn_stream_id)
            if state["session_id"] != session_id:
                raise MessageStreamError(f"消息流关联键不匹配: session_id={session_id} turn_stream_id={turn_stream_id}")
            self._raise_if_cursor_ahead(state, turn_stream_id=turn_stream_id, after_seq=after_seq)
            retained = self._replay_events[turn_stream_id]
            first_seq = next(iter(retained))
            if after_seq < first_seq - 1:
                raise MessageStreamCursorGoneError(
                    turn_stream_id=turn_stream_id, after_seq=after_seq, first_seq=first_seq,
                )
            sequences = range(max(first_seq, after_seq + 1), int(state["snapshot_seq"]) + 1)
            if limit is not None:
                sequences = sequences[:limit]

            def read() -> list[dict[str, Any]]:
                # 幂等正文可能超出展示上限；复用日志的同一截断规则，返回独立对象。
                return [json.loads(json.dumps(self._event_for_log(retained[seq]), ensure_ascii=False)) for seq in sequences]

            return await run_sync_shielded(read)

    @staticmethod
    def _raise_if_cursor_ahead(
        state: Mapping[str, Any],
        *,
        turn_stream_id: str,
        after_seq: int,
    ) -> None:
        """游标越过最高水位时 fail-closed；``list_events`` 与 SSE 入口共用同一判定。

        越过最高水位不是「已追平」：当前日志不含这些序号，重放窗口与后续事件都
        无法补齐。``list_events`` 曾在此静默返回空页，使 ``stream_records`` 既不重放
        也不收敛、永久阻塞在订阅队列上。
        """
        high_water_seq = int(state["snapshot_seq"])
        if after_seq > high_water_seq:
            raise MessageStreamCursorAheadError(
                turn_stream_id=turn_stream_id,
                after_seq=after_seq,
                high_water_seq=high_water_seq,
            )

    async def require_cursor_reachable(
        self, *, turn_stream_id: str, after_seq: int
    ) -> None:
        """SSE 建流前校验游标：越过最高水位必须 fail-closed，不能静默挂起连接。"""
        self._raise_if_cursor_ahead(
            self._cached_state(turn_stream_id),
            turn_stream_id=turn_stream_id,
            after_seq=after_seq,
        )

    async def subscribe(self, turn_stream_id: str) -> MessageStreamSubscription:
        subscription = MessageStreamSubscription(
            turn_stream_id=turn_stream_id,
            maxsize=self._subscriber_queue_size,
        )
        self._subscriptions.setdefault(turn_stream_id, set()).add(subscription)
        return subscription

    async def unsubscribe(self, subscription: MessageStreamSubscription) -> None:
        subscription.closed = True
        subscribers = self._subscriptions.get(subscription.turn_stream_id)
        if subscribers is not None:
            subscribers.discard(subscription)
            if not subscribers:
                del self._subscriptions[subscription.turn_stream_id]

    def _set_active_thread_stream(
        self, session_id: str, thread_id: str, stream_id: str | None, *, created_here: bool = False,
    ) -> None:
        key = (session_id, thread_id)
        active = self._active_thread_streams.get(key)
        if (active.stream_id if active else None) == stream_id:
            return
        if stream_id is None:
            del self._active_thread_streams[key]
        else:
            self._active_thread_streams[key] = _ActiveStream(stream_id, created_here)
            self._forget_thread_settlement(key)
        if observation := self._thread_observers.get(key):
            if stream_id is not None:
                observation.internal_execution_id = None
            observation.generation += 1
            observation.notice_reads.clear()
            for observer in observation.listeners:
                observer.set()

    def publish_history_changed(
        self, session_id: str, thread_id: str, *, internal_execution_id: str | None = None,
    ) -> None:
        key = (session_id, thread_id)
        if observation := self._thread_observers.get(key):
            if observation.prediction is not None:
                self.invalidate_composer_prediction(session_id, thread_id, observation.prediction.event_id)
            observation.internal_execution_id = internal_execution_id
            observation.generation += 1
            for observer in observation.listeners:
                observer.set()

    def publish_thread_settled(self, session_id: str, thread_id: str, job_id: str, turn_id: str | None = None) -> bool:
        key = (session_id, thread_id)
        observation = self._thread_observers.get(key)
        self._forget_thread_settlement(key)
        if turn_id is not None and observation is not None and observation.live_listeners and key not in self._active_thread_streams:
            observation.prediction = ComposerPredictionEvent(
                event_id=uuid4().hex, job_id=job_id, turn_id=turn_id,
                expires_at=monotonic() + COMPOSER_PREDICTION_EVENT_SECONDS,
                observers=set(observation.live_listeners), closed=asyncio.get_running_loop().create_future(),
            )
        reply_available = key in self._thread_replies
        self._thread_replies.discard(key)
        self._settled_threads[key] = job_id
        if len(self._settled_threads) > TRANSCRIPT_SETTLED_CACHE_MAX_THREADS:
            self._settled_threads.popitem(last=False)
        if observation is not None:
            for observer in observation.listeners:
                observer.set()
        return reply_available

    def _forget_thread_settlement(self, key: tuple[str, str]) -> None:
        self._settled_threads.pop(key, None)
        if (observation := self._thread_observers.get(key)) is not None and observation.prediction is not None:
            observation.prediction.close()
            observation.prediction = None

    def composer_prediction_event(self, session_id: str, thread_id: str, event_id: str) -> ComposerPredictionEvent | None:
        observation = self._thread_observers.get((session_id, thread_id))
        source = observation.prediction if observation is not None else None
        return source if source is not None and source.event_id == event_id and source.observers else None

    def invalidate_composer_prediction(self, session_id: str, thread_id: str, event_id: str) -> None:
        observation = self._thread_observers.get((session_id, thread_id))
        if observation is None or observation.prediction is None or observation.prediction.event_id != event_id:
            return
        observation.prediction.close()
        observation.prediction = None
        for observer in observation.listeners:
            observer.set()

    async def thread_records(
        self, *, session_id: str, thread_id: str, turn_stream_id: str | None, after_seq: int,
        read_history_version: Callable[[], Awaitable[TranscriptHistoryVersionDTO]],
        read_context_notices: Callable[[dict[str, Any]], Awaitable[TranscriptContextNoticesDTO | None]] | None = None,
        history_only: bool = False,
    ) -> AsyncGenerator[dict[str, Any] | TranscriptPositionDTO | TranscriptSettledDTO | TranscriptContextNoticesDTO, None]:
        """交付 Thread 历史位置、所选正文流和调度收敛。"""
        key = (session_id, thread_id)
        changed = asyncio.Event()
        observation = self._thread_observers.setdefault(key, _ThreadObservation())
        observation.listeners.add(changed)
        if not history_only:
            observation.live_listeners.add(changed)
        previous_position: TranscriptPositionDTO | None = None
        previous_settlement: TranscriptSettledDTO | None = None
        initial = True

        async def frame_notices(event: dict[str, Any]) -> TranscriptContextNoticesDTO | None:
            if read_context_notices is None or event["type"] not in {"model.started", "stream.snapshot"}:
                return None
            return await observation.read_notices(event, read_context_notices)

        try:
            while True:
                changed.clear()
                active = self._active_thread_streams.get(key)
                current = active.stream_id if active else None
                version = await observation.read_version(read_history_version)
                if version is None or changed.is_set():
                    continue
                position = TranscriptPositionDTO(
                    projection_epoch=version.projection_epoch, history_view_revision=version.history_view_revision,
                    active_turn_stream_id=current,
                    internal_execution_id=None if history_only else observation.internal_execution_id,
                )
                if position != previous_position:
                    previous_position = position
                    if current is None:
                        initial = False
                        turn_stream_id, after_seq = None, 0
                    yield position
                # 版本读取和投递都可能与开始或结算交错。
                if changed.is_set():
                    continue
                if current is None:
                    source = observation.prediction
                    settled_job_id = source.job_id if source is not None else self._settled_threads.get(key)
                    if settled_job_id is not None and not history_only:
                        live = (source is not None and changed in source.observers and (
                            monotonic() < source.expires_at or (
                                previous_settlement is not None and previous_settlement.prediction_event_id == source.event_id
                            )
                        ))
                        if source is not None and not live:
                            source.observers.discard(changed)
                            if not source.observers:
                                self.invalidate_composer_prediction(session_id, thread_id, source.event_id)
                        settlement = TranscriptSettledDTO(
                            job_id=settled_job_id,
                            prediction_event_id=source.event_id if live else None,
                        )
                        if settlement != previous_settlement:
                            previous_settlement = settlement
                            yield settlement
                    elif previous_settlement is not None and previous_settlement.prediction_event_id is not None:
                        previous_settlement = previous_settlement.model_copy(update={"prediction_event_id": None})
                        yield previous_settlement
                    await changed.wait()
                    continue
                if history_only:
                    await changed.wait()
                    continue
                # 接管的日志可能丢过尾文。即使旧序号已被追平或超过，也不能证明前缀一致。
                if initial and active and not active.created_here:
                    after_seq = 0
                if current != turn_stream_id:
                    turn_stream_id, after_seq = current, 0
                replay_budget = 0 if initial and after_seq == 0 else MESSAGE_STREAM_TRANSCRIPT_REPLAY_EVENTS
                initial = False
                # 当前流在版本交付后仍有效，重放与溢出快照共用同一读取占用。
                with ExitStack() as read_scope:
                    self._pin_stream(current, read_scope)
                    try:
                        async with aclosing(self.stream_records(
                            session_id=session_id, turn_stream_id=current, after_seq=after_seq,
                            replay_budget=replay_budget,
                        )) as records:
                            async for event in records:
                                # 在原流的下一帧前交付已提交水位。结算帧仍归这一条流，
                                # 下一轮由外层读取新的活动身份后再登记。
                                while changed.is_set() and self._active_thread_streams.get(key) is active:
                                    changed.clear()
                                    version = await observation.read_version(read_history_version)
                                    if version is None or changed.is_set():
                                        continue
                                    position = TranscriptPositionDTO(
                                        **version.model_dump(), active_turn_stream_id=current,
                                        internal_execution_id=observation.internal_execution_id,
                                    )
                                    if position != previous_position:
                                        previous_position = position
                                        yield position
                                after_seq = int(event["event_seq"])
                                if notices := await frame_notices(event):
                                    yield notices
                                yield event
                    except MessageStreamSubscriptionOverflowError:
                        snapshot, _ = await self._recovery_snapshot(current)
                        after_seq = int(snapshot["event_seq"])
                        if notices := await frame_notices(snapshot):
                            yield notices
                        yield snapshot
        finally:
            observation.listeners.remove(changed)
            if not history_only:
                observation.live_listeners.discard(changed)
                if (source := observation.prediction) is not None:
                    source.observers.discard(changed)
                    if not source.observers:
                        self.invalidate_composer_prediction(session_id, thread_id, source.event_id)
            if not observation.listeners:
                del self._thread_observers[key]
                if observation.pending_reads:
                    async def settle_reads() -> None:
                        await asyncio.gather(*observation.pending_reads, return_exceptions=True)

                    await run_cleanup_shielded(settle_reads)

    async def stream_records(
        self,
        *,
        session_id: str,
        turn_stream_id: str,
        after_seq: int = 0,
        replay_budget: int | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        subscription = await self.subscribe(turn_stream_id)
        last_seq = after_seq
        try:
            replay_high_water = int(self._cached_state(turn_stream_id)["snapshot_seq"])
            replaying = True
            if replay_budget is not None and replay_high_water - last_seq > replay_budget:
                # 先订阅再取快照。快照生成、投影期间提交的后续事件仍由原队列交付。
                snapshot_event, terminal = await self._recovery_snapshot(turn_stream_id)
                last_seq = int(snapshot_event["event_seq"])
                yield snapshot_event
                if terminal:
                    return
                replaying = False
                del snapshot_event
            while replaying:
                try:
                    initial_events = await self.list_events(
                        session_id=session_id,
                        turn_stream_id=turn_stream_id,
                        after_seq=last_seq,
                        limit=max(1, min(MESSAGE_STREAM_REPLAY_BATCH_EVENTS, replay_high_water - last_seq)),
                    )
                except MessageStreamCursorGoneError:
                    snapshot_event, terminal = await self._recovery_snapshot(turn_stream_id)
                    last_seq = int(snapshot_event["event_seq"])
                    yield snapshot_event
                    if terminal:
                        return
                    initial_events = []
                for event in initial_events:
                    last_seq = int(event["event_seq"])
                    yield event
                    if self._is_terminal_event(event):
                        return
                if not initial_events or last_seq >= replay_high_water:
                    break
            # 重放窗口里没有终态事件，但流本身可能已经终态：客户端用 Last-Event-ID
            # 指到它已经收到的终态帧上，或终态之后只追加了 interrupt.rejected 这类
            # 非终态事件。此时必须立刻用控制帧收敛并关闭；否则生成器会永久阻塞在
            # 订阅队列上，SSE 连接既收不到帧也不结束。
            if replaying and self._is_terminal_snapshot(self._cached_state(turn_stream_id)):
                snapshot_event, _ = await self._recovery_snapshot(turn_stream_id)
                yield snapshot_event
                return
            while True:
                event = await subscription.get()
                event_seq = int(event["event_seq"])
                if event_seq <= last_seq:
                    continue
                if event_seq != last_seq + 1:
                    snapshot_event, terminal = await self._recovery_snapshot(
                        turn_stream_id
                    )
                    last_seq = int(snapshot_event["event_seq"])
                    yield snapshot_event
                    if terminal:
                        return
                    continue
                last_seq = event_seq
                yield copy.deepcopy(event)
                if self._is_terminal_event(event):
                    return
        finally:
            await self.unsubscribe(subscription)

    @staticmethod
    def _is_terminal_event(event: Mapping[str, Any]) -> bool:
        return str(event.get("type")) in {
            "stream.completed",
            "stream.interrupted",
            "stream.failed",
        }

    async def _recovery_snapshot(
        self,
        turn_stream_id: str,
    ) -> tuple[dict[str, Any], bool]:
        """构造续播恢复用的控制帧，并同时返回该快照是否已终态。

        SSE 的三条恢复路径（游标失效、重放窗口无终态、事件序号跳变）都必须先
        发同一个控制帧、再据终态决定是否收敛，收敛为唯一实现以免三处各自漂移。
        """
        snapshot_event = await self.snapshot_event(turn_stream_id)
        return snapshot_event, self._is_terminal_snapshot(snapshot_event["payload"])

    @staticmethod
    def _is_terminal_snapshot(snapshot: Mapping[str, Any]) -> bool:
        return str(snapshot.get("stream_status")) in TERMINAL_STREAM_STATUSES
