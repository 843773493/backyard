"""同一 Backend 对同一消费 Gateway 只观察一次，模型派发同步取仍有效的快照。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextvars import Context
from dataclasses import dataclass, field
from functools import partial
from typing import Generic

import httpx
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.protocol.event_stream import EVENT_MEDIA_TYPE
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.protocol.realtime import RealtimeLines
from app.runtime.http_tls import auxiliary_service_tls_context
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    SOURCE_STALL_SECONDS,
    PersonalCursor,
    PersonalEvent,
    PersonalTarget,
    View,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PersonalStream(Generic[View]):
    event_type: type[PersonalEvent[View]]
    gateway_id: str
    owners: set[LifetimeScope] = field(default_factory=set)
    scope: LifetimeScope = field(default_factory=lambda: LifetimeScope("personal-resource"))
    cursor: PersonalCursor[View] = field(init=False)

    def __post_init__(self) -> None:
        self.cursor = PersonalCursor(self.gateway_id)

    async def observe(self, url: str, token: Callable[[], str], timeout: float) -> None:
        async with httpx.AsyncClient(
            trust_env=False, verify=auxiliary_service_tls_context(), timeout=httpx.Timeout(timeout, read=SOURCE_STALL_SECONDS),
        ) as client:
            delay = 1
            while True:
                try:
                    headers = {"X-Local-Token": token(), TARGET_GATEWAY_ID_HEADER: self.gateway_id}
                    async with client.stream("GET", url + self.event_type.path, headers=headers) as response:
                        response.raise_for_status()
                        if response.headers.get("content-type", "").partition(";")[0] != EVENT_MEDIA_TYPE:
                            raise ValueError("用户资源观察响应类型错误")
                        lines = RealtimeLines(limit=self.event_type.line_limit)
                        async for chunk in response.aiter_bytes():
                            for line in lines.feed(chunk):
                                delay = 1
                                self.cursor.accept(self.event_type.from_line(line), time.monotonic())
                        lines.finish()
                        raise EOFError("用户资源观察结束")
                except (httpx.HTTPError, OSError, EOFError, ValueError) as error:
                    logger.warning("用户资源观察中断，等待重新绑定: gateway_id=%s error=%s", self.gateway_id, type(error).__name__)
                finally:
                    self.cursor.reset()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)


class PersonalSources(Generic[View]):
    def __init__(self, event_type: type[PersonalEvent[View]]) -> None:
        self._event_type = event_type
        self._streams: dict[tuple[str, str], PersonalStream[View]] = {}

    def bind(
        self, gateway_id: str, connection: GatewayTransportConnection, token: Callable[[], str], owner: LifetimeScope,
    ) -> None:
        url = connection.resolve_gateway_url()
        key = url, gateway_id
        stream = self._streams.get(key)
        if stream is None:
            stream = PersonalStream(self._event_type, gateway_id)
            self._streams[key] = stream
        if owner in stream.owners:
            return

        async def release() -> None:
            stream.owners.remove(owner)
            if not stream.owners:
                del self._streams[key]
                await stream.scope.close()

        owner.register(release, label=f"personal-resource:{gateway_id}")
        stream.owners.add(owner)
        if len(stream.owners) == 1:
            # 观察独立于首个发起请求，不保留它的 Thread、工作区或 request_id。
            Context().run(stream.scope.start_task, partial(stream.observe, url, token, connection.resolve_timeout_seconds()),
                          label=gateway_id)

    def current(self, gateway_id: str, connection: GatewayTransportConnection) -> tuple[View, PersonalTarget] | None:
        stream = self._streams.get((connection.resolve_gateway_url(), gateway_id))
        return stream.cursor.current(time.monotonic()) if stream else None
