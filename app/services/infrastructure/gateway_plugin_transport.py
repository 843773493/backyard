"""Workspace 到 Gateway 的产品插件寻址与请求身份。"""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import quote, urlencode

from backyard_plugin_sdk.request_context import get_current_request_id
from httpx import AsyncClient, Headers, Response, Timeout

from app.core.gateway_credentials import get_gateway_local_token
from app.core.identifier import create_uuid_hex
from app.runtime.http_tls import auxiliary_service_tls_context
from app.schemas.gateway.service_plugin import PluginBinding, PluginServiceReference
from app.services.infrastructure.gateway_client_common import (
    GatewayCall,
    GatewayRequests,
    GatewayTransportConnection,
)


def plugin_http_path(
    binding: PluginBinding, path: str, *, service_id: str = "http", query: Iterable[tuple[str, str]] = (),
) -> str:
    assert binding.workspace_id is not None
    package_id, plugin_id = (quote(value, safe="") for value in (binding.package_id, binding.plugin_id))
    params = urlencode([("package_version", binding.package_version), ("workspace_id", binding.workspace_id), *query])
    return f"/api/gateway/service-plugins/{package_id}/{plugin_id}/services/{service_id}{path}?{params}"


def plugin_headers(binding: PluginBinding) -> dict[str, str]:
    assert binding.workspace_id is not None
    return {
        "X-Backyard-Workspace-Id": binding.workspace_id,
        "X-Backyard-Resource-Owner": f"workspace-{binding.plugin_id}",
    }


def plugin_request_id() -> str:
    # 独立的后台通知没有入站请求，在首次发送前分配身份。
    return get_current_request_id() or create_uuid_hex()


class PluginTransport:
    """普通请求借用工作区池，独立宿主显式指定地址。观察流始终单独占用连接。"""

    def __init__(self, *, requests: GatewayRequests | None, gateway_url: str | None, timeout: float) -> None:
        if (requests is None) == (gateway_url is None):
            raise ValueError("插件需要唯一的工作区请求入口或独立 Gateway 地址")
        self._requests = requests
        self._gateway_url = gateway_url
        self._timeout = timeout
        self._events: AsyncClient | None = None

    @property
    def requests(self) -> GatewayRequests:
        if self._requests is None:
            self._requests = GatewayRequests(
                GatewayTransportConnection(gateway_url=self._gateway_url, timeout_seconds=self._timeout),
                AsyncClient(trust_env=False, verify=auxiliary_service_tls_context()), get_gateway_local_token,
            )
        return self._requests

    async def aclose(self) -> None:
        try:
            if self._events is not None:
                await self._events.aclose()
                self._events = None
        finally:
            if self._gateway_url is not None and self._requests is not None:
                await self._requests.client.aclose()
                self._requests = None

    def observe(self, binding: PluginBinding, path: str):
        if self._events is None:
            self._events = AsyncClient(trust_env=False, verify=auxiliary_service_tls_context())
        headers = self.requests.headers(plugin_request_id(), {**plugin_headers(binding), "accept": "application/x-ndjson"})
        return self._events.stream(
            "GET", self.requests.connection.resolve_gateway_url() + plugin_http_path(binding, path),
            headers=headers, timeout=Timeout(45, connect=self._timeout),
        )

    async def request(
        self, binding: PluginBinding, call: GatewayCall, path: str, payload: dict[str, object] | None, *,
        query: Iterable[tuple[str, str]] = (), headers: dict[str, str] | None = None, timeout: float | None = None,
    ) -> Response:
        response, _ = await self.requests.request(
            call, plugin_http_path(binding, path, query=query), json_body=payload,
            target_headers={**plugin_headers(binding), "content-type": "application/json", **(headers or {})},
            read_timeout=timeout if timeout is not None else self._timeout, request_id=plugin_request_id(),
        )
        return response.raise_for_status()


def plugin_reply_service(
    binding: PluginBinding, headers: Headers, *, service_id: str,
) -> PluginServiceReference:
    instance_id = headers.get("X-Backyard-Plugin-Instance-Id")
    gateway_id = headers.get("X-Backyard-Plugin-Gateway-Id")
    target_gateway = headers.get("X-Backyard-Target-Gateway-Id")
    if not instance_id or not gateway_id or target_gateway and target_gateway != gateway_id:
        raise ValueError("Gateway 插件回执缺少有效原实例身份")
    return PluginServiceReference(
        gateway_id=gateway_id, package_id=binding.package_id, package_version=binding.package_version,
        plugin_id=binding.plugin_id, instance_id=instance_id, service_id=service_id, workspace_id=binding.workspace_id,
    )
