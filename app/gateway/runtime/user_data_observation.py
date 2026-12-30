"""用户资源发布。联邦只见本机原始资源，本机 Workspace 共享当前选择的一条上游观察。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, aclosing, contextmanager
from pathlib import Path
from typing import Generic, Literal, Protocol, TypeVar

import httpx
from backyard_plugin_sdk.lifecycle import LifetimeScope
from fastapi import HTTPException, Request

from app.core.async_channel import run_channel
from app.core.identifier import create_uuid_hex
from app.gateway.auth import GatewayAuthContext, verify_gateway_access
from app.gateway.proxy_upstream import UpstreamResponseBody, send_upstream_request
from app.gateway.runtime.user_instructions import GatewayInstructionFile
from app.gateway.server.management_routes import (
    GatewayManagementRoute,
    acquire_management_route,
    check_management_route,
)
from app.gateway.user_data import (
    GatewayUserData,
    UserDataBinding,
    UserDataDisabled,
    UserDataUnavailable,
)
from app.protocol.event_stream import EVENT_MEDIA_TYPE, encode_event
from app.protocol.realtime import (
    REALTIME_ERROR_EVENT,
    RealtimeLines,
)
from app.schemas.gateway.management_targets import GatewayUserDataResourceDTO
from app.services.infrastructure.agent_memory.observation import MemoryEvent
from app.services.infrastructure.agent_memory.store import AgentMemoryStore
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    SOURCE_HEARTBEAT_SECONDS,
    SOURCE_STALL_SECONDS,
    InstructionEvent,
    PersonalCursor,
    PersonalEvent,
    PersonalTarget,
    View,
)

T_co = TypeVar("T_co", covariant=True)


class PersonalPublisher(Protocol[T_co]):
    @property
    def published_view(self) -> T_co | None: ...

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]: ...


logger = logging.getLogger(__name__)


class _Publication(Generic[View]):
    """单调序号跨越来源切换。慢消费者只取最新完整视图，不排队复制正文。"""

    def __init__(self, gateway_id: str, event_type: type[PersonalEvent[View]]) -> None:
        self.event_type = event_type
        self.gateway_id = gateway_id
        self.generation = create_uuid_hex()
        self.sequence = 0
        self.changed = asyncio.Event()
        self.target: PersonalTarget | None = None
        self.view: View | None = None
        self.deadline: float | None = None

    def notify(self, view: View | None, *, deadline: float | None = None, rebind: bool = False) -> None:
        if rebind or self.view != view:
            self.sequence += 1
        self.view, self.deadline = view, deadline
        changed, self.changed = self.changed, asyncio.Event()
        changed.set()

    def event(self, previous: int | None) -> PersonalEvent[View]:
        ttl = SOURCE_STALL_SECONDS if self.deadline is None else self.deadline - asyncio.get_running_loop().time()
        ready = self.view is not None and ttl > 0
        snapshot = ready and self.sequence != previous
        return self.event_type(
            gateway_id=self.gateway_id, generation=self.generation, sequence=self.sequence,
            kind="snapshot" if snapshot else "heartbeat" if ready else "unavailable",
            target=self.target if ready else None, view=self.view if snapshot else None,
            valid_for_seconds=ttl if ready else 0,
        )


class GatewayUserDataObservation(Generic[View]):
    def __init__(
        self, gateway_id: str, store: PersonalPublisher[View], user_data: GatewayUserData,
        scope: LifetimeScope, event_type: type[PersonalEvent[View]],
    ) -> None:
        self._event_type = event_type
        self._scope = scope
        self._store = store
        self._user_data = user_data
        self._native = _Publication(gateway_id, event_type)
        self._native.target = PersonalTarget(gateway_id=gateway_id)
        self._selected = _Publication(gateway_id, event_type)
        self._consumers: set[Request] = set()
        self._binding: UserDataBinding | None = None
        self._upstream: asyncio.Future[object] | None = None
        self.stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        scope.register(store.subscribe(lambda: loop.call_soon_threadsafe(self._updated)), label=event_type.name)
        scope.register(user_data.subscribe(event_type.resource, self._select), label=f"{event_type.name}-binding")
        scope.register(self.stopped.set, label=f"{event_type.name}-streams")
        self._native.notify(store.published_view)
        self._select()

    def _updated(self) -> None:
        if self.stopped.is_set():
            return
        view = self._store.published_view
        if view != self._native.view:
            self._native.notify(view)
            if self._binding is not None and self._binding.connection_id is None:
                self._selected.notify(view)
                self._local_status(view)

    def _select(self) -> None:
        if self._upstream is not None:
            self._upstream.cancel()
            self._upstream = None
        try:
            self._binding = self._user_data.resolve(self._event_type.resource)
        except (UserDataDisabled, UserDataUnavailable):
            self._binding = None
            self._selected.generation = create_uuid_hex()
            self._selected.target = None
            self._selected.notify(None, rebind=True)
            return
        binding = self._binding
        self._selected.generation = binding.generation
        self._selected.target = PersonalTarget(gateway_id=binding.gateway_id, connection_id=binding.connection_id)
        local = binding.connection_id is None
        self._selected.notify(self._store.published_view if local else None, rebind=True)
        if local:
            self._local_status(self._selected.view)
        else:
            self._status("pending")
        self._subscribe_remote()

    def _local_status(self, view: View | None) -> None:
        if view is None:
            self._status("unavailable", "本机资源读取失败，请检查文件内容和访问权限")
        else:
            self._status("ready")

    def _status(self, state: Literal["pending", "ready", "unavailable"], reason: str | None = None) -> None:
        assert self._binding is not None
        self._user_data.publish(self._event_type.resource, self._binding, GatewayUserDataResourceDTO(
            enabled=True, state=state, readable=state == "ready", reason=reason,
            writable=state == "ready" and (self._event_type.resource == "memory" or self._user_data.file_writable("instructions")),
        ))

    def _subscribe_remote(self) -> None:
        binding = self._binding
        if self._consumers and binding is not None and binding.connection_id and self._upstream is None:
            self._upstream = self._scope.start_task(lambda: self._observe(binding), label=self._event_type.name)

    @contextmanager
    def observe_selection(self, request: Request, auth: GatewayAuthContext) -> Iterator[None]:
        """设置页和 Workspace 共用一次观察。联邦入站不触发下一跳。"""
        if auth.kind != "local":
            yield
            return
        self._consumers.add(request)
        try:
            self._subscribe_remote()
            yield
        finally:
            self._consumers.remove(request)
            if not self._consumers and self._upstream is not None:
                self._select()

    async def events(self, request: Request, auth: GatewayAuthContext) -> AsyncIterator[str]:
        publication = self._selected if auth.kind == "local" else self._native
        previous = None
        with self.observe_selection(request, auth):
            while not self.stopped.is_set():
                changed = publication.changed
                try:
                    current = verify_gateway_access(
                        request.headers.get("X-Local-Token"), request.headers.get("X-Backyard-Federation-Token"),
                    )
                    if current != auth:
                        raise HTTPException(403, "原用户资源观察主体已变化")
                except HTTPException as error:
                    yield encode_event(REALTIME_ERROR_EVENT, {"status": error.status_code, "message": "用户资源观察授权已失效"})
                    return
                event = publication.event(previous)
                previous = event.sequence
                yield event.encoded()
                # 有远端内容时只有上游本项进展才能唤醒下游；超时由接收方撤出。
                if publication.deadline is not None:
                    await changed.wait()
                else:
                    try:
                        async with asyncio.timeout(SOURCE_HEARTBEAT_SECONDS):
                            await changed.wait()
                    except TimeoutError:
                        pass  # 本机资源保活，停用或尚未就绪时只发无正文的不可用通知。

    async def _observe(self, binding: UserDataBinding) -> None:
        delay = 1
        while self._binding is binding and self._consumers:
            request = next(iter(self._consumers))
            registry = request.app.state.registry
            try:
                connection = registry.connection_for_gateway(binding.gateway_id, connection_id=binding.connection_id)
                deadline = asyncio.get_running_loop().time() + SOURCE_STALL_SECONDS
                await registry.wait_for_connection_read(
                    connection.connection_id, registration_id=connection.registration_id, deadline=deadline,
                )
                with ExitStack() as references:
                    route = acquire_management_route(
                        references, request, gateway_id=binding.gateway_id, gateway_connection_id=connection.connection_id,
                        registration_id=connection.registration_id, streaming=True, deadline=deadline,
                    )
                    await run_channel(self._receive(request, route, binding), route.stopped.wait())
                    raise LookupError("用户资源观察连接已关闭")
            except (httpx.HTTPError, TimeoutError, ValueError, LookupError, PermissionError, HTTPException) as error:
                if self._binding is not binding:
                    return
                if self._selected.view is not None:
                    delay = 1
                self._selected.notify(None)
                reason = f"用户资源观察中断（{type(error).__name__}），正在沿原连接恢复"
                self._status("unavailable", reason)
                logger.warning("%s，目标 %s，连接 %s", reason, binding.gateway_id, binding.connection_id)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _receive(self, request: Request, route: GatewayManagementRoute, binding: UserDataBinding) -> None:
        client = request.app.state.streaming_http_client
        response = await send_upstream_request(client, client.build_request(
            "GET", route.base_url + self._event_type.path, headers={**route.headers, "Accept-Encoding": "identity"},
        ), response_headers_timeout_seconds=SOURCE_STALL_SECONDS)
        async with aclosing(UpstreamResponseBody(response)) as body:
            response.raise_for_status()
            if (response.headers.get("X-Request-ID") != route.headers["X-Request-ID"]
                    or response.headers.get("content-type", "").partition(";")[0] != EVENT_MEDIA_TYPE
                    or response.headers.get("content-encoding", "identity") != "identity"):
                raise ValueError("用户资源上游响应身份或格式不符")
            origin = PersonalTarget(gateway_id=binding.gateway_id)
            cursor = PersonalCursor[View](binding.gateway_id)
            lines = RealtimeLines(limit=self._event_type.line_limit)
            loop = asyncio.get_running_loop()
            async with asyncio.timeout(SOURCE_STALL_SECONDS) as timeout:
                async for chunk in body:
                    for line in lines.feed(chunk):
                        check_management_route(request, route)
                        if self._binding is not binding or route.stopped.is_set():
                            return
                        event = self._event_type.from_line(line)
                        if event.kind != "unavailable" and event.target != origin:
                            raise ValueError("用户资源观察没有交付所选 Gateway 自有资源")
                        if cursor.latest is not None and event.generation != cursor.latest.generation:
                            raise ValueError("用户资源代次变化，须重新订阅")
                        if not cursor.accept(event, loop.time()):
                            continue
                        if event.kind == "unavailable":
                            self._status("unavailable", "来源端资源暂不可用")
                            self._selected.notify(None)
                            timeout.reschedule(loop.time() + SOURCE_STALL_SECONDS)
                            continue
                        if event.kind == "snapshot":
                            self._status("ready")
                        timeout.reschedule(cursor.expires)
                        assert cursor.latest is not None
                        self._selected.notify(cursor.latest.view, deadline=cursor.expires)
                lines.finish()
                raise LookupError("用户资源上游观察意外结束")


async def start_personal_observations(
    gateway_id: str, home: Path, memory: AgentMemoryStore, user_data: GatewayUserData, scope: LifetimeScope,
) -> dict[str, GatewayUserDataObservation]:
    instructions = GatewayInstructionFile(home, gateway_id)
    scope.register(instructions.close, label="instruction-file")
    await instructions.start()
    return {
        event.path: GatewayUserDataObservation(gateway_id, publisher, user_data, scope.child(event.name), event)
        for event, publisher in ((MemoryEvent, memory), (InstructionEvent, instructions))
    }
