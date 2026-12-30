"""rollout storage 的锁、快照与只读值对象。

这些类型不承载业务规则；它们只定义跨 JSONL/SQLite 读写的生命周期与快照
边界，避免 RolloutStorage facade 继续膨胀。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import stat
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol, Self, TypeVar
from weakref import WeakValueDictionary

import portalocker

from app.core.failures import report_failure
from app.core.filesystem import native_io_path
from app.core.sqlite_state import sqlite_file_uri, validate_sqlite_path_budget
from app.domain.itemized.identity.item_projection import ToolExecutionEvidence
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage import (
    schema as storage_version,
)
from app.services.infrastructure.rollout_context.storage.guards import (
    pop_jsonl_guard,
    truncate_uncommitted_tail,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.catalog.item_recovery import (
        ItemReadGap,
    )


@dataclass(frozen=True, slots=True)
class RequestMessageGroup:
    """本次请求复用的已提交 canonical group 与权威 execution 归属。"""

    message_id: str
    turn_id: str | None
    execution_id: str
    items: tuple[CanonicalItemRecord, ...]


class MessageCodec(Protocol):
    """checkpoint 组装层注入的消息适配端口。

    canonical_items 只接受 locator 读出的完整已存消息组，仅复用 item_id/
    message_group_id；正文与 typed 元数据重新解析并完整比较，空序列分配新身份。
    """

    def message_id(self, message: object, index: int) -> str: ...

    def turn_id(self, message: object, current: str | None, message_id: str) -> str: ...

    def to_dict(self, message: object) -> dict[str, object]: ...

    def is_internal(self, message: object) -> bool: ...

    def message_role(self, message: object) -> str: ...

    def tool_call_ids(self, message: object) -> tuple[str | None, ...]: ...

    def model_call_id(self, message: object) -> str | None: ...

    def tool_message_model_call_resolver(
        self, messages: Sequence[object],
    ) -> Callable[[int], str | None]: ...

    def items_for_message(
        self,
        message: object,
        *,
        item_sequence: int,
        message_id: str,
        turn_id: str | None,
        execution_id: str | None = None,
        timestamp: str,
        model_call_id: str | None = None,
        canonical_items: Sequence[CanonicalItemRecord] = (),
    ) -> tuple[CanonicalItemRecord, ...]: ...

    def project_message(
        self, items: Sequence[CanonicalItemRecord],
    ) -> dict[str, object]: ...

    def visible_text(self, message: Mapping[str, object]) -> str: ...

    def reasoning_rows(self, items: Sequence[CanonicalItemRecord]) -> list[dict[str, object]]: ...

    def from_dict(self, value: object) -> object: ...

_ROLLOUT_FILE_LOCK_TIMEOUT_SECONDS = 10.0
_ROLLOUT_FILE_LOCK_POLL_INTERVAL_SECONDS = 0.05


@dataclass(frozen=True, slots=True)
class RolloutManifest:
    """从 SQLite 快照生成的内存状态，不是磁盘 manifest 文件。"""

    rollout_id: str
    checkpoint_ns: str
    active_branch_id: str
    committed_sequence: int
    latest_checkpoint_id: str | None
    projection_epoch: int
    rollout_format_version: int = storage_version.ROLLOUT_FORMAT_VERSION
    history_view_revision: int = 0
    source_overlay_epoch: int = 0


@dataclass(frozen=True, slots=True)
class RolloutViewPrefix:
    """由冻结 view 成员身份和位置限定的有序前缀。"""

    view_id: str
    item_id: str
    logical_ordinal: int
    block_ordinal: int
    anchor_mode: str
    retained_notice_ids: tuple[str, ...]

    @property
    def last_included_ordinal(self) -> int:
        return self.logical_ordinal - (self.anchor_mode == "before")


@dataclass(frozen=True, slots=True)
class RolloutTurnAnchor:
    """完整 Turn 锚点；来源 checkpoint 与截断前的框架状态 header 分别定位。"""

    turn_id: str
    view_id: str
    checkpoint_id: str
    state_header_checkpoint_id: str
    branch_id: str
    logical_turn_ordinal: int
    first_message_sequence: int
    user_message_sequence: int
    last_message_sequence: int
    final_message_sequence: int | None
    prefix: RolloutViewPrefix
    active_view_id: str
    history_view_revision: int


@dataclass(frozen=True, slots=True)
class RolloutReplayTarget:
    """公开 Replay 使用同一 SQLite 快照的定位、校验和回执数据。"""

    message_sequence: int
    message_ordinal: int
    anchor: RolloutTurnAnchor
    message_version: str
    is_latest_user: bool
    has_assistant_reply: bool


@dataclass(frozen=True, slots=True)
class ContextTurnItemWindow:
    """同一 view 的 Turn ordinal window 对应的 canonical membership bounds。"""

    view_id: str
    first_logical_turn_ordinal: int
    last_logical_turn_ordinal: int
    view_exists: bool
    first_turn_exists: bool
    last_turn_exists: bool
    lower_logical_item_ordinal: int | None
    upper_logical_item_ordinal: int | None


@dataclass(frozen=True, slots=True)
class HistorySnapshotBounds:
    """同一读快照中的 history revision 与两条分页 lane 共用坐标上界。"""

    view_id: str
    history_view_revision: int
    upper_turn_ordinal: int | None
    upper_logical_item_ordinal: int | None


@dataclass(frozen=True, slots=True)
class InternalExecutionHistoryEntry:
    """一个有显式 display-only membership 的 internal execution item。"""

    execution_id: str
    job_id: str
    session_id: str
    thread_id: str
    outcome: str
    logical_item_ordinal: int
    elapsed_ms: int
    created_at: str
    updated_at: str
    item: CanonicalItemRecord | None
    gap: ItemReadGap | None = None
    failure: dict[str, object] | None = None
    activity: dict[str, object] | None = None
    coordinates: dict[str, object] | None = None
    terminal_commit_id: int | None = None
    tool_execution: ToolExecutionEvidence | None = None
    tool_outcome: str | None = None
    tool_ui: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class InternalExecutionHistoryPage:
    """同一 snapshot 内的有界 internal execution item page。"""

    entries: tuple[InternalExecutionHistoryEntry, ...]
    has_more: bool


class RolloutNotMaterializedError(KeyError):
    """真实 owner 尚未执行首次 durable 写入，磁盘上没有 rollout。"""


logger = logging.getLogger(__name__)
_StorageError = TypeVar("_StorageError", bound=BaseException)


def _storage_failure(
    path: Path, failure: _StorageError, stage: str, error: BaseException | None = None,
    *, artifact: str,
) -> _StorageError:
    """公开原故障事实，原生位置和日志次错由同一个异常链保留。"""
    reason = failure.strerror if isinstance(failure, OSError) and failure.strerror is not None else str(failure)
    detail = f"{reason}: artifact={artifact} stage={stage}"
    if error is not None:
        detail += f" error_type={type(error).__name__}"
        for name in ("errno", "winerror"):
            value = getattr(error, name, None)
            if value is not None:
                detail += f" {name}={value}"
    diagnostic_error = error if error is not None else failure
    diagnostic_error.add_note(f"原生存储位置: {path}")
    detail = report_failure(
        diagnostic_error, detail=detail, diagnostic_logger=logger,
        extra={"storage_path": str(path)},
    )
    if isinstance(failure, OSError) and failure.strerror is not None:
        failure.strerror = detail
        failure.args = (failure.errno, detail)
    else:
        failure.args = (detail,)
    return failure


@contextmanager
def _storage_io(path: Path, reason: str, stage: str, *, artifact: str) -> Iterator[None]:
    """只在原生调用边界投影错误；原异常与位置保留在日志和 cause。"""
    try:
        yield
    except OSError as error:
        winerror = getattr(error, "winerror", None)
        if winerror is not None:
            failure = type(error)(error.errno, reason, None, winerror)
        else:
            failure = type(error)(error.errno, reason)
        raise _storage_failure(path, failure, stage, error, artifact=artifact) from error
    except portalocker.LockException as error:
        raise _storage_failure(path, type(error)(reason), stage, error, artifact=artifact) from error


_RolloutLockOwner = tuple[int, asyncio.Task[object] | None]


def _rollout_lock_owner() -> _RolloutLockOwner:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return threading.get_ident(), task


@dataclass(slots=True)
class _RolloutLockHold:
    owner: _RolloutLockOwner
    exclusive: bool
    depth: int = 1
    handle: BinaryIO | None = None
    append_execution: ExecutionConnections | None = None


@dataclass(eq=False, slots=True)
class _RolloutLockWaiter:
    owner: _RolloutLockOwner
    exclusive: bool
    loop: asyncio.AbstractEventLoop | None = None
    ready: asyncio.Event | None = None
    execution: ExecutionConnections | None = None


class _RolloutPathLock:
    """规范路径的唯一 FIFO；同步线程与 asyncio Task 共用准入和持锁状态。"""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._queue: deque[_RolloutLockWaiter] = deque()
        self._holders: dict[_RolloutLockOwner, _RolloutLockHold] = {}
        self._migration_started: float | None = None
        self._migration_seconds = 0.0

    def _reenter(
        self, owner: _RolloutLockOwner, *, path: Path, exclusive: bool,
    ) -> _RolloutLockHold | None:
        held = self._holders.get(owner)
        if held is not None:
            if exclusive and not held.exclusive:
                raise _storage_failure(path, RuntimeError("rollout 共享锁不能升级为独占锁"), "reentry", artifact="rollout_lock")
            held.depth += 1
        return held

    def _admit(self, ticket: _RolloutLockWaiter) -> _RolloutLockHold | None:
        if self._queue[0] is not ticket:
            return None
        held = _RolloutLockHold(ticket.owner, ticket.exclusive)
        if self._holders:
            if ticket.exclusive:
                return None
            writer = next((h for h in self._holders.values() if h.exclusive), None)
            if writer is not None:
                # 同一执行可在只追加事务中取独立 WAL 快照。借用原跨进程锁直至最后一份快照关闭。
                if ticket.execution is None or writer.append_execution is not ticket.execution or not writer.depth:
                    return None
                held.handle = writer.handle
                held.append_execution = ticket.execution
            elif os.name == "nt" or any(h.append_execution is not None for h in self._holders.values()):
                # 原写入方先退出时，读者仍持有独占文件句柄，后续准入继续在本地排队。
                return None
        self._queue.popleft()
        self._holders[ticket.owner] = held
        return held

    def share_append(self, held: _RolloutLockHold, execution: ExecutionConnections) -> None:
        with self._condition:
            if held.depth == 1:
                held.append_execution = execution
                self._notify()

    def _notify(self) -> None:
        self._condition.notify_all()
        if self._queue:
            ticket = self._queue[0]
            # FIFO 只允许队首通过，异步通知只需唤醒它。
            if ticket.loop is not None and ticket.ready is not None:
                ticket.loop.call_soon_threadsafe(ticket.ready.set)

    def _discard(self, ticket: _RolloutLockWaiter) -> None:
        if ticket in self._queue:
            self._queue.remove(ticket)
        self._notify()

    @contextmanager
    def migration(self) -> Iterator[None]:
        # 仅暂停同路径进程内等待的计时；跨进程锁仍使用原有超时。
        with self._condition:
            started = self._migration_started = time.monotonic()
        try:
            yield
        finally:
            with self._condition:
                self._migration_seconds += time.monotonic() - started
                self._migration_started = None
                self._notify()

    def _wait_clock(self) -> float:
        now = self._migration_started if self._migration_started is not None else time.monotonic()
        return now - self._migration_seconds

    def _remaining(self, *, path: Path, exclusive: bool, deadline: float, timeout: float) -> float:
        remaining = deadline - self._wait_clock()
        if remaining <= 0:
            label = "进程内写锁" if exclusive else "文件锁"
            raise _storage_failure(path, TimeoutError(f"rollout {label}获取超时 timeout_seconds={timeout:g}"), "local_admission", artifact="rollout_lock")
        return remaining

    def _blocks_event_loop(self, ticket: _RolloutLockWaiter) -> bool:
        if ticket.owner[1] is None:
            return False
        thread_id = ticket.owner[0]
        if any(owner[0] == thread_id for owner in self._holders):
            return True
        for earlier in self._queue:
            if earlier is ticket:
                break
            if earlier.owner[0] == thread_id:
                return True
        return False

    def acquire(
        self, *, owner: _RolloutLockOwner, path: Path, exclusive: bool,
        timeout: float, execution: ExecutionConnections | None = None,
    ) -> tuple[_RolloutLockHold, float]:
        with self._condition:
            held = self._reenter(owner, path=path, exclusive=exclusive)
            if held is not None:
                return held, timeout
            deadline = self._wait_clock() + timeout
            ticket = _RolloutLockWaiter(owner, exclusive, execution=execution)
            self._queue.append(ticket)
            try:
                while True:
                    remaining = self._remaining(
                        path=path, exclusive=exclusive, deadline=deadline, timeout=timeout,
                    )
                    held = self._admit(ticket)
                    if held is not None:
                        return held, remaining
                    if self._blocks_event_loop(ticket):
                        raise _storage_failure(path, RuntimeError("rollout 同步锁等待会阻塞持锁 Task 的事件循环；请使用 acquire_async"), "local_admission", artifact="rollout_lock")
                    self._condition.wait(remaining if self._migration_started is None else None)
            finally:
                self._discard(ticket)

    async def acquire_async(
        self, *, owner: _RolloutLockOwner, path: Path, exclusive: bool,
        timeout: float,
    ) -> tuple[_RolloutLockHold, float]:
        ready = asyncio.Event()
        ticket = _RolloutLockWaiter(owner, exclusive, asyncio.get_running_loop(), ready)
        with self._condition:
            held = self._reenter(owner, path=path, exclusive=exclusive)
            if held is not None:
                return held, timeout
            deadline = self._wait_clock() + timeout
            self._queue.append(ticket)
        try:
            while True:
                with self._condition:
                    remaining = self._remaining(
                        path=path, exclusive=exclusive, deadline=deadline, timeout=timeout,
                    )
                    held = self._admit(ticket)
                    if held is not None:
                        return held, remaining
                    ready.clear()
                    wait_seconds = remaining if self._migration_started is None else None
                try:
                    async with asyncio.timeout(wait_seconds):
                        await ready.wait()
                except TimeoutError:
                    # 若等待时开始了迁移，下一次用暂停后的时钟重新核算。
                    pass
        finally:
            with self._condition:
                self._discard(ticket)

    def release(self, held: _RolloutLockHold) -> None:
        with self._condition:
            held.depth -= 1
            if held.depth:
                return
            if held.append_execution is not None and any(
                other is not held and other.handle is held.handle for other in self._holders.values()
            ):
                del self._holders[held.owner]
                self._notify()
                return
        handle = held.handle
        try:
            if handle is not None:
                portalocker.unlock(handle.fileno())
        finally:
            try:
                if handle is not None:
                    handle.close()
            finally:
                held.handle = None
                with self._condition:
                    del self._holders[held.owner]
                    self._notify()


_rollout_path_locks: WeakValueDictionary[Path, _RolloutPathLock] = WeakValueDictionary()
_rollout_path_locks_guard = threading.Lock()


def _rollout_path_lock(path: Path) -> _RolloutPathLock:
    with _rollout_path_locks_guard:
        admission = _rollout_path_locks.get(path)
        if admission is None:
            admission = _RolloutPathLock()
            _rollout_path_locks[path] = admission
        return admission


class _RolloutFileLock:
    """规范路径上的公平读写准入，加原有跨进程文件锁。"""

    def __init__(
        self,
        path: Path,
        *,
        exclusive: bool,
        timeout_seconds: float = _ROLLOUT_FILE_LOCK_TIMEOUT_SECONDS,
        writer: _RolloutOperationLock | None = None,
    ) -> None:
        if isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
            raise ValueError("rollout 文件锁 timeout_seconds 必须大于 0")
        with _storage_io(path, "rollout 文件锁 I/O 失败", "resolve", artifact="rollout_lock"):
            try:
                # 已核对读锁是普通文件。与本 Thread 写锁的规范路径完全相同时，
                # 读写共用同一锁名，句柄和本次准入仍独立取得。别名路径仍由系统解析。
                resolved = writer._path if writer is not None and writer._path == path else path.resolve()
            except RuntimeError as error:
                # Python 3.12 的符号链接环以 RuntimeError 报错，仍属于原生解析失败。
                raise _storage_failure(path, RuntimeError("rollout 文件锁路径解析失败"), "resolve", error, artifact="rollout_lock") from error
            self._path = Path(os.path.normcase(resolved))
        self._exclusive = exclusive
        self._timeout_seconds = timeout_seconds
        self._admission: _RolloutPathLock | None = None
        self._held: _RolloutLockHold | None = None
        self._depth = 0

    def acquire(self, *, execution: ExecutionConnections | None = None) -> None:
        admission = _rollout_path_lock(self._path)
        held, remaining = admission.acquire(
            owner=_rollout_lock_owner(), path=self._path, exclusive=self._exclusive,
            timeout=self._timeout_seconds, execution=execution,
        )
        try:
            self._bind_hold(admission, held)
            if held.handle is None:
                held.handle = self._acquire_handle(time.monotonic() + remaining)
        except BaseException:
            self._release_unfinished(admission, held)
            raise
        self._depth += 1

    async def acquire_async(self) -> None:
        admission = _rollout_path_lock(self._path)
        held, remaining = await admission.acquire_async(
            owner=_rollout_lock_owner(), path=self._path, exclusive=self._exclusive,
            timeout=self._timeout_seconds,
        )
        try:
            self._bind_hold(admission, held)
            if held.handle is None:
                held.handle = await self._acquire_handle_async(time.monotonic() + remaining)
        except BaseException:
            self._release_unfinished(admission, held)
            raise
        self._depth += 1

    def _bind_hold(self, admission: _RolloutPathLock, held: _RolloutLockHold) -> None:
        if self._held is not None and self._held is not held:
            raise _storage_failure(self._path, RuntimeError("同一 rollout 共享锁对象不能被并发复用"), "bind", artifact="rollout_lock")
        self._admission, self._held = admission, held

    def _release_unfinished(self, admission: _RolloutPathLock, held: _RolloutLockHold) -> None:
        if self._depth == 0 and self._held is held:
            self._admission, self._held = None, None
        with _storage_io(self._path, "rollout 文件锁 I/O 失败", "release", artifact="rollout_lock"):
            admission.release(held)

    def _open_handle(self) -> BinaryIO:
        with _storage_io(self._path, "rollout 文件锁 I/O 失败", "open", artifact="rollout_lock"):
            if self._exclusive:
                self._path.parent.mkdir(parents=True, exist_ok=True)
            handle = self._path.open("a+b" if self._exclusive else "rb")
        try:
            if os.name == "nt":
                # msvcrt 独占锁需要可锁定的首字节；portalocker 为共享锁使用 Win32 LockFileEx。
                handle.seek(0, os.SEEK_END)
                if self._exclusive and handle.tell() == 0:
                    handle.write(b" ")
                    handle.flush()
                handle.seek(0)
            return handle
        except OSError as error:
            with _storage_io(self._path, "rollout 文件锁 I/O 失败", "close", artifact="rollout_lock"):
                handle.close()
            raise _storage_failure(self._path, RuntimeError("rollout 文件锁获取失败"), "initialize", error, artifact="rollout_lock") from error
        except BaseException:
            with _storage_io(self._path, "rollout 文件锁 I/O 失败", "close", artifact="rollout_lock"):
                handle.close()
            raise

    def _file_lock_delay(self, handle: BinaryIO, deadline: float) -> float | None:
        if time.monotonic() >= deadline:
            raise _storage_failure(self._path, TimeoutError(f"rollout 文件锁获取超时 timeout_seconds={self._timeout_seconds:g}"), "file_acquisition", artifact="rollout_lock")
        with _storage_io(self._path, "rollout 文件锁 I/O 失败", "file_acquisition", artifact="rollout_lock"):
            mode = portalocker.LOCK_EX if self._exclusive else portalocker.LOCK_SH
            try:
                portalocker.lock(
                    handle.fileno(), mode | portalocker.LOCK_NB
                )
            except portalocker.AlreadyLocked:
                return min(
                    _ROLLOUT_FILE_LOCK_POLL_INTERVAL_SECONDS,
                    max(0, deadline - time.monotonic()),
                )
            except portalocker.LockException as error:
                raise _storage_failure(self._path, RuntimeError("rollout 文件锁获取失败"), "file_acquisition", error, artifact="rollout_lock") from error
        return None

    def _acquire_handle(self, deadline: float) -> BinaryIO:
        handle = self._open_handle()
        try:
            while (delay := self._file_lock_delay(handle, deadline)) is not None:
                time.sleep(delay)
            return handle
        except BaseException:
            with _storage_io(self._path, "rollout 文件锁 I/O 失败", "close", artifact="rollout_lock"):
                handle.close()
            raise

    async def _acquire_handle_async(self, deadline: float) -> BinaryIO:
        handle = self._open_handle()
        try:
            while (delay := self._file_lock_delay(handle, deadline)) is not None:
                await asyncio.sleep(delay)
            return handle
        except BaseException:
            with _storage_io(self._path, "rollout 文件锁 I/O 失败", "close", artifact="rollout_lock"):
                handle.close()
            raise

    def release(self) -> None:
        admission, held = self._admission, self._held
        if admission is None or held is None:
            return
        self._depth -= 1
        if not self._depth:
            self._admission, self._held = None, None
        with _storage_io(self._path, "rollout 文件锁 I/O 失败", "release", artifact="rollout_lock"):
            admission.release(held)

    async def __aenter__(self) -> Self:
        await self.acquire_async()
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._held is None or self._held.owner != _rollout_lock_owner():
            raise RuntimeError("不能释放其他执行流持有的 rollout 文件锁")
        self.release()


class _RolloutOperationLock(_RolloutFileLock):
    """同一进程可重入、跨进程独占的 rollout 写入锁。"""

    def __init__(
        self,
        path: Path,
        *,
        timeout_seconds: float = _ROLLOUT_FILE_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(path, exclusive=True, timeout_seconds=timeout_seconds)

    def share_append(self, execution: ExecutionConnections) -> None:
        assert self._admission is not None and self._held is not None
        self._admission.share_append(self._held, execution)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        if self._held is None or self._held.owner != _rollout_lock_owner():
            raise RuntimeError("不能释放其他执行流持有的 rollout 写锁")
        self.release()

    @contextmanager
    def migration(self) -> Iterator[None]:
        with self:
            assert self._admission is not None
            with self._admission.migration():
                yield


class IdleConnections:
    """只转交空闲句柄。执行身份、选集、游标和读事务不跨执行。"""

    def __init__(self) -> None:
        self._idle: dict[bool, _RolloutSQLiteConnection] = {}
        self._observer: _RolloutSQLiteConnection | None = None
        self._lock = threading.Lock()
        self._closed = False

    def take(self, read_only: bool, identity: tuple[Path, int, int]) -> _RolloutSQLiteConnection | None:
        with self._lock:
            connection = self._idle.pop(read_only, None)
            if read_only and self._observer is not None:
                self._idle[True], self._observer = self._observer, None
        if connection is not None and connection.identity != identity:
            connection.close()
            return None
        return connection

    def put(self, connection: _RolloutSQLiteConnection) -> None:
        with self._lock:
            if not self._closed and connection.read_only not in self._idle:
                self._idle[connection.read_only] = connection
                return
            if not self._closed and connection.read_only and self._observer is None and connection.execution is None:
                self._observer = connection
                return
        connection.close()

    def close(self, resident: IdleConnections | None = None) -> None:
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, {}
            observer, self._observer = self._observer, None
        # 无驻留使用者时先关读连接，让最后一个写连接结清 WAL。
        with ExitStack() as cleanup:
            for key in (False, True):
                if (connection := idle.get(key)) is not None:
                    if resident is None:
                        cleanup.callback(connection.close)
                    else:
                        connection.execution = None
                        connection.checkpoint_cursor = None
                        connection.idle = resident
                        cleanup.callback(resident.put, connection)
            if observer is not None:
                cleanup.callback(observer.close)


@dataclass(frozen=True, slots=True)
class CommittedInput:
    """同一执行的输入检查点提交证明，离开执行窗口即释放。"""

    manifest: RolloutManifest
    execution_id: str
    assembly_id: str
    messages_view: str
    history_view: str
    sequence: int


class ExecutionConnections(IdleConnections):
    def __init__(self, session_id: str, thread_id: str, resident: IdleConnections | None = None) -> None:
        super().__init__()
        self.owner = session_id, thread_id
        self.resident = resident
        self.input_checkpoint: CommittedInput | None = None
        self.committed_activation = None
        self.selection_layout = None
        self.completed_assembly_id: str | None = None


@dataclass(frozen=True, slots=True)
class ViewTail:
    """已核验的冻结视图末端。只在同一写入窗口内沿精确父链使用。"""

    view_id: str
    turn_id: str | None
    next_logical: int
    next_context: int
    head_sequence: int
    # messages 可能只采用当前 Turn 的部分消息。视图头仍指向最后一个完整 Turn。
    incomplete_turn_id: str | None = None


@dataclass(slots=True)
class CheckpointCursor:
    """由同一执行复用的写连接推进。stream 只保留尚未被图接纳的增量坐标。"""

    history: ViewTail | None = None
    messages: ViewTail | None = None
    stream: tuple[tuple[str, int | None], ...] = ()


def _path_status(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


class _RolloutSQLiteConnection(sqlite3.Connection):
    """让 ``with connection`` 同时负责事务和连接生命周期。"""

    execution: ExecutionConnections | None = None
    idle: IdleConnections | None = None
    checkpoint_cursor: CheckpointCursor | None = None
    sessions_root: Path | None = None
    identity: tuple[Path, int, int]
    read_only: bool

    @classmethod
    def open(
        cls, index_path: Path, *, read_only: bool, frozen_source: bool,
        execution: ExecutionConnections | None = None, resident: IdleConnections | None = None,
    ) -> Self:
        """打开唯一 rollout 连接，文件形态与 SQLite 初始化由连接类型持有。"""
        # 读事务结束即可交给同一代 runtime 的历史查询。写入游标只随执行持有。
        pool = resident if read_only and resident is not None else execution
        rollout_root = native_io_path(index_path.parent)
        physical_index = native_io_path(index_path)
        with _storage_io(index_path, "rollout index 路径校验失败", "path_validation", artifact="rollout_index"):
            root = _path_status(rollout_root)
            if root is not None and stat.S_ISLNK(root.st_mode):
                raise _storage_failure(rollout_root, RuntimeError("rollout 目录不能是符号链接"), "path_validation", artifact="rollout_index")
            if root is not None and not stat.S_ISDIR(root.st_mode):
                raise _storage_failure(rollout_root, RuntimeError("rollout 路径必须是普通目录"), "path_validation", artifact="rollout_index")
            index = _path_status(physical_index)
            if read_only and index is None:
                raise RuntimeError(f"recovery_required: rollout 权威索引缺失；禁止读取时重建: {index_path}")
            if index is not None and stat.S_ISLNK(index.st_mode):
                raise _storage_failure(index_path, RuntimeError("rollout index.sqlite 不能是符号链接"), "path_validation", artifact="rollout_index")
            if index is not None and not stat.S_ISREG(index.st_mode):
                raise _storage_failure(index_path, RuntimeError("rollout index.sqlite 必须是普通文件"), "path_validation", artifact="rollout_index")
            identity = None
            if (execution is not None or resident is not None) and not frozen_source and index is not None and index.st_ino:
                identity = index_path, index.st_dev, index.st_ino
                if pool is execution and execution is not None and (idle := execution.take(read_only, identity)) is not None:
                    return idle
                if resident is not None and (idle := resident.take(read_only, identity)) is not None:
                    idle.execution = execution
                    idle.idle = pool
                    if not read_only and execution is not None:
                        idle.checkpoint_cursor = CheckpointCursor()
                    return idle
        validate_sqlite_path_budget(index_path)
        # 不能裸 open/read/close 数据库文件：POSIX close 会释放同进程
        # 其它 SQLite 连接的文件锁。格式校验由下方 SQLite schema 查询完成。
        # 在线只读连接仍读已提交 WAL；仅冻结快照使用 immutable。
        parameters = "?mode=ro" + ("&immutable=1" if frozen_source else "") if read_only else ""
        connection = sqlite3.connect(
            sqlite_file_uri(index_path) + parameters,
            uri=True,
            timeout=30,
            check_same_thread=False,
            factory=cls,
            # 驻留连接交替使用队列、检查点和上下文选集语句，避免每轮重新编译旧 SQL。
            cached_statements=512 if identity is not None else 128,
        )
        try:
            # 先做只读 schema 探测，避免对损坏的 index.sqlite 直接执行
            # journal_mode=WAL；SQLite 可能因此创建一个看似可用的空数据库。
            connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            if read_only:
                connection.execute("PRAGMA query_only = ON")
            else:
                if connection.execute("PRAGMA page_count").fetchone()[0] == 0:
                    storage_version.configure_rollout_pages(connection)
                connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA foreign_keys = ON")
            if identity is not None:
                connection.execution = execution
                connection.idle = pool
                if not read_only and execution is not None:
                    connection.checkpoint_cursor = CheckpointCursor()
                connection.identity = identity
                connection.read_only = read_only
        except BaseException:
            connection.close()
            raise
        return connection

    def release(self) -> None:
        # Fork 可能为私有输出打开 TEMP 与 ATTACH，这些连接随操作关闭。
        if self.idle is None:
            self.close()
            return
        try:
            reusable = not self.in_transaction and (
                not self.read_only or self.execute("PRAGMA query_only").fetchone() == (1,)
            )
        except BaseException:
            self.close()
            raise
        if reusable:
            if self.read_only and self.idle is not self.execution:
                self.execution = None
            self.idle.put(self)
        else:
            self.close()

    def __exit__(self, *args: object) -> bool | None:
        error = args[0] if args else None
        had_transaction = self.in_transaction
        guard = pop_jsonl_guard(self)
        settled = False
        try:
            result = super().__exit__(*args)
            settled = True
        finally:
            try:
                if error is not None and guard is not None and not guard.commit_attempted and had_transaction:
                    truncate_uncommitted_tail(guard)
            finally:
                if error is not None or not settled:
                    self.close()
        if error is None:
            self.release()
        return result


@dataclass(slots=True)
class RolloutReadSnapshot:
    session_id: str
    thread_id: str
    checkpoint_ns: str
    manifest: RolloutManifest
    _connection: _RolloutSQLiteConnection
    file_lock: _RolloutFileLock
    # 本次快照建立时已由 catalog 解析的物理节点；关闭后不得借用于 detail 读取。
    thread_node: Path
    sessions_root: Path
    frozen_copy: bool = False
    _closed: bool = False
    activation_schema_verified: bool = field(default=False, init=False, repr=False)

    @property
    def connection(self) -> _RolloutSQLiteConnection:
        if self._closed:
            raise RuntimeError("rollout read snapshot 已关闭")
        return self._connection

    @property
    def jsonl_path(self) -> Path:
        return self.thread_node / "rollout" / "rollout.jsonl"

    @property
    def rollout_id(self) -> str:
        return self.manifest.rollout_id

    @property
    def projection_epoch(self) -> int:
        return self.manifest.projection_epoch

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # 逆序释放；任一步失败仍执行其余释放，并保留完整异常链。
        with ExitStack() as cleanup:
            cleanup.callback(self.file_lock.release)
            try:
                self._connection.rollback()
            except BaseException:
                self._connection.close()
                raise
            self._connection.release()

    def __enter__(self) -> Self:
        if self._closed:
            raise RuntimeError("rollout read snapshot 已关闭")
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class RolloutCheckpointIndex:
    checkpoint_id: str
    checkpoint_ns: str
    commit_sequence: int
    message_sequence: int
    message_count: int
    parent_checkpoint_id: str | None
    view_id: str
    branch_id: str
    checkpoint_version: int
    checkpoint_timestamp: str
    checkpoint_json: str
    metadata_json: str
    versions_seen_type: str
    versions_seen_blob: bytes
    pending_sends_type: str
    pending_sends_blob: bytes


@dataclass(frozen=True, slots=True)
class RolloutPruningCandidate:
    """SQLite 中待逻辑裁剪的不可见 context view。"""

    checkpoint_id: str
    view_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class RolloutPruningPlan:
    rollout_id: str
    committed_sequence: int
    candidates: tuple[RolloutPruningCandidate, ...]
