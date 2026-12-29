from __future__ import annotations

import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import (
    AbstractContextManager,
    ExitStack,
    asynccontextmanager,
    closing,
    contextmanager,
)
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import Protocol

from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)
from app.core.shielded_cleanup import run_sync_shielded


class _ExecutionControls:
    """一个空闲写连接。执行准备与订阅可各借一个读连接，归还时不保留读事务。"""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self._lock = threading.Lock()
        self._closed = False
        self._idle: dict[bool, list[tuple[Path, int, int, SessionControlStore]]] = {True: [], False: []}

    @contextmanager
    def borrow(self, path: Path, read_only: bool) -> Iterator[SessionControlStore]:
        info = path.stat()
        identity = path, info.st_dev, info.st_ino
        with self._lock:
            pool = self._idle[read_only]
            idle = pool.pop(0) if pool else None
        if idle is not None and idle[:3] != identity:
            idle[3].close()
            idle = None
        control = idle[3] if idle else SessionControlStore(path, read_only=read_only)
        try:
            if idle:
                control.require_supported_schema()
            yield control
        except BaseException:
            control.close()
            raise
        with self._lock:
            if info.st_ino and not self._closed and len(pool) < (2 if read_only else 1) and not control.connection.in_transaction:
                pool.append((*identity, control))
                return
        control.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            idle = [entry for pool in self._idle.values() for entry in pool]
            for pool in self._idle.values():
                pool.clear()
        with ExitStack() as cleanup:
            for _, _, _, control in idle:
                cleanup.callback(control.close)


class SessionControlOpener(Protocol):
    def __call__(self, session_id: str, *, read_only: bool = False) -> AbstractContextManager[SessionControlStore]: ...


class SessionControlAccess:
    """通过已发布的 Session 定位控制库并绑定提交通知。"""

    def __init__(self, resolve_path: Callable[[str], Path]) -> None:
        self._resolve_path = resolve_path
        self._execution: ContextVar[_ExecutionControls | None] = ContextVar("execution_controls", default=None)
        self._resident: dict[str, tuple[_ExecutionControls, int]] = {}
        self._controls: set[SessionControlStore] = set()
        self._collaboration_publication: Callable[[CollaborationFanoutRecord], None] | None = None
        self._collaboration_lock = None
        self.register_collaboration_maintenance: Callable[[str], None] | None = None

    def bind_collaboration_publication(
        self, callback: Callable[[CollaborationFanoutRecord], None] | None, publication_lock,
    ) -> None:
        self._collaboration_publication = callback
        self._collaboration_lock = publication_lock
        for control in self._controls:
            control.bind_collaboration_publication(callback, publication_lock)

    def bind_runtime(self, session_id: str) -> None:
        # 与 Thread runtime 的取得和释放在同一事件循环串行。兄弟 Thread 共用控制库。
        previous = self._resident.get(session_id)
        self._resident[session_id] = (previous[0], previous[1] + 1) if previous else (_ExecutionControls(session_id), 1)

    async def release_runtime(self, session_id: str) -> None:
        controls, count = self._resident.pop(session_id)
        if count > 1:
            self._resident[session_id] = controls, count - 1
        else:
            await run_sync_shielded(controls.close)

    @asynccontextmanager
    async def execution_connections(self, session_id: str) -> AsyncIterator[None]:
        resident = self._resident.get(session_id)
        controls = resident[0] if resident else _ExecutionControls(session_id)
        token = self._execution.set(controls)
        try:
            yield
        finally:
            self._execution.reset(token)
            if resident is None:
                await run_sync_shielded(controls.close)

    def borrow(self, session_id: str, path: Path, *, read_only: bool) -> AbstractContextManager[SessionControlStore]:
        execution = self._execution.get()
        if execution is not None and execution.session_id == session_id:
            return execution.borrow(path, read_only)
        if read_only and (resident := self._resident.get(session_id)):
            return resident[0].borrow(path, True)
        return closing(SessionControlStore(path, read_only=read_only))

    @contextmanager
    def open(self, session_id: str, read_only: bool = False) -> Iterator[SessionControlStore]:
        """已发布 Session 共用同一控制连接与协作通知。"""
        control_path = self._resolve_path(session_id)
        with self.borrow(session_id, control_path, read_only=read_only) as control:
            if not read_only:
                self._controls.add(control)
            try:
                if not read_only and self._collaboration_lock is not None:
                    control.bind_collaboration_publication(self._collaboration_publication, self._collaboration_lock)
                if not read_only:
                    register = self.register_collaboration_maintenance
                    control.bind_collaboration_maintenance(partial(register, session_id) if register else None)
                yield control
            finally:
                self._controls.discard(control)
