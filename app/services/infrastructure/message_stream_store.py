from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import sqlite3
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
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic
from typing import TYPE_CHECKING, Any, Generic, TypeVar
from uuid import uuid4
from weakref import WeakValueDictionary, ref

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.tool_ui import ToolCallUi
from pydantic_core import from_json, to_json

from app.abstractions.turn_terminal_status import (
    ToolResultCompletion,
    TurnTerminalStatusWriter,
    failure_result,
    program_result,
)
from app.core.bounded_json import bound_json_value
from app.core.exceptions import NotFoundError
from app.core.failures import report_failure
from app.core.filesystem import (
    atomic_write,
    fsync_directory,
    native_io_path,
)
from app.core.identifier import create_prefixed_id, validate_thread_id
from app.core.key_lock_pool import KeyLockPool
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.shielded_cleanup import run_sync_shielded
from app.core.sqlite_state import IdleSQLiteConnection
from app.core.tool_activity import result_ui
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionTerminalResult,
    TurnExecutionInterrupt,
)
from app.domain.itemized.identity.item_projection import ToolExecutionEvidence
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.message_stream.errors import MessageStreamError
from app.domain.message_stream.projection import (
    MESSAGE_STREAM_TEXT_WIDENING_BYTES,
    SnapshotPart,
    SnapshotTextPositions,
    apply_event,
    backfill_lifecycle_metadata,
    compact_projection,
    has_reply,
    snapshot_projection,
    snapshot_text_parts,
    snapshot_tool_previews,
    uncommitted_projection,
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
    RegisterToolStart,
    StreamRecord,
)

logger = logging.getLogger(__name__)
_ReadError = TypeVar("_ReadError", bound=RuntimeError)
_Frame = TypeVar("_Frame")

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.execution.item_commits import (
        TranscriptCommit,
    )
    from app.services.orchestration.thread_recovery import ThreadRecovery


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
MESSAGE_STREAM_DELIVERY_BYTES = 512 * 1024
# 每个 HTTP 读者保留一个发送片段及其转义空间，直至网络读取作用域结束。
_SNAPSHOT_READER_BYTES = 32 * 1024
# 200 个工具执行的分批投影、协议转换与编码峰值约 352 KB。每 Turn 同时只允许一次转换。
_SNAPSHOT_ENCODING_BYTES = 384 * 1024
# 跨工作区限制同时编码或仍在发送的不同 HTTP 快照，同一版本的读者共用一个名额。
_snapshot_slots = BoundedSemaphore(8)
# 同一 Thread 的正文、历史观察和有限读取共用名额。跨工作区上限涵盖两个满载的实时连接。
MESSAGE_STREAM_READERS_PER_THREAD = 16
_public_read_slots = BoundedSemaphore(256)
MESSAGE_STREAM_PROJECTION_BYTES = 2 * 1024 * 1024
MESSAGE_STREAM_ACTIVE_LIMIT = 64
MESSAGE_STREAM_REPLAY_BYTES = 256 * 1024
MESSAGE_STREAM_TERMINAL_CACHE_MAX_ENTRIES = 16
MESSAGE_STREAM_TERMINAL_CACHE_MAX_BYTES = 16 * 1024 * 1024
# 同一 Backend 事件循环按最近读取顺序淘汰各工作区的终态，不能因缓存延长工作区寿命。
_terminal_cache: OrderedDict[tuple[ref[MessageStreamStore], str], int] = OrderedDict()
MESSAGE_STREAM_TRANSCRIPT_REPLAY_EVENTS = 32
MESSAGE_STREAM_DRAIN_SECONDS = 2.0
MESSAGE_STREAM_MAINTENANCE_SESSIONS = 32
MESSAGE_STREAM_MAINTENANCE_STREAMS = 64
MESSAGE_STREAM_MAINTENANCE_SECONDS = 1.0
TRANSCRIPT_SETTLED_CACHE_MAX_THREADS = 256
COMPOSER_PREDICTION_EVENT_SECONDS = 30
RECOVERED_TOOL_RESULT_UNKNOWN = json.dumps(failure_result(
    "tool_outcome_unknown", "工作区后端重启，工具执行结果未知。请按原操作核查，不要重发。",
), ensure_ascii=False)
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
        "interrupt.rejected",
        "stream.failed",
        "stream.snapshot",
    }
)


class MessageStreamCapacityError(MessageStreamError):
    pass


@dataclass(slots=True)
class _SnapshotFlight:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    readers: int = 0
    reserved: int = 0


@dataclass(slots=True)
class _SnapshotDelivery:
    state: dict[str, Any] | None
    body: tuple[bytes | str, ...] | None = None
    readers: int = 0

    def parts(self) -> Iterator[bytes | str]:
        # 不用 tuple 迭代器跨网络等待持有整份旧正文。被撤销的流不能返回截断的成功响应。
        index = offset = 0
        while self.body is not None:
            if index == len(self.body):
                return
            # 直接切当前块，不在挂起的生成器或 memoryview 中保留整个工具头。
            # 一次发送至多 16 KiB，2048 个控制字符转义后至多 12 KiB。
            end = offset + (2048 if isinstance(self.body[index], str) else _SNAPSHOT_READER_BYTES // 2)
            last = end >= len(self.body[index])
            yield self.body[index][offset:end]
            if last:
                index += 1
                offset = 0
            else:
                offset = end
        raise MessageStreamCapacityError("消息流快照已超过在途容量，请重新读取当前版本")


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
            "消息流游标越过当前展示代的最高事件序号: "
            "turn_stream_id="
            f"{turn_stream_id} after_seq={after_seq} high_water_seq={high_water_seq}"
        )


class MessageStreamTerminalError(MessageStreamError):
    """终态消息流拒绝新的业务事件。"""


class MessageStreamSubscriptionOverflowError(MessageStreamError):
    """订阅消费速度低于原流的短期保留窗口。"""


@dataclass(slots=True, weakref_slot=True)
class _ActiveStream:
    stream_id: str
    stream_epoch: str

    @property
    def available(self) -> bool:
        return _active_projections.get(self.stream_epoch) is self


# 后端同一事件循环的所有工作区共享展示名额，不能因登记而延长工作区或流的寿命。
_active_projections: WeakValueDictionary[str, _ActiveStream] = WeakValueDictionary()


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
    committed_version: TranscriptHistoryVersionDTO | None = None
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
class _LegacyStreamRecord:
    event: dict[str, Any]
    checkpoint: dict[str, Any]
    applied_event: dict[str, Any] | None = None


class MessageStreamSubscription:
    """订阅者只保存游标和唤醒信号，事件由同一展示代的重播窗口持有。"""

    def __init__(
        self, stream_id: str, replay: Mapping[int, dict[str, Any]], high_water: int, after_seq: int | None,
    ) -> None:
        self.turn_stream_id = stream_id
        self._replay = replay
        self._cursor = high_water if after_seq is None else after_seq
        self._latest = high_water
        self._changed = asyncio.Event()
        self.closed = False

    @property
    def pending(self) -> bool:
        return self._cursor < self._latest

    def offer(self, seq: int) -> None:
        self._latest = seq
        self._changed.set()

    def invalidate(self) -> None:
        self.closed = True
        self._replay = {}
        self._changed.set()

    def advance(self, seq: int) -> None:
        self._cursor = max(self._cursor, seq)

    async def get(self) -> dict[str, Any]:
        while not self.closed:
            if self.pending:
                event = self._replay.get(self._cursor + 1)
                if event is None:
                    raise MessageStreamCursorGoneError(
                        turn_stream_id=self.turn_stream_id, after_seq=self._cursor,
                        first_seq=next(iter(self._replay), self._latest + 1),
                    )
                self._cursor += 1
                return event
            self._changed.clear()
            await self._changed.wait()
        raise MessageStreamSubscriptionOverflowError("消息流订阅已关闭，需要重新定位")


@dataclass(slots=True)
class DisplayBudget:
    """同一执行的展示和历史定位独立排空，共用在途额度。"""

    max_count: int = 256
    max_bytes: int = MESSAGE_STREAM_DELIVERY_BYTES
    count: int = 0
    used: int = 0
    make_room: Callable[[int], bool] | None = None

    def fits(self, size: int) -> bool:
        return self.count < self.max_count and self.used + size <= self.max_bytes


class DisplayQueue:
    """执行内有界串行交付。只在有工作时启动，执行释放前由原调用方排空。"""

    def __init__(self, budget: DisplayBudget | None = None) -> None:
        self._pending: deque[tuple[Callable[[], Awaitable[object]], int]] = deque()
        self.budget = budget or DisplayBudget()
        self.worker: asyncio.Task[None] | None = None
        self.admission = asyncio.Lock()
        self.timed_out = False

    @property
    def remaining_bytes(self) -> int:
        return self.budget.max_bytes - self.budget.used

    async def submit(self, operation: Callable[[], Awaitable[object]], size: int) -> bool:
        if self.timed_out:
            return False
        budget = self.budget
        if size > budget.max_bytes:
            logger.error("单项展示超过交付上限，请核对已提交历史: size=%s limit=%s", size, budget.max_bytes)
            return False
        if not budget.fits(size):
            # 给同一轮尚未获调度的交付一次机会，不能等待停滞的展示消费者。
            await asyncio.sleep(0)
            if self.timed_out or not budget.fits(size):
                logger.error("展示交付超过容量，请核对已提交历史: pending=%s bytes=%s", budget.count, budget.used)
                return False
        if budget.make_room is not None and not budget.make_room(size):
            logger.error("在途快照占用展示交付容量，请核对已提交历史: bytes=%s", size)
            return False
        budget.count += 1
        budget.used += size
        self._pending.append((operation, size))
        if self.worker is None:
            self.worker = asyncio.create_task(self._run(), name="message-stream-display")
        return True

    def _release_first(self) -> None:
        _, size = self._pending.popleft()
        self.budget.used -= size
        self.budget.count -= 1

    async def _run(self) -> None:
        try:
            while self._pending and not self.timed_out:
                try:
                    operation, _ = self._pending[0]
                    await operation()
                except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001 — 展示失败只报告缺口，不改写已受理业务。
                    if self.timed_out and isinstance(error, asyncio.CancelledError):
                        return
                    report_failure(error, detail="消息流展示交付失败，请从已提交历史核对", diagnostic_logger=logger)
                finally:
                    self._release_first()
        finally:
            self.worker = None

    async def aclose(self) -> None:
        if self.worker is not None:
            await run_cleanup_shielded(self._settle, propagate_cancel=True)

    async def _settle(self) -> None:
        worker = self.worker
        if worker is None:
            return
        done, _ = await asyncio.wait((worker,), timeout=MESSAGE_STREAM_DRAIN_SECONDS)
        if done:
            worker.result()
            return
        self.timed_out = True
        logger.error("消息流展示收尾超时，请核对已提交历史: pending=%s bytes=%s", self.budget.count, self.budget.used)
        # 不再等待可丢弃的观察，但原提交临界区必须自行结算，不能悬挂写盘线程。
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        while self._pending:
            self._release_first()

    async def drain(self) -> None:
        while self.worker is not None:
            await asyncio.shield(self.worker)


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
        self._display: DisplayQueue | None = None
        self._reserved_seq = 0
        self._display_gap_at: int | None = None
        self._queued_interrupt: str | None = None
        self._delivery_finished = False
        self._handoff_task: asyncio.Task[None] | None = None
        self._handoffs: list[dict[str, dict[str, object]]] = []
        self._handoff_bytes = 0
        self._recheck_handoff = False
        self._handoff_resolver: Callable[..., dict[str, dict[str, object]]] | None = None
        self._tool_starts = ExitStack()
        self._register_tool: RegisterToolStart | None = None
        self._wait_registration: Callable[[str], Awaitable[bool]] | None = None

    @property
    def remaining_delivery_bytes(self) -> int:
        return self._display.remaining_bytes if self._display else MESSAGE_STREAM_DELIVERY_BYTES

    async def begin_delivery(
        self, *, wait_registration: Callable[[str], Awaitable[bool]] | None = None,
        budget: DisplayBudget | None = None,
    ) -> None:
        """执行开始后只允许一个生产入口为此流分配顺序。"""
        async with self._store._lock_for(self.turn_stream_id):
            if self._display is not None or self.turn_stream_id in self._store._deliveries:
                raise MessageStreamError(f"消息流已有执行交付者: {self.turn_stream_id}")
            self._reserved_seq = self._store._states[self.turn_stream_id]["snapshot_seq"]
            self._display = DisplayQueue(budget)
            self._display.budget.make_room = partial(self._store._make_delivery_room, self.turn_stream_id)
            self._wait_registration = wait_registration
            self._store._deliveries[self.turn_stream_id] = self
            active = self._store._active_thread_streams.get((self.session_id, self.thread_id))
            if active and active.stream_id == self.turn_stream_id and not active.available:
                self._mark_display_gap(self._reserved_seq + 1)

    def handoff(
        self, candidates: dict[str, tuple[str, dict[str, object]]], transcript: TranscriptCommit | None,
        resolve: Callable[..., dict[str, dict[str, object]]],
    ) -> None:
        """业务已提交。只冻结精确定位，合并同一流上迟到的通知，不占用模型派发名额。"""
        if not candidates:
            return
        queue = self._display
        # 正常提交的水位和可见成员已齐全，沿原收据原地取坐标，无需串行打开历史。
        anchors = resolve(candidates, transcript=transcript) if transcript is not None else None
        if anchors == {}:
            return
        size = self._store._cached_stream_size_bytes(anchors) if anchors else 0
        if (not anchors or queue is None or self._delivery_finished or size > queue.remaining_bytes
                or not self._store._make_delivery_room(self.turn_stream_id, size)):
            self._recheck_handoff = True
        else:
            queue.budget.used += size
            self._handoff_bytes += size
            self._handoffs.append(anchors)
        if self._handoff_task is None:
            self._handoff_resolver = resolve
            self._handoff_task = asyncio.create_task(self._deliver_handoffs(resolve), name="message-stream-handoff")

    async def _deliver_handoffs(self, resolve: Callable[..., dict[str, dict[str, object]]]) -> None:
        queue = self._display
        try:
            while self._handoffs or self._recheck_handoff:
                pending, self._handoffs = self._handoffs, []
                size, self._handoff_bytes = self._handoff_bytes, 0
                recheck, self._recheck_handoff = self._recheck_handoff, False
                try:
                    if not recheck and queue is not None:
                        missing = {(i, kind) for i, anchors in enumerate(pending) for kind in anchors}
                        for i, anchors in enumerate(pending):
                            async def confirmed(kind: str, _payload: Mapping[str, object], *, index=i, batch=missing) -> None:
                                batch.discard((index, kind))

                            for kind, payload in anchors.items():
                                await self.emit(kind, payload, on_committed=confirmed)
                        if missing:
                            await queue.drain()
                        if not missing:
                            continue
                    recheck = True
                    await self._reconcile_handoff(resolve)
                except asyncio.CancelledError:
                    self._recheck_handoff = True
                    raise
                except Exception as error:  # noqa: BLE001 — 展示失败须报告并复核，不能撤销业务提交。
                    self._mark_display_gap(self._reserved_seq + 1)
                    report_failure(error, detail="消息流历史交接失败，请核对已提交历史", diagnostic_logger=logger)
                    if not recheck:
                        self._recheck_handoff = True
                finally:
                    if queue is not None:
                        queue.budget.used -= size
        finally:
            if queue is not None:
                queue.budget.used -= self._handoff_bytes
            self._handoff_bytes = 0
            self._handoffs.clear()
            self._handoff_task = None
            self._handoff_resolver = None

    async def _reconcile_handoff(self, resolve: Callable[..., dict[str, dict[str, object]]]) -> None:
        # 不占用模型或工具准入。新提交另进下一批，旧核对只能结清身份和闭合都匹配的实体。
        if self._display is not None:
            await self._display.drain()
        stream = self.turn_stream_id
        state = self._store._states.get(stream)
        if not state or not state.get("execution_id"):
            return
        models = {item["model_call_id"] for key in ("blocks", "tool_calls")
                  for item in state.get(key, ()) if item.get("model_call_id")}
        if not models:
            return
        pending = {
            "models": sorted(models), "execution_id": state["execution_id"], "turn_id": self.turn_id,
            "blocks": [(item["model_call_id"], item["block_id"], item["block_index"], item["carrier_type"])
                       for item in state.get("blocks", ()) if item.get("model_call_id")],
        }
        anchors = await run_sync_shielded(resolve, {}, pending=pending)
        if anchors:
            await self._store._reconcile_history(stream, anchors, state["execution_id"])

    async def finish_delivery(self) -> None:
        if (queue := self._display) is not None:
            resolve = self._handoff_resolver
            if (task := self._handoff_task) is not None:
                done, _ = await asyncio.wait((task,), timeout=MESSAGE_STREAM_DRAIN_SECONDS)
                if not done:
                    self._recheck_handoff = True
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            async with queue.admission:
                if self._delivery_finished:
                    return
                try:
                    await queue.aclose()
                    if queue.timed_out:
                        self._mark_display_gap(self._reserved_seq)
                finally:
                    self._store._deliveries.pop(self.turn_stream_id)
                    queue.budget.make_room = None
                    self._wait_registration = None
                    self._delivery_finished = True
                    if self._register_tool is not None:
                        self._register_tool = None
                        await run_sync_shielded(self._tool_starts.close)
            if resolve is not None and self._recheck_handoff and self._handoff_task is None:
                self._recheck_handoff = False
                try:
                    await self._reconcile_handoff(resolve)
                except Exception as error:  # noqa: BLE001 — 关停复核失败沿同一展示缺口报告。
                    self._mark_display_gap(self._reserved_seq + 1)
                    report_failure(error, detail="消息流关停复核失败", diagnostic_logger=logger)

    def _begin_attempt(self, attempt: Mapping[str, Any], sequence: int) -> None:
        # 入队和结束共用 queue.admission。连接只在工作线程上串行使用，结果确认走独立事务。
        if self._register_tool is None:
            index = self._store._stream_index(self.session_id)
            self._register_tool = self._tool_starts.enter_context(index.tool_starts(self.turn_stream_id))
        self._register_tool(attempt, sequence)

    def _mark_display_gap(self, sequence: int) -> None:
        if self._display_gap_at is None or sequence < self._display_gap_at:
            self._display_gap_at = sequence
            self._store.publish_history_changed(self.session_id, self.thread_id)

    async def observe(self, operation: Callable[[], Awaitable[object]], retained: Mapping[str, object]) -> None:
        if (queue := self._display) is None:
            await operation()
            return
        async with queue.admission:
            if self._delivery_finished:
                raise MessageStreamTerminalError(f"执行已结束，拒绝迟到观察: {self.turn_stream_id}")
            if self._display_gap_at is not None:
                return
            sequence = self._reserved_seq

            async def after_commit() -> None:
                if self._display_gap_at is None or sequence < self._display_gap_at:
                    await operation()

            size = self._store._cached_stream_size_bytes(retained)
            await queue.submit(after_commit, size)

    async def interrupted_program(self, attempt: str) -> list[dict] | None:
        return await self._store.interrupted_program(self.session_id, self.turn_stream_id, attempt)

    async def record_subcall(
        self, attempt: str, sequence: int, operation_id: str, tool_name: str,
        target: str | None, status: str, settings_key: str | None, settings_ack: str | None,
    ) -> None:
        await run_sync_shielded(
            self._store._stream_index(self.session_id).record_subcall, self.turn_stream_id,
            attempt, sequence, operation_id, tool_name, target, status, settings_key, settings_ack,
        )

    def confirm_tool_results(self, items: Sequence[CanonicalItemRecord]) -> None:
        """仅供业务写入器在提交成功后调用。历史定位和展示交付都不负责结清工具。"""
        attempts = [
            (evidence.tool_execution_id, evidence.tool_invocation_id, evidence.started_seq)
            for item in items if (evidence := item.tool_execution) is not None
            and (evidence.session_id, evidence.thread_id, evidence.turn_stream_id)
            == (self.session_id, self.thread_id, self.turn_stream_id)
        ]
        if attempts:
            self._store._stream_index(self.session_id).confirm_attempts(self.turn_stream_id, attempts)

    async def emit(
        self, event_type: str, payload: Mapping[str, Any], *,
        on_committed: Callable[[str, Mapping[str, object]], Awaitable[None]] | None = None,
        **identity: str | None,
    ) -> dict[str, Any] | None:
        """回执代表受理。展示缺口后只返回已持久登记的工具开始身份，订阅只看 commit 结果。"""
        if (queue := self._display) is None:
            event = await self.commit(event_type, payload, **identity)
            if on_committed is not None:
                await on_committed(event_type, payload)
            return event
        async with queue.admission:
            if self._delivery_finished:
                raise MessageStreamTerminalError(f"执行已结束，拒绝迟到展示: {self.turn_stream_id}")
            if self._display_gap_at is not None and event_type != "tool.started":
                return None
            # 已接纳片段先提交，打断后首次收尾把原控制投影排在自己之前。
            if self._store._pending_interrupts and self._display_gap_at is None:
                state = self._store._states[self.turn_stream_id]
                request = self._store._pending_interrupts.get((self.session_id, self.thread_id, state.get("execution_id")))
                if request is not None and self._queued_interrupt != request.interrupt_request_id:
                    async def project() -> None:
                        async with self._store._lock_for(self.turn_stream_id):
                            await self._store._project_interrupt_locked(self.turn_stream_id, request)

                    if await queue.submit(project, 0):
                        self._queued_interrupt = request.interrupt_request_id
                        self._reserved_seq += 1
                    else:
                        self._mark_display_gap(self._reserved_seq + 1)
                        if event_type != "tool.started":
                            return None
            # 入队前冻结，不能让后续参数增量改写排队中的片段。
            frozen = copy.deepcopy(dict(payload))
            size = self._store._cached_stream_size_bytes(frozen, {"identity": identity})
            seq = self._reserved_seq + 1
            if event_type == "tool.started":
                # 回调等此处登记后才放行工具体。展示停滞、超限或缺口不影响原 attempt 的核对。
                self._store._validate_event_identity_fields(frozen, identity)
                attempt = {**frozen, **{k: v for k, v in identity.items() if v is not None}}
                await run_sync_shielded(self._begin_attempt, attempt, seq)

            async def deliver() -> None:
                if self._display_gap_at is not None and seq >= self._display_gap_at:
                    return
                try:
                    event = await self.commit(event_type, frozen, **identity)
                    if event["event_seq"] != seq:
                        raise MessageStreamError(f"消息流提交顺序冲突: {self.turn_stream_id} seq={seq}")
                except (Exception, asyncio.CancelledError):
                    # 有缺口后停止发布依赖该前缀的镜像，不能把后续事件错配到空缺位置。
                    self._mark_display_gap(seq)
                    raise
                # 同一序号的观察共用已冻结的展示内容。观察失败由队列报告，不撤销已提交事件。
                if on_committed is not None:
                    await on_committed(event_type, frozen)

            if self._display_gap_at is None and not await queue.submit(deliver, size):
                self._mark_display_gap(seq)
                if event_type != "tool.started":
                    return None
            self._reserved_seq = seq
            return {
                "session_id": self.session_id, "thread_id": self.thread_id,
                "turn_stream_id": self.turn_stream_id, "event_seq": seq,
                "type": event_type, "payload": dict(payload),
            }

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

    async def bind_tool_ui(self, execution_id: str, ui: ToolCallUi) -> None:
        await self.observe(
            lambda: self._store.bind_tool_ui(self.turn_stream_id, execution_id, ui),
            ui.model_dump(mode="json", exclude_none=True),
        )

    async def snapshot(self) -> dict[str, Any]:
        """返回不消耗 event_seq 的 snapshot 控制帧。"""
        return await self._store.snapshot_event(self.turn_stream_id)

    async def close_from_execution(self, owner: TurnTerminalStatusWriter, admission: ExecutionAdmission) -> dict[str, Any] | None:
        """收尾只消费 rollout 已提交事实，失败落盘失败时不会发布成功镜像。"""
        await self.finish_delivery()
        terminal = await run_sync_shielded(owner.execution_terminal_result, admission)
        if terminal is None:
            raise RuntimeError("消息流收尾缺少已提交 terminal convergence")
        try:
            return await self._store.mirror_terminal_result(
                self.turn_stream_id, admission, terminal, display_gap=self._display_gap_at is not None,
            )
        except (OSError, sqlite3.Error) as error:
            if not self._delivery_finished:
                raise
            report_failure(error, detail=f"已结算执行的消息流终态写入失败: {self.turn_stream_id}", diagnostic_logger=logger)
            self._store.publish_history_changed(self.session_id, self.thread_id)
            return None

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
    """工作区内的易失展示、短重播与持久控制事实。"""

    def __init__(
        self,
        *,
        path_resolver: SessionCatalogPathResolver,
        workspace_id: str | None = None,
        thread_recovery: ThreadRecovery | None = None,
        settings_receipt: Callable[[str, str | None], Awaitable[Mapping[str, object]]] | None = None,
    ) -> None:
        self._path_resolver = path_resolver
        self._workspace_id = workspace_id
        self._recovery = thread_recovery
        self._settings_receipt = settings_receipt
        self._locks: dict[str, _StreamLock] = {}
        self._deliveries: dict[str, MessageStreamWriter] = {}
        self._index_locks = KeyLockPool()
        self._index_writers: dict[str, tuple[set[str], IdleSQLiteConnection]] = {}
        self._failed_activity_indexes: set[str] = set()
        # 只在受理与首次投影之间保留引用；恢复权威仍是原 execution 的控制事件。
        self._pending_interrupts: dict[tuple[str, str, str], TurnExecutionInterrupt] = {}
        self._states: dict[str, dict[str, Any]] = {}
        self._projection_room: dict[str, int] = {}
        self._snapshot_deliveries: dict[tuple[int, bool], _SnapshotDelivery] = {}
        self._snapshot_flights: dict[str, _SnapshotFlight] = {}
        self._legacy_streams: set[str] = set()
        self._epochs: dict[str, str] = {}
        # 终态统一核算快照与幂等/重放共用的事件正文，只在发布新版本时计费。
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
        self._replay_sizes: dict[str, dict[int, int]] = {}
        # 仅索引仍在保留窗口内的事件，正文与幂等缓存共享；归档幂等事实不能用于续播。
        self._replay_events: dict[str, dict[int, dict[str, Any]]] = {}

    @staticmethod
    def _cached_stream_size_bytes(
        state: Mapping[str, Any], event_ids: Mapping[str, Mapping[str, Any]] | None = None,
        *, seen: set[int] | None = None,
    ) -> int:
        # 核算共享 JSON 对象，不为计算预算再编码出一份完整历史正文。
        pending: list[object] = [state]
        if event_ids is not None:
            pending.append(event_ids)
        if seen is None:
            seen = set()
        size = 0
        while pending:
            value = pending.pop()
            identity = id(value)
            if identity in seen:
                continue
            seen.add(identity)
            size += sys.getsizeof(value)
            # 消息正文和字段名通常占大多数。叶值仍按对象身份计入，只省去容器探测。
            if type(value) is str or value is None or type(value) in (int, bool, float, bytes):
                continue
            if type(value) is dict or isinstance(value, Mapping):
                pending.extend(value.keys())
                pending.extend(value.values())
            elif isinstance(value, (list, tuple)):
                pending.extend(value)
        return size

    def _fit_projection(
        self, state: dict[str, Any], *, event_size: int | None = None, terminal: bool = False,
    ) -> tuple[dict[str, Any], int]:
        # 普通小片段先按整个事件预扣，留出文本块扩宽、容器增长和闭合控制的空间。
        # 余额用完才按实际对象重新计量，不能每个字都遍历一整轮工具。
        if event_size is not None and not terminal:
            room = self._projection_room.get(state["turn_stream_id"], 0) - 4 * event_size - MESSAGE_STREAM_TEXT_WIDENING_BYTES
            if room >= 0:
                return state, room
        limit = MESSAGE_STREAM_PROJECTION_BYTES
        if not terminal:
            limit -= 64 * 1024
        size = self._cached_stream_size_bytes(state)
        for text_limit in (None, 4096, 256):
            if size <= limit:
                break
            state = compact_projection(state, text_limit=text_limit, measure=self._cached_stream_size_bytes)
            size = self._cached_stream_size_bytes(state)
        if size > limit:
            raise MessageStreamError(
                f"消息流必要展示状态超过容量: stream={state['turn_stream_id']} size={size} limit={limit}"
            )
        return state, limit - size

    def _evict_stream_cache(self, turn_stream_id: str) -> None:
        self._states.pop(turn_stream_id, None)
        self._legacy_streams.discard(turn_stream_id)
        self._projection_room.pop(turn_stream_id, None)
        for subscriber in self._subscriptions.pop(turn_stream_id, ()):
            subscriber.invalidate()
        self._epochs.pop(turn_stream_id, None)
        _terminal_cache.pop((ref(self), turn_stream_id), None)
        self._event_ids.pop(turn_stream_id, None)
        self._replay_sizes.pop(turn_stream_id, None)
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
        if self._states.get(turn_stream_id) is not state:
            self._states[turn_stream_id] = state
            self._make_delivery_room(turn_stream_id)
        # 只有终态参与 LRU。活动流逐片推进无需查看其它 Thread 的投影。
        if size_bytes is None and not self._is_terminal_snapshot(state):
            return
        key = (ref(self), turn_stream_id)
        if size_bytes is not None:
            _terminal_cache[key] = size_bytes
        _terminal_cache.move_to_end(key)
        if size_bytes is not None:
            self._prune_terminal_cache(protected_stream_id=turn_stream_id)

    def _prune_terminal_cache(self, *, protected_stream_id: str | None) -> None:
        for key in tuple(_terminal_cache):
            if key[0]() is None:
                del _terminal_cache[key]
        total_bytes = sum(_terminal_cache.values())
        for (owner, stream_id), size in tuple(_terminal_cache.items()):
            if (len(_terminal_cache) <= MESSAGE_STREAM_TERMINAL_CACHE_MAX_ENTRIES
                    and total_bytes <= MESSAGE_STREAM_TERMINAL_CACHE_MAX_BYTES):
                break
            store = owner()
            if (store is None or (store is self and stream_id == protected_stream_id)
                    or store._subscriptions.get(stream_id) or store._readers.get(stream_id)):
                continue
            total_bytes -= size
            store._evict_stream_cache(stream_id)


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

    def _stream_dir(self, session_id: str) -> Path:
        return (
            self._path_resolver.resolve_session_node_for_runtime(session_id)
            / "message_streams"
        )

    _invalid_filename = re.compile(r"[/\\:\x00-\x1f\x7f]")

    @staticmethod
    def _validate_stream_id(turn_stream_id: str, *, context: str) -> None:
        """逻辑流标识只作单一文件名，不解释路径、不归一或回退。"""
        if (
            not isinstance(turn_stream_id, str)
            or not turn_stream_id
            or turn_stream_id in {".", ".."}
            or MessageStreamStore._invalid_filename.search(turn_stream_id)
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

    def bind_thread_runtime(self, session_id: str, thread_id: str, _token: str) -> None:
        # 当前流索引归 Session。兄弟 Thread 共用一个空闲写连接，最多保留四个 Session。
        if resident := self._index_writers.get(session_id):
            resident[0].add(thread_id)
        elif len(self._index_writers) < 4:
            self._index_writers[session_id] = {thread_id}, IdleSQLiteConnection()

    async def release_thread_runtime(self, session_id: str, thread_id: str, _generation: int) -> None:
        if resident := self._index_writers.get(session_id):
            resident[0].discard(thread_id)
            if not resident[0]:
                del self._index_writers[session_id]
                await run_sync_shielded(resident[1].close)

    def _stream_index(self, session_id: str) -> MessageStreamIndex:
        resident = self._index_writers.get(session_id)
        return MessageStreamIndex(self._stream_dir(session_id), writer=resident[1] if resident else None)

    def _publish_current_stream(
        self, session_id: str, mapping: Mapping[str, dict[str, str]], state: Mapping[str, Any], activities: MessageStreamIndex,
    ) -> None:
        if not activities.available():
            activities.prepare()
        try:
            activities.register(state)
            self._write_index(session_id, mapping)
        except Exception:
            # 身份登记和导航发布都成功后才对外开放。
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

    async def _previous_event(self, stream_id: str, event_id: str) -> dict[str, Any] | None:
        previous = self._event_ids.get(stream_id, {}).get(event_id)
        if previous is not None or stream_id not in self._legacy_streams:
            return previous
        # TODO(1.0.23 Insiders)：退出该基线后移除旧日志查询。窗口外身份只在重试时查原件。
        state = self._cached_state(stream_id)

        def lookup() -> dict[str, Any] | None:
            session = state["session_id"]
            for record in self._iter_records(
                self._stream_path(session, stream_id),
                expected_session_id=session, expected_turn_stream_id=stream_id,
            ):
                if record.event["event_id"] == event_id:
                    return record.applied_event or record.event
            return self._read_applied_event_ids_file(
                session, stream_id, thread_id=state["thread_id"], turn_id=state["turn_id"],
            ).get(event_id)

        return await run_sync_shielded(lookup)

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
    ) -> Iterator[_LegacyStreamRecord]:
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
                        if self._bounded_event(applied_event) != event:
                            raise MessageStreamError(f"消息流幂等事件与展示事件不一致: {context}")
                    if not line.endswith(b"\n"):
                        # 完整末条先通过身份、顺序及幂等校验，补齐分隔后才交付。
                        with path.open("ab") as repair_stream:
                            repair_stream.write(b"\n")
                    yield _LegacyStreamRecord(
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
    ) -> list[_LegacyStreamRecord]:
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

    def _write_index(self, session_id: str, mapping: Mapping[str, dict[str, str]]) -> None:
        atomic_write(
            self._index_path(session_id),
            to_json({"format_version": 2, "threads": dict(mapping)}),
            sync_directory=False,
        )

    @staticmethod
    def _bounded_event(event: Mapping[str, Any]) -> dict[str, Any]:
        return {
            **dict(event),
            "payload": bound_json_value(
                event.get("payload", {}),
                max_bytes=MESSAGE_STREAM_EVENT_MAX_PAYLOAD_BYTES,
            ),
        }

    def _read_index(self, session_id: str) -> dict[str, dict[str, str]]:
        path = self._index_path(session_id)
        context = f"session_id={session_id} artifact=index"
        if not path.is_file():
            return {}
        raw = None
        try:
            raw = from_json(path.read_bytes(), cache_strings=False)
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

    def _read_thread_index(self, session_id: str, thread_id: str) -> dict[str, str]:
        """读取指定 Thread 的索引映射；损坏索引仍明确失败。"""
        validate_thread_id(thread_id)
        path = self._index_path(session_id)
        context = f"session_id={session_id} thread_id={thread_id} artifact=index"
        if not path.is_file():
            return {}
        raw = None
        try:
            raw = from_json(path.read_bytes(), cache_strings=False)
            if not isinstance(raw, dict) or raw.get("format_version") != 2:
                raise MessageStreamError(f"消息流索引格式不兼容，需要显式 thread 索引: {context}")
            threads = raw.get("threads")
            if not isinstance(threads, dict):
                raise MessageStreamError(f"消息流索引 threads 必须是对象: {context}")
            turns = threads.get(thread_id, {})
            if not isinstance(turns, dict):
                raise MessageStreamError(f"消息流 thread 索引损坏: {context}")
            for turn_id, stream_id in turns.items():
                if not isinstance(turn_id, str) or not turn_id:
                    raise MessageStreamError(f"消息流 thread 索引损坏: {context}")
                self._validate_stream_id(stream_id, context=context)
            return turns
        except MessageStreamError as error:
            _report_read_failure(error, diagnostic=f"消息流索引校验失败: path={path} record={raw!r}")
            raise
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise _report_read_failure(
                MessageStreamError(f"消息流索引读取失败: {context} error_type={type(error).__name__}"),
                cause=error, diagnostic=f"消息流索引读取失败: path={path} record={raw!r}",
            ) from error

    def _restore_projection(
        self, session_id: str, stream_id: str, record: StreamRecord | None,
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
        # TODO(1.0.23 Insiders)：退出该升级基线后移除旧过程校验和读取。
        if record is None or record.required_files:
            state, identities, replay = self._read_state_from_disk(session_id, stream_id)
            if record is None:
                return state, identities, replay
        else:
            state = self._empty_state(
                session_id=session_id, thread_id=record.thread_id, turn_id=record.turn_id,
                turn_stream_id=stream_id, job_id=record.job_id,
            )
            if record.execution_id is not None:
                state["execution_id"] = record.execution_id
            if record.started_at is not None:
                state["started_at"] = record.started_at
            identities, replay = {}, {}
        # 新代不继承上个进程的展示水位。只从控制事实恢复终态，不推断任何正文或工具结果。
        running, facts = self._stream_index(session_id).recovery_facts(stream_id)
        if running:
            state["tool_executions"].extend(running)
        for fact in facts:
            original = {**fact, "session_id": session_id, "thread_id": record.thread_id,
                        "turn_id": record.turn_id, "turn_stream_id": stream_id}
            event = {**original, "event_seq": state["snapshot_seq"] + 1}
            if not self._is_terminal_event(event) and event["type"] != "interrupt.requested":
                raise MessageStreamError(f"消息流控制事实类型非法: {stream_id}")
            if any(expected is not None and event.get(key) not in (None, expected) for key, expected in (
                ("job_id", record.job_id), ("execution_id", record.execution_id), ("workspace_id", self._workspace_id),
            )):
                raise MessageStreamError(f"消息流控制事实归属冲突: {stream_id}")
            validate_event_payload(event["type"], event["payload"])
            state = apply_event(state, event)
            state["snapshot_seq"] = event["event_seq"]
            # 重试返回原操作回执；重播序号始终属于本次展示代。
            identities[event["event_id"]] = original
            replay[event["event_seq"]] = event
        if record.terminal_commit_id is not None:
            commit = state.get("terminal_commit_id")
            outcome = state.get("terminal_outcome")
            # 失联修正的控制事实先于交接发布，启动时由执行 owner 再核对并补齐交接。
            correcting = (record.terminal_outcome == "execution_lost" and outcome in {"cancelled", "interrupted"}
                          and isinstance(commit, int) and commit > record.terminal_commit_id)
            if not correcting and (commit, outcome) != (record.terminal_commit_id, record.terminal_outcome):
                raise MessageStreamError(f"消息流终态事实与结算交接不一致: {stream_id}")
        return state, identities, replay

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
        # 冷读时仍完整校验已归档身份，但不把旧回执正文永久挂在活动投影上。
        self._read_applied_event_ids_file(
            session_id, turn_stream_id, thread_id=str(state["thread_id"]), turn_id=str(state["turn_id"]),
        )
        replay = {int(record.event["event_seq"]): record.applied_event or record.event for record in records}
        return state, {event["event_id"]: event for event in replay.values()}, replay

    def _locate_stream(
        self, session_id: str, thread_id: str, turn_id: str, execution_id: str | None,
    ) -> tuple[dict[str, dict[str, str]], MessageStreamIndex, StreamRecord | None]:
        # 同一次锁内定位只切换一次工作线程。指定流和按执行恢复仍分别核对原身份。
        self._path_resolver.resolve_thread_node(session_id, thread_id)
        index = self._read_index(session_id)
        activities = self._stream_index(session_id)
        exact = None
        if execution_id is not None and activities.available():
            exact = activities.execution_stream(thread_id, turn_id, execution_id)
        return index, activities, exact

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
        if turn_stream_id is not None:
            self._validate_stream_id(turn_stream_id, context=f"session_id={session_id} artifact=request")
        async with self._index_locks.lock_for(session_id):
            index, activities, exact = await run_sync_shielded(
                self._locate_stream, session_id, thread_id, turn_id, execution_id if turn_stream_id is None else None,
            )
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
                self._epochs[resolved_stream_id] = uuid4().hex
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
                if self._recovery is None:
                    await writer.commit("stream.opened", opened)
                    index.setdefault(thread_id, {})[turn_id] = resolved_stream_id
                    await run_sync_shielded(
                        self._publish_current_stream, session_id, index, self._cached_state(resolved_stream_id), activities,
                    )
                else:
                    with self._recovery.writing(session_id, thread_id):
                        await writer.commit("stream.opened", opened)
                        index.setdefault(thread_id, {})[turn_id] = resolved_stream_id
                        await run_sync_shielded(
                            self._publish_current_stream, session_id, index, self._cached_state(resolved_stream_id), activities,
                        )
                self._set_active_thread_stream(session_id, thread_id, resolved_stream_id)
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
        if (cached := self._states.get(stream_id)) is not None:
            self._touch_cached_state(stream_id, cached)
            return cached
        if record is not None and record.required_files:
            await run_sync_shielded(self._require_process_files, session_id, stream_id, record.required_files)
        state, identities, replay = await run_sync_shielded(self._restore_projection, session_id, stream_id, record)
        terminal = self._is_terminal_snapshot(state)
        state, room = self._fit_projection(state, terminal=terminal)
        sizes: dict[int, int] = {}
        remaining = MESSAGE_STREAM_REPLAY_BYTES
        for seq in reversed(replay):
            if len(sizes) >= MESSAGE_STREAM_TRANSCRIPT_REPLAY_EVENTS:
                break
            event = replay[seq]
            cost = self._cached_stream_size_bytes(event, identities[event["event_id"]])
            if cost > remaining:
                break
            remaining -= cost
            sizes[seq] = cost
        replay = {seq: replay[seq] for seq in reversed(sizes)}
        identities = {event["event_id"]: identities[event["event_id"]] for event in replay.values()}
        size = self._cached_stream_size_bytes(state, identities) if terminal else None
        if record is None or record.required_files:
            self._legacy_streams.add(stream_id)
        if not terminal:
            self._projection_room[stream_id] = room
        self._epochs[stream_id] = uuid4().hex
        self._event_ids[stream_id] = identities
        self._replay_events[stream_id] = replay
        self._replay_sizes[stream_id] = sizes
        self._touch_cached_state(stream_id, state, size_bytes=size)
        return state

    def require_display_capacity(self, session_id: str, thread_id: str, stream_id: str | None = None) -> None:
        active = self._active_thread_streams.get((session_id, thread_id))
        if active and (stream_id is None or active.stream_id == stream_id) and not active.available:
            raise MessageStreamCapacityError("当前执行未取得后端实时展示名额，请从已提交历史查看")

    def _pin_stream(self, stream_id: str, scope: ExitStack) -> None:
        self._readers[stream_id] = self._readers.get(stream_id, 0) + 1

        def release() -> None:
            self._readers[stream_id] -= 1
            if not self._readers[stream_id]:
                del self._readers[stream_id]
                self._prune_terminal_cache(protected_stream_id=None)

        scope.callback(release)

    async def admit_public_read(
        self, session_id: str, thread_id: str, read: MessageStreamRead, *,
        admission: AbstractAsyncContextManager[None],
    ) -> None:
        """逻辑可读性检查和登记占用共用原目录准入，随后才读取正文。"""
        key = session_id, thread_id
        async with admission:
            await run_sync_shielded(self._path_resolver.resolve_readable_thread_node, session_id, thread_id)
            if len(self._public_reads.get(key, ())) >= MESSAGE_STREAM_READERS_PER_THREAD:
                raise MessageStreamCapacityError("该 Thread 的消息流读取已达到并发上限")
            if not _public_read_slots.acquire(blocking=False):
                raise MessageStreamCapacityError("当前后端的消息流读取已达到并发上限")
            read.scope.callback(_public_read_slots.release)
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
        """只读取已登记的消息流，不为历史查询创建空流。"""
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
                self.require_display_capacity(session_id, thread_id, resolved_stream_id)
                self._pin_stream(resolved_stream_id, read_scope)
            return MessageStreamWriter(
                self, session_id=session_id, thread_id=thread_id, turn_id=turn_id,
                turn_stream_id=resolved_stream_id, job_id=state.get("job_id"),
            )

    @asynccontextmanager
    async def _ordered_write(self, stream_id: str) -> AsyncIterator[bool]:
        """其它写入方先等已接纳的前缀。控制决定及取消广播不经过这个展示锁。"""
        writer = self._deliveries.get(stream_id)
        queue = writer._display if writer is not None else None
        worker = queue is not None and asyncio.current_task() is queue.worker
        if writer is None or queue is None or worker:
            async with self._lock_for(stream_id):
                yield worker
            return
        async with queue.admission:
            await queue.drain()
            async with self._lock_for(stream_id):
                try:
                    yield False
                finally:
                    if (state := self._states.get(stream_id)) is not None:
                        writer._reserved_seq = max(writer._reserved_seq, state["snapshot_seq"])

    def stage_interrupt(self, request: TurnExecutionInterrupt) -> None:
        """事件循环内同步登记，绝不为控制广播等待展示锁。"""
        admission = request.admission
        key = (admission.session_id, admission.thread_id, admission.execution_id)
        if self._pending_interrupts.setdefault(key, request) != request:
            raise MessageStreamError("原执行的待投影打断身份冲突")

    async def project_interrupt(self, request: TurnExecutionInterrupt, *, started_at: str | None) -> None:
        admission = request.admission
        assert admission.turn_id is not None
        writer = await self.open(
            session_id=admission.session_id, thread_id=admission.thread_id, turn_id=admission.turn_id,
            job_id=admission.job_id, execution_id=admission.execution_id, started_at=started_at,
        )
        async with self._ordered_write(writer.turn_stream_id):
            await self._project_interrupt_locked(writer.turn_stream_id, request)

    async def _project_interrupt_locked(self, stream_id: str, request: TurnExecutionInterrupt) -> None:
        admission = request.admission
        state = self._states[stream_id]
        if (state["session_id"], state["thread_id"], state["turn_id"], state.get("job_id"), state.get("execution_id")) != (
            admission.session_id, admission.thread_id, admission.turn_id, admission.job_id, admission.execution_id,
        ):
            raise MessageStreamError("打断投影与原执行归属冲突")
        await self._commit_locked(
            stream_id, "interrupt.requested", request.payload, event_id=request.interrupt_request_id, job_id=admission.job_id,
        )
        self._pending_interrupts.pop((admission.session_id, admission.thread_id, admission.execution_id), None)

    async def has_unconfirmed_interrupt(self, admission: ExecutionAdmission) -> bool:
        """TODO(1.0.23 Insiders)：退出该升级基线后移除旧展示证据的防重放检查。"""
        if admission.turn_id is None:
            return False
        with ExitStack() as scope:
            try:
                stream = await self.open_existing(
                    session_id=admission.session_id, thread_id=admission.thread_id,
                    turn_id=admission.turn_id, execution_id=admission.execution_id, read_scope=scope,
                )
            except (MessageStreamNotFoundError, MessageStreamExpiredError):
                return False
            state = await self.get_state(stream.turn_stream_id)
        interrupt = state.get("interrupt_state")
        return isinstance(interrupt, Mapping) and interrupt.get("status") == "requested"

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
        except MessageStreamNotFoundError:
            # 首次派发前就退出的 Job 可能比投影任务更早交接终态。
            request = self._pending_interrupts.get((admission.session_id, admission.thread_id, admission.execution_id))
            if request is None:
                raise
            record = await run_sync_shielded(
                owner.execution_queue_record, admission.session_id, admission.thread_id, admission.job_id,
            )
            if record.cursor.admission != admission:
                raise MessageStreamError("打断终态与执行队列归属冲突")
            stream = await self.open(
                session_id=admission.session_id, thread_id=admission.thread_id, turn_id=turn_id,
                execution_id=admission.execution_id, job_id=admission.job_id, started_at=record.turn_started_at,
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
            self._cached_state(turn_stream_id)
            return copy.deepcopy(await self._previous_event(turn_stream_id, event_id))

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
        # 取进入队列时的顺序。先到的 delta 保留位置，后到的收尾不得越过打断投影。
        pending = None
        if self._pending_interrupts and (current := self._states.get(turn_stream_id)) is not None:
            pending = self._pending_interrupts.get((current["session_id"], current["thread_id"], current.get("execution_id")))
        async with self._ordered_write(turn_stream_id) as queued:
            if pending is not None and not queued:
                await self._project_interrupt_locked(turn_stream_id, pending)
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
                queued=queued,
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
        queued: bool = False,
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
        digest = None
        if event_id is not None:
            previous = await self._previous_event(turn_stream_id, event_id)
            previous_payload = previous.get("payload") if previous is not None else None
            identity_conflict = (
                previous is not None
                and (
                    previous.get("type") != event_type
                    or previous.get("payload") != payload
                    or previous.get("job_id") != (job_id or state.get("job_id"))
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
            if identity_conflict:
                raise MessageStreamError(
                    "重复 event_id 的消息流事件内容不一致: "
                    f"turn_stream_id={turn_stream_id} event_id={event_id}"
                )
            if previous is not None:
                return copy.deepcopy(previous)
            # 显式身份脱离短重播窗口后仍可核验，不为重试保留大段事件原文。
            digest = sha256(json.dumps(
                [event_type, payload, identity_fields, job_id or state.get("job_id")],
                sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
            ).encode()).digest()
            receipt = await run_sync_shielded(
                self._stream_index(str(state["session_id"])).receipt, turn_stream_id, event_id,
            )
            if receipt is not None:
                if digest != receipt[0]:
                    raise MessageStreamError(f"重复 event_id 的消息流事件内容不一致: event_id={event_id}")
                return {**{key: state[key] for key in ("session_id", "thread_id", "turn_id", "turn_stream_id",
                                                      "execution_id") if state.get(key) is not None},
                        **{key: value for key, value in identity_fields.items() if value is not None},
                        **({"job_id": job} if (job := job_id or state.get("job_id")) is not None else {}),
                        "event_id": event_id, "event_seq": receipt[2], "emitted_at": receipt[1],
                        "type": event_type, "payload": copy.deepcopy(payload)}
        current_status = state["stream_status"]
        # 已提交的自然终态仍由 execution 裁决，旧展示上的请求不能推翻它。
        if current_status == "interrupting" and event_type not in INTERRUPTING_ALLOWED_EVENT_TYPES and not (
            event_type == "stream.completed" and isinstance(payload.get("terminal_commit_id"), int)
            and payload.get("terminal_outcome") in {"completed", "completed_empty"}
        ):
            raise MessageStreamTerminalError(
                f"中断闸门拒绝新的消息流事件: turn_stream_id={turn_stream_id} type={event_type}"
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
            raise MessageStreamTerminalError(
                f"终态消息流拒绝新事件: turn_stream_id={turn_stream_id} status={current_status} type={event_type}"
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
        if (handoff := next_state.get("history_handoff")) and handoff["snapshot_seq"] == next_seq:
            event["history_handoff"] = handoff
        if event_type == "stream.completed":
            self._validate_completed_state(next_state)
        if resolved_job_id is not None:
            next_state["job_id"] = resolved_job_id
        next_state["snapshot_seq"] = next_seq
        session_id = str(state["session_id"])
        terminal = self._is_terminal_event(event)
        event_size = self._cached_stream_size_bytes(event)
        next_state, room = self._fit_projection(next_state, event_size=event_size, terminal=terminal)
        uncertain = None
        if (digest is not None or terminal or event_type == "interrupt.requested"
                or (not queued and event_type in {"tool.started", "tool.completed"})
                or event_type.startswith("activity.")):
            index = self._stream_index(session_id)
            try:
                await run_sync_shielded(index.record_facts, state, next_state, event, digest, terminal=terminal, queued=queued)
            except (Exception, asyncio.CancelledError) as error:
                # 已结算的 worker 可能丢失返回。只在原显式回执证明本次已经提交时发布一次。
                if digest is None or event_id is None or await run_sync_shielded(
                    index.receipt, turn_stream_id, event_id,
                ) != (digest, event["emitted_at"], next_seq):
                    raise
                uncertain = error
        # 普通片段只经过内存接纳，重播与按 ID 查询共用对象，超限时同时释放。
        retained = self._replay_events.setdefault(turn_stream_id, {})
        identities = self._event_ids.setdefault(turn_stream_id, {})
        sizes = self._replay_sizes.setdefault(turn_stream_id, {})
        retained[next_seq] = identities[event["event_id"]] = event
        sizes[next_seq] = event_size
        if terminal:
            self._projection_room.pop(turn_stream_id, None)
        else:
            self._projection_room[turn_stream_id] = room
        while len(retained) > MESSAGE_STREAM_TRANSCRIPT_REPLAY_EVENTS or sum(sizes.values()) > MESSAGE_STREAM_REPLAY_BYTES:
            first = next(iter(retained))
            identities.pop(retained.pop(first)["event_id"], None)
            del sizes[first]
        size_bytes = self._cached_stream_size_bytes(next_state, identities) if self._is_terminal_snapshot(next_state) else None
        self._touch_cached_state(turn_stream_id, next_state, size_bytes=size_bytes)
        if self._is_terminal_event(event):
            thread_key = (session_id, str(state["thread_id"]))
            if (active := self._active_thread_streams.get(thread_key)) and active.stream_id == turn_stream_id:
                if next_state.get("_had_committed_reply") or any(has_reply(block) for block in next_state["blocks"]):
                    self._thread_replies.add(thread_key)
                self._set_active_thread_stream(*thread_key, None)
        for subscription in tuple(self._subscriptions.get(turn_stream_id, ())):
            try:
                subscription.offer(next_seq)
            except Exception:
                subscription.invalidate()
                logger.exception("消息流订阅唤醒失败并关闭: turn_stream_id=%s", turn_stream_id)
        if uncertain is not None:
            raise uncertain
        return copy.deepcopy(event)

    async def _close_running_blocks_locked(
        self,
        turn_stream_id: str,
        *,
        job_id: str | None,
        display_gap: bool = False,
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
                    "completion_reason": "display_gap" if display_gap else "stream_completed",
                    "partial": display_gap,
                },
                model_call_id=(
                    str(item["model_call_id"])
                    if isinstance(item.get("model_call_id"), str)
                    else None
                ),
                block_id=str(item["block_id"]),
                job_id=job_id,
            )

    async def bind_tool_ui(self, turn_stream_id: str, execution_id: str, ui: ToolCallUi) -> None:
        async with self._lock_for(turn_stream_id):
            state = self._states[turn_stream_id]
            candidate = {**state, "tool_executions": [
                {**item, "ui": ui.model_dump(mode="json", exclude_none=True)}
                if item["tool_execution_id"] == execution_id else item
                for item in state["tool_executions"]
            ]}
            terminal = self._is_terminal_snapshot(candidate)
            updated, room = self._fit_projection(candidate, terminal=terminal)
            if not terminal:
                self._projection_room[turn_stream_id] = room
            size = self._cached_stream_size_bytes(updated, self._event_ids.get(turn_stream_id)) if terminal else None
            self._touch_cached_state(turn_stream_id, updated, size_bytes=size)

    async def _reconcile_history(
        self, stream: str, anchors: Mapping[str, dict[str, object]], execution_id: str,
    ) -> None:
        async with self._ordered_write(stream):
            state = self._states.get(stream)
            if not state or state.get("execution_id") != execution_id:
                return
            if not self._is_terminal_snapshot(state):
                for kind, payload in anchors.items():
                    await self._commit_locked(stream, kind, payload)
                return
            # 终态不追加事件。替换同序快照时让旧代游标失效，原终态回执及未读事实保持不变。
            for kind, payload in anchors.items():
                state = apply_event(state, {"type": kind, "payload": payload, "event_seq": state["snapshot_seq"]})
            state, _ = self._fit_projection(state, terminal=True)
            self._epochs[stream] = uuid4().hex
            for observer in self._subscriptions.pop(stream, ()):
                observer.invalidate()
            self._replay_events[stream] = {}
            self._replay_sizes[stream] = {}
            self._event_ids[stream] = {}
            self._touch_cached_state(stream, state, size_bytes=self._cached_stream_size_bytes(state))
            key = (state["session_id"], state["thread_id"])
            if (active := self._active_thread_streams.get(key)) and active.stream_id == stream:
                self._set_active_thread_stream(*key, stream)
            self.publish_history_changed(*key)

    async def snapshot_event(self, turn_stream_id: str) -> dict[str, Any]:
        """构造与当前展示代水位一致的控制帧，不分配新的事件序号。"""
        epoch = self.stream_epoch(turn_stream_id)
        state = await self.get_state(turn_stream_id)
        state["stream_epoch"] = epoch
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

    def stream_epoch(self, turn_stream_id: str) -> str:
        return self._epochs[turn_stream_id]

    def _delivery_room(self, stream_id: str, *, include_bodies: bool = True) -> int:
        writer = self._deliveries.get(stream_id)
        available = writer.remaining_delivery_bytes if writer else MESSAGE_STREAM_DELIVERY_BYTES
        if flight := self._snapshot_flights.get(stream_id):
            available -= flight.reserved
        if not include_bodies or not self._snapshot_deliveries:
            return available
        # 同一投影的字符串只计一次。换版后不再共享的块和旧状态容器转入交付占用。
        held = [(delivery.state, delivery.body) for delivery in self._snapshot_deliveries.values()
                if delivery.state is not None and delivery.state["turn_stream_id"] == stream_id]
        if not held:
            return available
        current = self._states[stream_id]
        # 快照和投影按实体写时复制。相同分支不必再走入工具参数、结果及活动详情。
        # 正文块与工具结果例外，编码后的分段也会直接借用其中的字符串，须登记这些共享引用。
        seen = {
            id(value) for name, value in current.items()
            if name not in {"blocks", "tool_executions"} and all(state.get(name) is value for state, _ in held)
        }
        self._cached_stream_size_bytes(current, seen=seen)
        extra = self._cached_stream_size_bytes({"held": held}, seen=seen)
        return available - extra

    def _make_delivery_room(self, stream_id: str, pending: int = 0) -> bool:
        """慢读取不能挤掉当前活动投影和新事件。按接纳顺序释放失效交付。"""
        if stream_id not in self._snapshot_flights:
            return True
        if pending > self._delivery_room(stream_id, include_bodies=False):
            # 编码临时空间和网络在途片段不可撤销。连释放全部旧正文都无法接纳时，不破坏仍可读的快照。
            return False
        for key, delivery in tuple(self._snapshot_deliveries.items()):
            if delivery.state["turn_stream_id"] != stream_id:
                continue
            if self._delivery_room(stream_id) >= pending:
                return True
            del self._snapshot_deliveries[key]
            delivery.state = delivery.body = None
        return True

    async def encode_snapshot(
        self, stream_id: str, *, transcript: bool, read_scope: ExitStack,
        encode: Callable[[dict[str, Any], SnapshotTextPositions], tuple[SnapshotPart, ...]],
    ) -> Iterator[bytes | str]:
        """已获准的同版读者共享不可变正文，最后一个读者释放后不保留副本。"""
        state = self._cached_state(stream_id)
        epoch = self.stream_epoch(stream_id)
        # 工具 UI 绑定也会换投影，但不会分配事件序号。占用期间保留原对象以固定身份。
        key = id(state), transcript
        delivery = self._snapshot_deliveries.get(key)
        if delivery is None:
            if not _snapshot_slots.acquire(blocking=False):
                raise MessageStreamCapacityError("消息流快照交付已满，请在现有读取结束后重试")
            delivery = self._snapshot_deliveries[key] = _SnapshotDelivery(state)
        # 等待同版编码的读者不能在交付撤销后继续持有旧投影。
        del state
        flight = self._snapshot_flights.get(stream_id)
        if flight is None:
            flight = self._snapshot_flights[stream_id] = _SnapshotFlight()
        flight.readers += 1
        delivery.readers += 1
        sending = False

        def release() -> None:
            if sending:
                flight.reserved -= _SNAPSHOT_READER_BYTES
            flight.readers -= 1
            if not flight.readers:
                del self._snapshot_flights[stream_id]
            delivery.readers -= 1
            if not delivery.readers:
                if self._snapshot_deliveries.get(key) is delivery:
                    del self._snapshot_deliveries[key]
                delivery.state = delivery.body = None
                _snapshot_slots.release()

        read_scope.callback(release)

        def render() -> tuple[SnapshotPart, ...]:
            source = delivery.state
            if source is None:
                raise MessageStreamCapacityError("消息流快照已撤销，请重新读取当前版本")
            if transcript:
                source = uncommitted_projection(source)
            # 参数会经过 DTO、Protobuf 和 JSON 转换，给临时副本和其它字段留出空间。
            if source["tool_calls"]:
                source = snapshot_tool_previews(
                    source, budget=MESSAGE_STREAM_DELIVERY_BYTES // 8, measure=self._cached_stream_size_bytes,
                )
            positions: SnapshotTextPositions = {}
            snapshot = snapshot_projection(source, text_positions=positions)
            del source
            snapshot["stream_epoch"] = epoch
            return encode(snapshot, positions)

        async with flight.lock:
            if delivery.body is None and delivery.state is not None:
                if self._delivery_room(stream_id) < _SNAPSHOT_ENCODING_BYTES:
                    raise MessageStreamCapacityError("消息流快照编码超过在途容量，请稍后重新读取")
                flight.reserved += _SNAPSHOT_ENCODING_BYTES
                try:
                    body = await run_sync_shielded(render)
                finally:
                    flight.reserved -= _SNAPSHOT_ENCODING_BYTES
                if delivery.state is not None:
                    # 编码期间投影可能换版，只从仍有效的原版按位置借用正文。
                    delivery.body = snapshot_text_parts(delivery.state, body)
            # 同版等待者尚未取得发送片段。按取得锁的先后顺序，在共享正文计费后分配。
            if delivery.body is None or self._delivery_room(stream_id) < _SNAPSHOT_READER_BYTES:
                raise MessageStreamCapacityError("消息流快照超过在途容量，请稍后重新读取")
            flight.reserved += _SNAPSHOT_READER_BYTES
            sending = True
            return delivery.parts()

    async def get_state(self, turn_stream_id: str) -> dict[str, Any]:
        # 提交整体替换缓存状态；线程复制捕获的版本，不阻塞事件循环或重复复制控制帧。
        return await asyncio.to_thread(snapshot_projection, self._cached_state(turn_stream_id))

    async def interrupted_program(self, session_id: str, stream_id: str, attempt: str) -> list[dict] | None:
        calls = await run_sync_shielded(self._stream_index(session_id).pending_subcalls, stream_id, attempt)
        if not calls:
            return None
        for call in calls:
            key = call.pop("settings_key")
            ack = call.pop("settings_ack")
            if call["status"] in {"running", "submitting"}:
                call["status"] = "unknown"
            if key is not None:
                if self._settings_receipt is None or (call["target"] or call["tool_name"]) != "apply_settings":
                    raise MessageStreamError("未结设置操作缺少所属目标或回执读取入口")
                receipt = await self._settings_receipt(key, ack)
                call["receipt"] = receipt
                if receipt["state"] in {"active", "saved", "applied", "restart_required", "pending_restart",
                                        "ready", "succeeded", "uninstalled"}:
                    call["status"] = "succeeded"
                elif receipt["state"] in {"failed", "rejected", "denied", "conflict"}:
                    call["status"] = "error"
                elif receipt["state"] == "cancelled":
                    call["status"] = "cancelled"
                else:
                    call["status"] = "unknown"
            status = call["status"]
            if status == "succeeded":
                call["status"] = "success"
            else:
                code = {"unknown": "tool_outcome_unknown", "cancelled": "aborted",
                        "not_started": "tool_not_started"}.get(status, "tool_error")
                call.update(status="partial" if status == "partial" else "error",
                            error={"code": code, "message": "程序中断，请核对原操作和回执，不要重发。"})
            call["unavailable"] = "interrupted"
        return calls

    @staticmethod
    def _recovered_result(calls: list[dict], *, direct: bool) -> str:
        if direct:
            call, = calls
            receipt = call["receipt"]
            if receipt["operation_id"] != call["operation_id"]:
                raise MessageStreamError("设置回执与原操作身份不一致")
            if call["status"] == "success":
                result = failure_result("result_unavailable", "原操作已确认，但返回正文缺失，不要重复提交。", receipt, partial=True)
            else:
                result = {**call, "result": receipt}
                del result["receipt"]
        else:
            result = program_result(calls, None, "程序执行中断，未重放程序。")
        return json.dumps(result, ensure_ascii=False)

    async def reconcile_job_tools(
        self, *, admission: ExecutionAdmission, terminal_status_writer: TurnTerminalStatusWriter,
    ) -> dict[str, object] | None:
        """复核已启动的调用。只有未被原业务持有的结果才按通用未知结算。"""
        if admission.turn_id is None:
            return None
        session_id, thread_id, job_id = admission.session_id, admission.thread_id, admission.job_id
        try:
            stream = await self.open_existing(
                session_id=session_id, thread_id=thread_id,
                turn_id=admission.turn_id, execution_id=admission.execution_id,
            )
        except (MessageStreamNotFoundError, MessageStreamExpiredError):
            return None
        stream_id = stream.turn_stream_id
        state = await self.get_state(stream_id)
        if state["job_id"] != job_id:
            raise MessageStreamError("工具恢复的持久消息流与原 Job owner 不一致")
        if state["stream_status"] in TERMINAL_STREAM_STATUSES:
            return None
        stream_verified = True
        observations = []
        for attempt in state["tool_executions"]:
            if attempt["status"] != "running":
                continue
            if attempt.get("tool_name") == "wait_for_thread":
                # 等待页由通信 owner 保管，下一次请求有权时才可读取。通用未知结果会遮蔽这个入口。
                observations.append(attempt["tool_call_id"])
                continue
            program = calls = None
            if attempt.get("tool_name") in {"run_code", "apply_settings"}:
                calls = await self.interrupted_program(session_id, stream_id, attempt["tool_execution_id"])
                if calls:
                    program = self._recovered_result(calls, direct=attempt["tool_name"] == "apply_settings")
            completion = ToolResultCompletion(
                model_call_id=attempt.get("model_call_id"),
                tool_call_id=attempt.get("tool_call_id"),
                tool_invocation_id=attempt.get("tool_invocation_id"),
                tool_attempt_id=attempt.get("tool_attempt_id"),
                tool_name=attempt.get("tool_name"), content=program or RECOVERED_TOOL_RESULT_UNKNOWN,
                program_calls=calls if attempt["tool_name"] == "run_code" else None,
                ui=result_ui(ToolCallUi.model_validate(attempt["ui"]) if attempt.get("ui") else None,
                             calls if attempt["tool_name"] == "run_code" else None),
                tool_outcome="unknown",
                tool_execution=replace(
                    ToolExecutionEvidence.from_started_snapshot(state, attempt),
                    status="completed", outcome="outcome_unknown",
                ),
            )
            if completion.tool_attempt_id != attempt.get("tool_execution_id"):
                raise MessageStreamError("工具恢复的 execution/attempt 身份不一致")
            item = await asyncio.to_thread(
                terminal_status_writer.commit_tool_result,
                session_id=session_id, thread_id=thread_id, job_id=job_id,
                completion=completion, recovery="observation" if program else "restart",
            )
            if item is None:
                # 原调用声明本身未提交，不能把缺口解释为未开始。
                stream_verified = False
                continue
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
        if not stream_verified:
            return None
        return {"verified_tool_stream": stream_id, **({"interrupted_observations": observations} if observations else {})}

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
        record = activities.stream(stream_id)
        if record is None:
            raise MessageStreamError(f"结算缺少消息流登记: {stream_id}")
        files = None
        if record.required_files:
            files = sum(1 << bit for bit, path in enumerate(self._process_paths(admission.session_id, stream_id))
                        if path.is_file())
            self._require_process_files(admission.session_id, stream_id, record.required_files)
        settled_at = int(datetime.now(UTC).timestamp() * 1_000_000)
        activities.settle(stream_id, admission.execution_id, admission.job_id, terminal.commit_id,
                          terminal.outcome, settled_at, files)
        if self._recovery is not None:
            self._recovery.changed(admission.session_id, admission.thread_id)

    async def _close_display_gap_locked(self, stream_id: str, job_id: str) -> None:
        """只关闭缺失后续镜像的活动项，重放仍通过同一批公开事件收敛。"""
        state = self._states[stream_id]
        await self._close_running_blocks_locked(stream_id, job_id=job_id, display_gap=True)
        for model in state["model_calls"]:
            if model["status"] == "running":
                await self._commit_locked(stream_id, "model.failed", {
                    "model_call_id": model["model_call_id"], "attempt": model["attempt"],
                    "outcome": "execution_lost", "error_code": "display_gap", "retryable": False,
                    "completion_reason": "display_gap", "message": "模型展示不完整，请核对已提交历史",
                }, job_id=job_id)
        for call in state["tool_calls"]:
            if call["status"] in {"accumulating", "streaming", "running"}:
                await self._commit_locked(stream_id, "tool_call.completed", {
                    "tool_call_id": call["tool_call_id"], "tool_name": call["tool_name"],
                    "status": "incomplete", "completion_reason": "display_gap",
                }, job_id=job_id)
        for tool in state["tool_executions"]:
            if tool["status"] in {"running", "waiting", "stopping"}:
                await self._commit_locked(stream_id, "tool.completed", {
                    "tool_call_id": tool["tool_call_id"], "tool_execution_id": tool["tool_execution_id"],
                    "tool_name": tool["tool_name"], "status": "completed",
                    "outcome": "outcome_unknown", "completion_reason": "display_gap",
                }, job_id=job_id, tool_attempt_id=tool.get("tool_attempt_id"),
                    tool_invocation_id=tool.get("tool_invocation_id"), model_call_id=tool.get("model_call_id"))
        for activity in state["activities"]:
            if activity["status"] in {"running", "waiting", "stopping"}:
                await self._commit_locked(stream_id, "activity.completed", {
                    "activity_id": activity["activity_id"], "kind": activity["kind"], "status": "completed",
                    "outcome": "outcome_unknown", "summary": "活动展示不完整，请核对已提交历史",
                }, job_id=job_id)

    async def mirror_terminal_result(
        self, turn_stream_id: str, admission: ExecutionAdmission, terminal: ExecutionTerminalResult,
        *, display_gap: bool = False,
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
            pending = self._pending_interrupts.get((admission.session_id, admission.thread_id, admission.execution_id))
            if pending is not None:
                await self._project_interrupt_locked(turn_stream_id, pending)
                state = self._states[turn_stream_id]
            event_id = f"terminal:{admission.execution_id}:{terminal.commit_id}"
            previous = await self._previous_event(turn_stream_id, event_id)
            payload: dict[str, Any] = {
                "terminal_commit_id": terminal.commit_id, "terminal_outcome": terminal.outcome,
            }
            if terminal.outcome in {"completed", "completed_empty"}:
                if display_gap and previous is None and not self._is_terminal_snapshot(state):
                    await self._close_display_gap_locked(turn_stream_id, admission.job_id)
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
                # 只有控制事实已提交后，才允许发布精确交接。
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

    def _thread_recovery_stream_ids(
        self, session_id: str, thread_id: str, activities: MessageStreamIndex,
        locations: Mapping[str, str],
    ) -> list[tuple[str, StreamRecord | None]]:
        retained = activities.recovery_streams(thread_id)
        if any(stream.thread_id != thread_id for stream in retained.values()):
            raise MessageStreamError(f"消息流恢复索引越过 Thread 边界: session_id={session_id} thread_id={thread_id}")
        candidates: dict[str, StreamRecord | None] = dict(retained)
        for stream_id, record in retained.items():
            if record.required_files:
                self._require_process_files(session_id, stream_id, record.required_files)
            elif native_io_path(self._stream_path(session_id, stream_id)).is_file():
                raise MessageStreamError(f"内存流出现未登记的过程日志，保留原件: {stream_id}")
        indexed = activities.streams_for_thread(thread_id, tuple(locations.values()))
        for stream_id in locations.values():
            self._validate_stream_id(stream_id, context=f"session_id={session_id} thread_id={thread_id} artifact=index")
            if stream_id in candidates:
                continue
            record = indexed.get(stream_id)
            if record is not None:
                if record.thread_id != thread_id:
                    raise MessageStreamError(f"消息流索引越过 Thread 边界: session_id={session_id} thread_id={thread_id}")
                events_path = native_io_path(self._stream_path(session_id, stream_id))
                if record.required_files == 0 and events_path.is_file():
                    raise MessageStreamError(f"内存流出现未登记的过程日志，保留原件: {stream_id}")
                # 已有终态交接的流不能因仍在导航索引中而重复恢复。
                continue
            events_path = native_io_path(self._stream_path(session_id, stream_id))
            if events_path.is_file():
                self._require_process_files(session_id, stream_id, 1)
                candidates[stream_id] = None
        return sorted(candidates.items())

    async def has_unfinished_streams(self, session_id: str, thread_id: str) -> bool:
        """只读判断指定 Thread 是否有消息流需要恢复，不读取正文或执行迁移。"""
        validate_thread_id(thread_id)
        activities = self._stream_index(session_id)
        if activities.available() and await run_sync_shielded(activities.has_recovery_streams, thread_id):
            return True
        locations = await run_sync_shielded(self._read_thread_index, session_id, thread_id)
        indexed = await run_sync_shielded(
            activities.streams_for_thread, thread_id, tuple(locations.values()),
        ) if locations and activities.available() else {}
        for stream_id in locations.values():
            record = indexed.get(stream_id)
            if record is not None:
                if record.thread_id != thread_id:
                    raise MessageStreamError(f"消息流索引越过 Thread 边界: session_id={session_id} thread_id={thread_id}")
                continue
            if native_io_path(self._stream_path(session_id, stream_id)).is_file():
                return True
        return False

    async def reconcile_thread(
        self, session_id: str, thread_id: str, *,
        terminal_status_writer: TurnTerminalStatusWriter | None = None,
        resumed_job_ids: frozenset[str] | set[str] = frozenset(),
    ) -> int:
        """恢复单个 Thread 的未结流；不扫描 Session 的其它 Thread 或迁移索引。"""
        validate_thread_id(thread_id)
        activities = self._stream_index(session_id)
        locations = await run_sync_shielded(self._read_thread_index, session_id, thread_id)
        if not activities.available() and not locations:
            return 0
        stream_ids = await run_sync_shielded(
            self._thread_recovery_stream_ids, session_id, thread_id, activities, locations,
        ) if activities.available() else [
            (stream_id, None) for stream_id in locations.values()
            if native_io_path(self._stream_path(session_id, stream_id)).is_file()
        ]
        reconciled = 0
        for turn_stream_id, indexed in stream_ids:
            reconciled += await self._reconcile_stream(
                session_id, thread_id, turn_stream_id, indexed, locations,
                terminal_status_writer=terminal_status_writer, resumed_job_ids=resumed_job_ids,
                activities=activities,
            )
        self._failed_activity_indexes.discard(session_id)
        return reconciled

    async def _reconcile_stream(
        self, session_id: str, thread_id: str, turn_stream_id: str,
        indexed: StreamRecord | None, locations: Mapping[str, str], *,
        terminal_status_writer: TurnTerminalStatusWriter | None,
        resumed_job_ids: frozenset[str] | set[str], activities: MessageStreamIndex,
    ) -> int:
        if indexed is not None and indexed.thread_id != thread_id:
            raise MessageStreamError(f"消息流恢复索引越过 Thread 边界: session_id={session_id} thread_id={thread_id}")
        # 交接索引在终态事件落盘后发布；原件存在性已检查，正文由首次读取校验。
        if (indexed is not None and indexed.terminal_commit_id is not None
                and indexed.execution_id is not None and indexed.job_id is not None
                and indexed.terminal_outcome not in {None, "execution_lost"}):
            self._evict_stream_cache(turn_stream_id)
            return 0
        try:
            async with self._lock_for(turn_stream_id):
                state = await self._load_retained_state(session_id, turn_stream_id, indexed)
                if state["thread_id"] != thread_id:
                    raise MessageStreamError(f"消息流正文越过 Thread 边界: session_id={session_id} thread_id={thread_id}")
                if indexed is None or indexed.required_files:
                    current = locations.get(state["turn_id"]) == turn_stream_id
                    await run_sync_shielded(activities.recover, state, current=current)
        except MessageStreamNotFoundError:
            logger.info("启动恢复跳过空消息流: session_id=%s turn_stream_id=%s", session_id, turn_stream_id)
            return 0
        closed = state["stream_status"] in TERMINAL_STREAM_STATUSES
        terminal = admission = None
        if terminal_status_writer is not None and state.get("job_id"):
            try:
                admission, terminal = await run_sync_shielded(
                    terminal_status_writer.job_settlement, session_id, thread_id=thread_id, job_id=state["job_id"],
                )
            except KeyError:
                if not closed:
                    raise
        if terminal is not None and admission is not None and (not closed or admission.turn_id == state["turn_id"]) and (
            not closed or state.get("terminal_commit_id") == terminal.commit_id
            or state.get("terminal_outcome") == "execution_lost" and terminal.outcome in {"cancelled", "interrupted"}
        ):
            if terminal.after_interrupt_requested and not closed and terminal_status_writer is not None:
                request = await run_sync_shielded(terminal_status_writer.turn_execution_interrupt, admission)
                if request is not None:
                    self.stage_interrupt(request)
            await self.mirror_terminal_result(turn_stream_id, admission, terminal, display_gap=not closed)
            reconciled = int(state.get("terminal_commit_id") != terminal.commit_id)
        elif closed:
            logger.warning("保留无法确认精确结算交接的消息流: session_id=%s turn_stream_id=%s", session_id, turn_stream_id)
            reconciled = 0
        elif state.get("job_id") in resumed_job_ids:
            return 0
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
            reconciled = 1
        if closed:
            self._evict_stream_cache(turn_stream_id)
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
            if self._readers.get(stream_id) or self._subscriptions.get(stream_id):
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
                    owner.job_settlement, session_id, thread_id=record.thread_id, job_id=record.job_id,
                )
                if (admission is None or terminal is None or
                        (admission.session_id, admission.thread_id, admission.job_id, admission.turn_id, admission.execution_id)
                        != (session_id, record.thread_id, record.job_id, record.turn_id, record.execution_id)
                        or (terminal.commit_id, terminal.outcome) != (record.terminal_commit_id, record.terminal_outcome)):
                    raise MessageStreamError("回收候选与原执行权威终态不一致")
                if record.required_files:
                    await run_sync_shielded(self._require_process_files, session_id, stream_id, record.required_files)
                try:
                    await run_sync_shielded(index.publish_expiry, record)
                    batch.expired += 1
                finally:
                    # 取消也可能已提交过期，原缓存不得继续接受迟到写入。
                    self._evict_stream_cache(stream_id)
        # 过期已持久可见。继续持有 Session 删除等待的 holder，物理删除只访问旧流文件。
        if record.required_files:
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
            if not set(locations.get(thread_id, {}).values()) <= streams.keys():
                raise MessageStreamError(f"Thread 删除缺少已登记的流身份: {thread_id}")
            self._set_active_thread_stream(session_id, thread_id, None)
            self._forget_thread_settlement((session_id, thread_id))
            self._thread_replies.discard((session_id, thread_id))
            for stream_id in sorted(streams):
                async with self._lock_for(stream_id):
                    if self._readers.get(stream_id) or self._subscriptions.get(stream_id):
                        raise MessageStreamError(f"Thread 消息流仍有读者: {stream_id}")
                    if streams[stream_id].required_files:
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
            first_seq = next(iter(retained), int(state["snapshot_seq"]) + 1)
            if after_seq < first_seq - 1:
                raise MessageStreamCursorGoneError(
                    turn_stream_id=turn_stream_id, after_seq=after_seq, first_seq=first_seq,
                )
            sequences = range(max(first_seq, after_seq + 1), int(state["snapshot_seq"]) + 1)
            if limit is not None:
                sequences = sequences[:limit]

            def read() -> list[dict[str, Any]]:
                # 旧幂等正文可能超出展示上限，按原截断规则返回独立对象。
                return [json.loads(json.dumps(self._bounded_event(retained[seq]), ensure_ascii=False)) for seq in sequences]

            return await run_sync_shielded(read)

    @staticmethod
    def _raise_if_cursor_ahead(
        state: Mapping[str, Any],
        *,
        turn_stream_id: str,
        after_seq: int,
    ) -> None:
        """游标越过最高水位时立即拒绝，事件页与实时订阅共用同一判定。

        越过最高水位不是「已追平」：当前展示代不含这些序号，重放窗口与后续事件都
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
        """建流前拒绝越过最高水位的游标，不能静默挂起连接。"""
        self._raise_if_cursor_ahead(
            self._cached_state(turn_stream_id),
            turn_stream_id=turn_stream_id,
            after_seq=after_seq,
        )

    async def subscribe(self, turn_stream_id: str, *, after_seq: int | None = None) -> MessageStreamSubscription:
        subscription = MessageStreamSubscription(
            turn_stream_id, self._replay_events[turn_stream_id], self._cached_state(turn_stream_id)["snapshot_seq"], after_seq,
        )
        self._subscriptions.setdefault(turn_stream_id, set()).add(subscription)
        return subscription

    async def unsubscribe(self, subscription: MessageStreamSubscription) -> None:
        subscription.invalidate()
        subscribers = self._subscriptions.get(subscription.turn_stream_id)
        if subscribers is not None:
            subscribers.discard(subscription)
            if not subscribers:
                del self._subscriptions[subscription.turn_stream_id]
                self._prune_terminal_cache(protected_stream_id=None)

    def _set_active_thread_stream(
        self, session_id: str, thread_id: str, stream_id: str | None,
    ) -> None:
        key = (session_id, thread_id)
        active = self._active_thread_streams.get(key)
        selected = _ActiveStream(stream_id, self._epochs[stream_id]) if stream_id is not None else None
        if active == selected:
            return
        if active is not None:
            _active_projections.pop(active.stream_epoch, None)
        if selected is None:
            del self._active_thread_streams[key]
        else:
            if len(_active_projections) < MESSAGE_STREAM_ACTIVE_LIMIT:
                _active_projections[selected.stream_epoch] = selected
            else:
                logger.warning("后端活动展示达到上限，执行与工具登记继续: stream=%s limit=%s",
                               stream_id, MESSAGE_STREAM_ACTIVE_LIMIT)
            self._active_thread_streams[key] = selected
            self._forget_thread_settlement(key)
        if observation := self._thread_observers.get(key):
            if stream_id is not None:
                observation.internal_execution_id = None
            observation.generation += 1
            observation.committed_version = None
            observation.notice_reads.clear()
            for observer in observation.listeners:
                observer.set()

    def publish_history_changed(
        self, session_id: str, thread_id: str, *, internal_execution_id: str | None = None,
        version: TranscriptHistoryVersionDTO | None = None,
    ) -> None:
        key = (session_id, thread_id)
        if observation := self._thread_observers.get(key):
            if observation.prediction is not None:
                self.invalidate_composer_prediction(session_id, thread_id, observation.prediction.event_id)
            if (version is not None and version == observation.committed_version
                    and internal_execution_id == observation.internal_execution_id):
                return
            observation.committed_version = version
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
            # 内部执行没有活动 Turn 流可切换，终态可能已在最后一批 Item 后推进历史。
            observation.committed_version = None
            observation.generation += 1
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
        stream_epoch: str | None = None, history_only: bool = False,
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

        async def next_version() -> TranscriptHistoryVersionDTO | None:
            # 只消费本次通知随附的已提交水位。新订阅、流切换及无回执的变更仍查原历史。
            version = observation.committed_version if changed.is_set() else None
            changed.clear()
            if version is not None and previous_position is not None and (
                version.projection_epoch >= previous_position.projection_epoch
                and version.history_view_revision >= previous_position.history_view_revision
            ):
                return version
            return await observation.read_version(read_history_version)

        async def frame_notices(event: dict[str, Any]) -> TranscriptContextNoticesDTO | None:
            if read_context_notices is None or event["type"] not in {"model.started", "stream.snapshot", "transcript.snapshot_reference"}:
                return None
            # 流帧可领先于 Rollout。不要在登记提交前把尚不可见的标记当作空结果共享。
            writer = self._deliveries.get(event["turn_stream_id"])
            if writer is not None and writer._wait_registration is not None:
                call_id = (event["payload"].get("current_model_call_id") if event["type"] != "model.started"
                           else event.get("model_call_id"))
                if call_id is not None:
                    # 恢复快照仍须补读本轮更早的标记，单次派发回执只适用于自己的实时帧。
                    needs_read = await writer._wait_registration(call_id)
                    if event["type"] == "model.started" and needs_read is False:
                        return None
            return await observation.read_notices(event, read_context_notices)

        try:
            while True:
                active = self._active_thread_streams.get(key)
                current = active.stream_id if active else None
                version = await next_version()
                if version is None or changed.is_set():
                    continue
                position = TranscriptPositionDTO(
                    projection_epoch=version.projection_epoch, history_view_revision=version.history_view_revision,
                    active_turn_stream_id=current, stream_epoch=active.stream_epoch if active else None,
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
                if active is None:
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
                if not active.available:
                    # 长观察已发出响应头，终止本次交付。续订从原准入口收到明确的容量错误。
                    return
                # 旧代的序号不能证明任何前缀。连续观察中新开的流可从打开帧开始。
                replaced = current == turn_stream_id and stream_epoch != active.stream_epoch
                if replaced or current != turn_stream_id:
                    turn_stream_id, stream_epoch, after_seq = current, active.stream_epoch, 0
                replay_budget = 0 if replaced or (initial and after_seq == 0) else MESSAGE_STREAM_TRANSCRIPT_REPLAY_EVENTS
                initial = False
                # 当前流在版本交付后仍有效，重放与溢出快照共用同一读取占用。
                with ExitStack() as read_scope:
                    self._pin_stream(current, read_scope)
                    try:
                        async with aclosing(self.stream_records(
                            session_id=session_id, turn_stream_id=current, after_seq=after_seq,
                            replay_budget=replay_budget, expected_epoch=active.stream_epoch, transcript=True,
                        )) as records:
                            async for event in records:
                                # 在原流的下一帧前交付已提交水位。结算帧仍归这一条流，
                                # 下一轮由外层读取新的活动身份后再登记。
                                while changed.is_set() and self._active_thread_streams.get(key) is active:
                                    version = await next_version()
                                    if version is None or changed.is_set():
                                        continue
                                    position = TranscriptPositionDTO(
                                        **version.model_dump(), active_turn_stream_id=current, stream_epoch=active.stream_epoch,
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
                        if self._epochs.get(current) == active.stream_epoch:
                            raise
                        # 换代时回到原观察入口，先交付新位置和基线。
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
        replay_budget: int | None = None, expected_epoch: str | None = None, transcript: bool = False,
    ) -> AsyncGenerator[dict[str, Any], None]:
        def check_epoch() -> None:
            if expected_epoch is not None and self._epochs.get(turn_stream_id) != expected_epoch:
                raise MessageStreamSubscriptionOverflowError("消息流投影已重建，需要重新定位")

        check_epoch()
        state = self._cached_state(turn_stream_id)
        if state["session_id"] != session_id:
            raise MessageStreamError(f"消息流关联键不匹配: session_id={session_id} turn_stream_id={turn_stream_id}")
        self._raise_if_cursor_ahead(state, turn_stream_id=turn_stream_id, after_seq=after_seq)
        high_water = int(state["snapshot_seq"])
        terminal_at_start = self._is_terminal_snapshot(state)
        del state
        # 从原窗口按游标交付，不为每个慢端复制并持有一整页。初始定位和实时追加共用超窗处理。
        subscription = await self.subscribe(turn_stream_id, after_seq=after_seq)
        try:
            snapshot_needed = replay_budget is not None and high_water - after_seq > replay_budget
            recovering = False
            while True:
                # 客户端可能已收到终态，或只剩终态之后的 interrupt.rejected。
                if snapshot_needed or (terminal_at_start and not subscription.pending):
                    event, terminal = await self._recovery_snapshot(turn_stream_id, transcript=transcript)
                    check_epoch()
                    subscription.advance(int(event["event_seq"]))
                    snapshot_needed = False
                    recovering = True
                else:
                    try:
                        event = await subscription.get()
                    except MessageStreamCursorGoneError as error:
                        if recovering:
                            raise MessageStreamSubscriptionOverflowError(
                                f"订阅连续超过重播窗口: turn_stream_id={turn_stream_id}"
                            ) from error
                        snapshot_needed = True
                        continue
                    check_epoch()
                    recovering = False
                    terminal = self._is_terminal_event(event)
                    if event["event_seq"] <= high_water:
                        event = self._bounded_event(event)
                    event = copy.deepcopy(event)
                yield event
                if terminal:
                    return
                del event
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
        self, turn_stream_id: str, *, transcript: bool,
    ) -> tuple[dict[str, Any], bool]:
        """先登记订阅，再固定恢复位置。大投影不为每个观察者展开正文和编码整帧。"""
        if transcript:
            state = self._cached_state(turn_stream_id)
            if self._cached_stream_size_bytes(state) > self._delivery_room(turn_stream_id):
                return {
                    "type": "transcript.snapshot_reference", "event_seq": state["snapshot_seq"],
                    "turn_stream_id": turn_stream_id, "turn_id": state["turn_id"], "job_id": state.get("job_id"),
                    "execution_id": state.get("execution_id"),
                    "payload": {
                        "stream_epoch": self.stream_epoch(turn_stream_id),
                        "current_model_call_id": state.get("current_model_call_id"),
                    },
                }, self._is_terminal_snapshot(state)
        snapshot_event = await self.snapshot_event(turn_stream_id)
        return snapshot_event, self._is_terminal_snapshot(snapshot_event["payload"])

    @staticmethod
    def _is_terminal_snapshot(snapshot: Mapping[str, Any]) -> bool:
        return str(snapshot.get("stream_status")) in TERMINAL_STREAM_STATUSES
