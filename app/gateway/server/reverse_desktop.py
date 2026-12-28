"""只把已认证通道的桌面请求交回本机原插件代理，不接受任意 URL 或目标。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request
from starlette.responses import JSONResponse
from starlette.types import Message

from app.gateway.auth import GatewayAuthContext
from app.gateway.federation.desktop import (
    DESKTOP_BLOCK,
    DESKTOP_RESPONSE_HEADERS,
    Frame,
    WriteFrame,
)
from app.gateway.federation.identity import FederationPeerIdentity
from app.gateway.federation.protocol import require_mapping, require_str
from app.gateway.server.service_plugin_proxy import service_request
from app.protocol.gateway_http import EXECUTION_BOUND_MCP_SERVICE

_REQUEST_HEADERS = {"content-type", "accept", "last-event-id", "mcp-session-id", "mcp-protocol-version",
                    "x-backyard-plugin-instance-id", "x-backyard-plugin-package-digest", "x-backyard-workspace-id"}


async def serve_reverse_desktop(app: FastAPI, peer: FederationPeerIdentity, frame: Frame,
                                write: WriteFrame, check: Callable[[], None]) -> None:
    package, plugin, service = EXECUTION_BOUND_MCP_SERVICE
    registry = app.state.registry
    connection = registry.remote_gateway_connection(peer.connection_id)
    method = require_str(frame, "method")
    request_id = require_str(frame, "request_id")
    consumed = False

    async def receive() -> Message:
        nonlocal consumed
        if consumed:
            await asyncio.Future()
        consumed = True
        return {"type": "http.request", "body": str(frame.get("body", "")).encode(), "more_body": False}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            check()
            headers = {key.decode(): value.decode("latin1") for key, value in message["headers"]
                       if key.decode() in DESKTOP_RESPONSE_HEADERS}
            await write({"kind": "headers", "status": message["status"], "headers": headers})
        else:
            body = message.get("body", b"")
            for offset in range(0, len(body), DESKTOP_BLOCK):
                check()
                await write({"kind": "data", "data": body[offset:offset + DESKTOP_BLOCK]})

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "app": app, "method": method,
             "path": f"/api/gateway/service-plugins/{package}/{plugin}/services/{service}/",
             "query_string": b"", "state": {"request_id": request_id, "reverse_desktop_check": check}}
    try:
        owner = app.state.service_plugins
        if method == "DISCOVER":
            instance = owner.gateway_plugin_instance(package, plugin)
            endpoint = owner.service_endpoint(instance.binding, service_id=service, instance_id=instance.instance_id)
            response = JSONResponse({"registration_id": connection.registration_id,
                                     "instance_id": endpoint.instance_id, "package_version": instance.binding.package_version})
        else:
            if method not in {"GET", "POST", "DELETE"} or frame.get("registration_id") != connection.registration_id:
                raise HTTPException(409, "原反向桌面连接登记已失效")
            headers = require_mapping(frame, "headers")
            if any(key not in _REQUEST_HEADERS or not isinstance(value, str) or "\n" in value or "\r" in value
                   for key, value in headers.items()):
                raise HTTPException(422, "反向桌面请求头无效")
            scope["headers"] = [(key.encode(), value.encode("latin1")) for key, value in headers.items()]
            scope["headers"].append((b"x-backyard-gateway-id", peer.gateway_id.encode()))
            check()
            response = await service_request(package, plugin, service, "", Request(scope, receive),
                GatewayAuthContext(kind="federation", peer_gateway_id=peer.gateway_id),
                package_version=require_str(frame, "package_version"))
    except LookupError:
        response = JSONResponse({"detail": "目标 Gateway 的桌面插件尚未就绪"}, status_code=409)
    except HTTPException as error:
        response = JSONResponse({"detail": error.detail}, status_code=error.status_code)
    await response(scope, receive, send)
