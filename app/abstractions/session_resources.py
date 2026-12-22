from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from app.domain.session_stop import ResourceStopAction
from app.schemas.internal_v2.session_resource import (
    SessionResourceAction,
    SessionResourceControlResultDTO,
    SessionResourceDTO,
    SessionResourceKind,
)


@runtime_checkable
class SessionResourceProviderProtocol(Protocol):
    """一种会话后台资源的显式生命周期提供者。"""

    kind: SessionResourceKind

    def changes(self, session_id: str) -> AsyncIterator[frozenset[str] | None]: ...

    async def get_resource(self, session_id: str, resource_id: str) -> SessionResourceDTO: ...

    async def list_resources(
        self,
        session_id: str,
        *,
        include_history: bool = True,
        resource_ids: frozenset[str] | None = None,
    ) -> list[SessionResourceDTO]: ...

    async def control(
        self,
        *,
        session_id: str,
        resource_id: str,
        action: SessionResourceAction,
        operation_id: str,
    ) -> SessionResourceControlResultDTO: ...

    async def cleanup_session(
        self, session_id: str, *, action: ResourceStopAction,
        thread_id: str | None = None,
    ) -> int: ...
