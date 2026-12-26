from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fastapi import Header, HTTPException, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.gateway_credentials import get_gateway_local_token
from app.core.path_utils import get_gateway_root
from app.gateway.credentials import FederationCredentialStore

LOCAL_TOKEN = "local-dev-token"
LOCAL_TOKEN_COOKIE_NAME = "backyard_local_token"


class LocalAuthRejected(HTTPException):
    """只在入口本地认证依赖拒绝本次凭据时产生。"""


class LocalAuthEvidenceMiddleware:
    """任何下游响应都不能携带入口认证证明，包括透明转发的流式响应。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def forward(message: Message) -> None:
            if message["type"] == "http.response.start":
                name = b"x-backyard-local-auth-rejected"
                headers = [(k, v) for k, v in message.get("headers", ()) if k.lower() != name]
                if message["status"] == 401 and scope["state"].get("local_auth_rejected"):
                    headers.append((name, scope["state"]["request_id"].encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, forward)


@dataclass(frozen=True, slots=True)
class GatewayAuthContext:
    kind: Literal["local", "federation"]
    peer_gateway_id: str | None = None


def verify_gateway_token(x_local_token: str | None = Header(default=None)) -> str:
    if x_local_token != get_gateway_local_token():
        raise LocalAuthRejected(status_code=401, detail="invalid local token")
    return x_local_token


def verify_gateway_access(
    x_local_token: str | None = Header(default=None),
    x_backyard_federation_token: str | None = Header(default=None),
) -> GatewayAuthContext:
    if x_local_token == get_gateway_local_token():
        return GatewayAuthContext(kind="local")
    if x_backyard_federation_token is None:
        if x_local_token is not None:
            raise LocalAuthRejected(status_code=401, detail="invalid local token")
        raise HTTPException(status_code=401, detail="缺少 Gateway 访问凭据")
    return _authenticate_inbound(x_backyard_federation_token)


def _authenticate_inbound(token: str | None, *, device_discovery: bool = False) -> GatewayAuthContext:
    if token is None:
        raise HTTPException(status_code=401, detail="缺少 Gateway 联邦凭据")
    store = FederationCredentialStore(
        storage_path=get_gateway_root() / "credentials" / "federation.json"
    )
    try:
        credential = store.verify_inbound(token, device_discovery=device_discovery)
    except PermissionError as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    return GatewayAuthContext(
        kind="federation",
        peer_gateway_id=credential.peer_gateway_id,
    )


def verify_gateway_content_access(
    request: Request,
    x_local_token: str | None = Header(default=None),
    x_backyard_federation_token: str | None = Header(default=None),
) -> GatewayAuthContext:
    """原生图片、脚本等同源字节读取复用本机凭据，不创建浏览器用户或租约。"""
    if x_local_token is not None or x_backyard_federation_token is not None:
        return verify_gateway_access(x_local_token, x_backyard_federation_token)
    if request.headers.get("sec-fetch-site") != "same-origin":
        raise HTTPException(403, "资源读取只接受同源浏览器或 Gateway 访问凭据")
    verify_gateway_token(request.cookies.get(LOCAL_TOKEN_COOKIE_NAME))
    return GatewayAuthContext(kind="local")


def verify_gateway_download_access(
    request: Request,
    x_local_token: str | None = Header(default=None),
    x_backyard_federation_token: str | None = Header(default=None),
) -> GatewayAuthContext:
    # 普通 HTTP 的浏览器下载可能省略 Fetch Metadata。此入口另核对已鉴权创建的短期绑定。
    if (request.url.scheme == "http" and "sec-fetch-site" not in request.headers
            and x_local_token is None and x_backyard_federation_token is None):
        verify_gateway_token(request.cookies.get(LOCAL_TOKEN_COOKIE_NAME))
        return GatewayAuthContext(kind="local")
    return verify_gateway_content_access(request, x_local_token, x_backyard_federation_token)


def verify_federation_token(
    x_backyard_federation_token: str | None = Header(default=None),
) -> GatewayAuthContext:
    return _authenticate_inbound(x_backyard_federation_token)


def verify_federation_discovery_token(
    x_backyard_federation_token: str | None = Header(default=None),
) -> GatewayAuthContext:
    return _authenticate_inbound(x_backyard_federation_token, device_discovery=True)
