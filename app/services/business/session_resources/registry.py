from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable

from app.abstractions.session_resources import SessionResourceProviderProtocol
from app.domain.session_stop import SessionStopPolicy
from app.schemas.internal_v2.session_resource import (
    SessionResourceAction,
    SessionResourceControlResultDTO,
    SessionResourceDTO,
    SessionResourceKind,
)


class SessionResourceProviderRegistry:
    """按资源类型分派会话资源查询、控制与清理。"""

    def __init__(
        self,
        providers: Iterable[SessionResourceProviderProtocol] = (),
        *,
        stop_participants: Iterable[Callable[[str, str | None, SessionStopPolicy], Awaitable[None]]] = (),
    ) -> None:
        self._stop_participants = tuple(stop_participants)
        self._providers: dict[SessionResourceKind, SessionResourceProviderProtocol] = {}
        for provider in providers:
            self.register(provider)

    def register(self, provider: SessionResourceProviderProtocol) -> None:
        if provider.kind in self._providers:
            raise ValueError(f"后台资源 provider 重复注册: kind={provider.kind}")
        self._providers[provider.kind] = provider

    def providers(self) -> tuple[SessionResourceProviderProtocol, ...]:
        return tuple(self._providers.values())

    def get(self, kind: SessionResourceKind) -> SessionResourceProviderProtocol:
        provider = self._providers.get(kind)
        if provider is None:
            raise ValueError(f"后台资源类型没有注册 provider: kind={kind}")
        return provider

    async def changes(self, session_id: str) -> AsyncIterator[frozenset[str] | None]:
        sources = [aiter(provider.changes(session_id)) for provider in self.providers()]
        waiting = {asyncio.create_task(anext(source)): source for source in sources}
        try:
            # 每个源先建立订阅，再通知客户端首次快照；不会漏掉建立期间的提交。
            await asyncio.gather(*waiting)
            waiting = {asyncio.create_task(anext(source)): source for source in sources}
            yield None
            while waiting:
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                changed: set[str] = set()
                full_read = False
                for task in done:
                    source = waiting.pop(task)
                    try:
                        ids = task.result()
                    except StopAsyncIteration as error:
                        raise RuntimeError("会话资源观察源意外结束") from error
                    waiting[asyncio.create_task(anext(source))] = source
                    if ids is None:
                        full_read = True
                    else:
                        changed.update(ids)
                yield None if full_read or len(changed) > 128 else frozenset(changed)
        finally:
            for task in waiting:
                task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)
            for source in sources:
                await source.aclose()

    async def list_resources(
        self,
        session_id: str,
        *,
        include_history: bool = True,
        resource_ids: frozenset[str] | None = None,
    ) -> list[SessionResourceDTO]:
        providers = self.providers() if resource_ids is None else tuple(
            provider for provider in self.providers() if provider.kind != "background_task"
        )
        provider_results = await asyncio.gather(
            *(
                provider.list_resources(
                    session_id,
                    include_history=include_history,
                    resource_ids=resource_ids,
                )
                for provider in providers
            )
        )
        resources: list[SessionResourceDTO] = []
        for provider, provided_resources in zip(providers, provider_results, strict=True):
            for resource in provided_resources:
                if resource.kind != provider.kind:
                    raise RuntimeError(
                        f"后台资源 provider 返回了错误类型: provider={provider.kind} "
                        f"resource={resource.kind} resource_id={resource.resource_id}"
                    )
            resources.extend(provided_resources)
        return resources

    async def control(
        self,
        *,
        session_id: str,
        kind: SessionResourceKind,
        resource_id: str,
        action: SessionResourceAction,
        operation_id: str,
    ) -> SessionResourceControlResultDTO:
        return await self.get(kind).control(
            session_id=session_id,
            resource_id=resource_id,
            action=action,
            operation_id=operation_id,
        )

    async def cleanup_session(
        self, session_id: str, *, policy: SessionStopPolicy,
        thread_id: str | None = None,
    ) -> dict[SessionResourceKind, int]:
        for stop in self._stop_participants:
            await stop(session_id, thread_id, policy)
        cleaned: dict[SessionResourceKind, int] = {}
        actions = {"background_task": policy.background_task, "terminal": policy.terminal, "browser": policy.browser}
        for provider in self.providers():
            action = actions[provider.kind]
            if action != "keep":
                cleaned[provider.kind] = await provider.cleanup_session(
                    session_id, action=action, thread_id=thread_id,
                )
        return cleaned
