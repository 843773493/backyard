"""产品终端和浏览器在 Gateway 上的业务入口。"""

from __future__ import annotations

import json
import re
from types import MappingProxyType

from backyard_plugin_sdk.http import verify_local_control_request
from fastapi import HTTPException
from starlette.requests import HTTPConnection, Request

from app.gateway.auth import GatewayAuthContext
from app.gateway.federation.policy import Capability
from app.gateway.server.service_plugin_proxy import PluginServiceProxyPolicy

_BROWSER_ARTIFACT = re.compile(r"api/browsers/[^/]+/(?:downloads|screenshots)/[^/]+")


async def workspace_browser_capabilities(request: Request, segments: list[str]) -> tuple[Capability, ...]:
    """在浏览器业务入口声明工作区 HTML 预览所需的文件读权限。"""
    if request.method != "POST" or len(segments) != 3 or segments[::2] != ["resources", "browser-operation"]:
        return ()
    try:
        command = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise HTTPException(400, "Browser 操作请求不是有效 JSON") from error
    return ("read",) if isinstance(command, dict) and command.get("action") == "open-html" else ()


def _native_owner(connection: HTTPConnection, auth: GatewayAuthContext, name: str, owner: str) -> dict[str, str]:
    if auth.kind != "local" or not isinstance(connection, Request):
        raise PermissionError(f"{name} 管理必须经过原工作区资源 owner")
    verify_local_control_request(connection)
    if connection.headers.get("X-Backyard-Resource-Owner") != owner:
        raise PermissionError(f"{name} 管理缺少工作区资源 owner 身份")
    return {"X-Backyard-Resource-Owner": owner}


def _terminal_headers(connection: HTTPConnection, auth: GatewayAuthContext) -> dict[str, str]:
    return _native_owner(connection, auth, "Terminal", "workspace-terminal")


def _browser_headers(connection: HTTPConnection, auth: GatewayAuthContext) -> dict[str, str]:
    headers = _native_owner(connection, auth, "Browser", "workspace-browser")
    actor = connection.headers.get("X-Backyard-Actor")
    if actor is not None:
        if actor not in {"agent", "user:http"}:
            raise PermissionError("Browser 操作 actor 无效")
        headers["X-Backyard-Actor"] = actor
    if actor == "agent" and (source := connection.headers.get("X-Backyard-Browser-Activity")):
        headers["X-Backyard-Browser-Activity"] = source
    return headers


def _terminal_policy(service_id: str, method: str, path: str) -> PluginServiceProxyPolicy:
    return PluginServiceProxyPolicy(
        resource_stream=(service_id, method, path) == ("http", "GET", "api/terminals/events"),
        native_headers=_terminal_headers,
    )


def _browser_policy(service_id: str, method: str, path: str) -> PluginServiceProxyPolicy:
    if service_id == "http" and method == "GET" and _BROWSER_ARTIFACT.fullmatch(path):
        return PluginServiceProxyPolicy(capabilities=("read",))
    return PluginServiceProxyPolicy(
        resource_stream=(service_id, method, path) == ("http", "GET", "api/browsers/events"),
        native_headers=_browser_headers,
    )


DEVELOPER_TOOLS_PROXY_POLICIES = MappingProxyType({
    ("backyard.developer-tools", "terminal"): _terminal_policy,
    ("backyard.developer-tools", "browser"): _browser_policy,
})
