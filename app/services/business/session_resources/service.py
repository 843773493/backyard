from __future__ import annotations

from app.schemas.internal_v2.session_resource import (
    SessionResourceAction,
    SessionResourceControlResultDTO,
    SessionResourceDTO,
    SessionResourceKind,
    SessionResourceListDTO,
)
from app.services.business.session_resources.registry import (
    SessionResourceProviderRegistry,
)
from app.services.business.session_service import SessionService


class SessionResourceService:
    """聚合会话关联资源；资源状态和控制事实由各领域 owner 持有。"""

    def __init__(
        self,
        *,
        session_service: SessionService,
        provider_registry: SessionResourceProviderRegistry,
    ) -> None:
        self._session_service = session_service
        self._provider_registry = provider_registry

    async def changes(self, session_id: str):
        await self._session_service.get(session_id)
        async for change in self._provider_registry.changes(session_id):
            yield change

    async def list(
        self,
        session_id: str,
        *,
        include_history: bool = True,
        resource_ids: frozenset[str] | None = None,
    ) -> SessionResourceListDTO:
        async with self._session_service.session_read_admission(session_id):
            await self._session_service.get(session_id)
            items = await self._provider_registry.list_resources(
                session_id,
                include_history=include_history,
                resource_ids=resource_ids,
            )
        items.sort(key=lambda item: item.created_at, reverse=True)
        return SessionResourceListDTO(session_id=session_id, items=items)

    async def control(
        self,
        *,
        session_id: str,
        kind: SessionResourceKind,
        resource_id: str,
        action: SessionResourceAction,
        operation_id: str,
    ) -> SessionResourceControlResultDTO:
        await self._session_service.get(session_id)
        return await self._provider_registry.control(
            session_id=session_id,
            kind=kind,
            resource_id=resource_id,
            action=action,
            operation_id=operation_id,
        )

    async def get_resource(self, session_id: str, kind: SessionResourceKind, resource_id: str) -> SessionResourceDTO:
        async with self._session_service.session_read_admission(session_id):
            await self._session_service.get(session_id)
            return await self._provider_registry.get(kind).get_resource(session_id, resource_id)
