from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from functools import partial
from pathlib import Path
from typing import Protocol

from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)


class SessionControlOpener(Protocol):
    def __call__(self, session_id: str, *, read_only: bool = False) -> AbstractContextManager[SessionControlStore]: ...


class SessionControlAccess:
    """通过已发布的 Session 定位控制库并绑定提交通知。"""

    def __init__(self, resolve_path: Callable[[str], Path]) -> None:
        self._resolve_path = resolve_path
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

    @contextmanager
    def open(self, session_id: str, read_only: bool = False) -> Iterator[SessionControlStore]:
        """已发布 Session 共用同一控制连接与协作通知。"""
        control_path = self._resolve_path(session_id)
        with closing(SessionControlStore(control_path, read_only=read_only)) as control:
            if not read_only:
                self._controls.add(control)
            try:
                if not read_only and self._collaboration_publication is not None:
                    control.bind_collaboration_publication(self._collaboration_publication, self._collaboration_lock)
                if not read_only and self.register_collaboration_maintenance is not None:
                    control.bind_collaboration_maintenance(partial(self.register_collaboration_maintenance, session_id))
                yield control
            finally:
                self._controls.discard(control)
