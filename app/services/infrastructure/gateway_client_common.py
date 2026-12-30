"""Workspace 发起 Gateway 请求的连接、身份与总期限。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from enum import Enum
from typing import TYPE_CHECKING, TypeVar

import httpx
from backyard_plugin_sdk.request_context import require_current_request_id

from app.core.search_deadline import child_deadline
from app.protocol.gateway_http import (
    GATEWAY_READ_DEADLINE_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from app.protocol.http_operations import lookup_operation

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService

DEFAULT_GATEWAY_URL = "http://127.0.0.1:8014"
DEFAULT_GATEWAY_TIMEOUT_SECONDS = 30

# 仅用于上下文查询错误展示。状态码不能证明写入是否执行。
MODEL_RECOVERABLE_HTTP_STATUSES = frozenset(
    {400, 401, 403, 404, 409, 422, 502, 503, 504}
)


class GatewayTransportConnection:
    """解析 Gateway 连接地址与超时：显式参数优先，其次配置服务，最后内置默认值。

    只承载传输参数解析，不包含请求组装或响应解码（那属于各 client 的垂直链路）。
    """

    def __init__(
        self,
        *,
        gateway_url: str | None = None,
        timeout_seconds: float | None = None,
        config_service: ConfigService | None = None,
    ) -> None:
        self._config_service = config_service
        self._gateway_url_from_config = gateway_url is None and config_service is not None
        self._timeout_from_config = timeout_seconds is None and config_service is not None
        self._gateway_url = (
            gateway_url
            if gateway_url is not None
            else (
                config_service.get_gateway_connection_url()
                if config_service is not None
                else DEFAULT_GATEWAY_URL
            )
        ).rstrip("/")
        self._timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else (
                config_service.get_gateway_connection_timeout_seconds()
                if config_service is not None
                else DEFAULT_GATEWAY_TIMEOUT_SECONDS
            )
        )

    def resolve_gateway_url(self) -> str:
        if self._gateway_url_from_config and self._config_service is not None:
            return self._config_service.get_gateway_connection_url().rstrip("/")
        return self._gateway_url

    def resolve_timeout_seconds(self) -> float:
        if self._timeout_from_config and self._config_service is not None:
            return self._config_service.get_gateway_connection_timeout_seconds()
        return self._timeout_seconds


class GatewayCall(Enum):
    """只表达 HTTP 方法与正文形态，派发资格由装配路由和原协议确定。"""

    GET = ("GET", False)
    POST = ("POST", True)
    EMPTY_POST = ("POST", False)
    PUT = ("PUT", True)
    PATCH = ("PATCH", True)
    DELETE = ("DELETE", False)

    @property
    def method(self) -> str:
        return self.value[0]


class GatewayDeadlineExpired(TimeoutError):
    """本次请求尚未交给 HTTP 传输。"""


class GatewayResponseTooLarge(ValueError):
    """有限正文超出领域传输预算，调用方不得据此重放写入。"""


_Result = TypeVar("_Result")
_TRANSPORT_HEADERS = frozenset({"x-request-id", "x-local-token", GATEWAY_READ_DEADLINE_HEADER.lower()})


class GatewayRequests:
    """复用 Workspace 原有连接池。专用观察流由协议 owner 单独持有。"""

    def __init__(
        self, connection: GatewayTransportConnection, client: httpx.AsyncClient, local_token: Callable[[], str],
    ) -> None:
        self.connection = connection
        self.client = client
        self.local_token = local_token
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_workspace_loop(self) -> None:
        """容器可在工作线程装配，直到工作区启动才有实际服务循环。"""
        self._loop = asyncio.get_running_loop()

    def from_worker(self, operation: Callable[[], Coroutine[object, object, _Result]], *, deadline: float) -> _Result:
        """同步工具只在工作线程等待。排队也占用同一单调时钟预算。"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("事件循环内必须使用异步 Gateway 调用")
        loop = self._loop
        if loop is None or not loop.is_running():
            raise RuntimeError("Workspace Gateway 请求入口尚未启动或已关闭")
        if time.monotonic() >= deadline:
            raise GatewayDeadlineExpired
        pending = operation()
        try:
            future = asyncio.run_coroutine_threadsafe(pending, loop)
        except RuntimeError:
            # 工作区循环可能在排队前关闭，此时协程尚未交给它。
            pending.close()
            raise
        try:
            return future.result(timeout=max(0, deadline - time.monotonic()))
        except TimeoutError:
            future.cancel()
            raise

    def deadline(self, parent: float | None = None, *, seconds: float | None = None) -> float:
        limit = self.connection.resolve_timeout_seconds() if seconds is None else seconds
        return child_deadline(asyncio.get_running_loop().time(), limit, parent)

    def headers(self, request_id: str, target_headers: dict[str, str] | None = None) -> dict[str, str]:
        """有限流和启动探测沿用本跳身份，各协议自行管理读取与关闭。"""
        if not request_id:
            raise ValueError("Gateway 请求缺少 request_id")
        if target_headers and any(key.lower() in _TRANSPORT_HEADERS for key in target_headers):
            raise ValueError("Gateway 领域调用不能覆盖请求身份、本机凭据或读取期限")
        return {**(target_headers or {}), "X-Request-ID": request_id, "X-Local-Token": self.local_token()}

    async def request(
        self, call: GatewayCall, path: str, *, json_body: dict[str, object] | list[dict[str, object]] | None = None,
        target_headers: dict[str, str] | None = None, deadline: float | None = None,
        read_timeout: float | None = None, request_id: str | None = None,
        max_response_bytes: int | None = None, max_request_bytes: int | None = None,
    ) -> tuple[httpx.Response, str]:
        if not isinstance(call, GatewayCall) or not path.startswith(("/api/gateway/", "/api/v1/", "/api/internal/service-plugins/workspaces/")):
            raise ValueError("Gateway 请求缺少操作合同或有效路径")
        if call.value[1] != (json_body is not None):
            raise ValueError("Gateway 请求正文与操作合同不符")
        timeout = self.connection.resolve_timeout_seconds()
        end = self.deadline(deadline, seconds=timeout if read_timeout is None else read_timeout)
        if request_id is None:
            request_id = require_current_request_id("Workspace Gateway 请求")
        loop = asyncio.get_running_loop()
        if loop.time() >= end:
            raise GatewayDeadlineExpired
        headers = self.headers(request_id, target_headers)
        url = self.connection.resolve_gateway_url() + path
        remaining = end - loop.time()
        if remaining <= 0:
            raise GatewayDeadlineExpired
        contract = lookup_operation(call.method, path)
        if not contract:
            raise ValueError(f"Gateway 请求未登记派发合同: {call.method} {path.partition('?')[0]}")
        # RPC 与插件服务沿原协议解码分支。期限只限制等待，不能授予读取资格。
        if contract[0] == "rpc" or (TARGET_GATEWAY_ID_HEADER in headers and (
            contract[1] in {"read", "receipt"} or contract[0] == "protocol"
        )):
            headers[GATEWAY_READ_DEADLINE_HEADER] = str(time.time() + (end - loop.time()))
        if deadline is not None:
            timeout = min(timeout, remaining)
        async with asyncio.timeout_at(end):
            phase_timeout = timeout if read_timeout is None else httpx.Timeout(timeout, read=read_timeout)
            if max_response_bytes is None and max_request_bytes is None:
                response = await self.client.request(call.method, url, json=json_body, headers=headers, timeout=phase_timeout)
            else:
                outgoing = self.client.build_request(call.method, url, json=json_body, headers=headers, timeout=phase_timeout)
                if max_request_bytes is not None and len(outgoing.content) > max_request_bytes:
                    raise ValueError("Gateway 请求超过传输预算，尚未发送")
                if loop.time() >= end:
                    raise GatewayDeadlineExpired
                response = await self.client.send(outgoing, stream=True)
                try:
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if max_response_bytes is not None and len(body) + len(chunk) > max_response_bytes:
                            raise GatewayResponseTooLarge("Gateway 回执超过传输预算")
                        body.extend(chunk)
                finally:
                    await response.aclose()
                # aiter_bytes 已解码，不能再按原压缩头解码或声明压缩前长度。
                decoded = httpx.Headers(response.headers)
                for name in ("content-encoding", "content-length", "transfer-encoding"):
                    decoded.pop(name, None)
                response = httpx.Response(response.status_code, headers=decoded, content=bytes(body), request=outgoing)
        if loop.time() >= end:
            raise TimeoutError("Gateway 响应超过本次请求总期限")
        return response, request_id


__all__ = [
    "DEFAULT_GATEWAY_TIMEOUT_SECONDS",
    "DEFAULT_GATEWAY_URL",
    "MODEL_RECOVERABLE_HTTP_STATUSES",
    "GatewayCall",
    "GatewayDeadlineExpired",
    "GatewayRequests",
    "GatewayResponseTooLarge",
    "GatewayTransportConnection",
]
