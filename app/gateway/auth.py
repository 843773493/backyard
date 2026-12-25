from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fastapi import Header, HTTPException, Request
from starlette.requests import HTTPConnection

from app.core.gateway_credentials import get_gateway_local_token
from app.core.path_utils import get_gateway_root
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation.policy import (
    FEDERATION_DENIED_PREFIX,
    Capability,
    FederationPolicyStore,
)
from app.gateway.federation.ports import principal_ref_for_gateway

LOCAL_TOKEN = "local-dev-token"
LOCAL_TOKEN_COOKIE_NAME = "backyard_local_token"


@dataclass(frozen=True, slots=True)
class GatewayAuthContext:
    kind: Literal["local", "federation"]
    peer_gateway_id: str | None = None
    issued_via_ssh_pairing: bool = False


def verify_gateway_token(x_local_token: str | None = Header(default=None)) -> str:
    if x_local_token != get_gateway_local_token():
        raise HTTPException(status_code=401, detail="invalid local token")
    return x_local_token


def verify_gateway_access(
    x_local_token: str | None = Header(default=None),
    x_backyard_federation_token: str | None = Header(default=None),
) -> GatewayAuthContext:
    if x_local_token == get_gateway_local_token():
        return GatewayAuthContext(kind="local")
    if x_backyard_federation_token is None:
        if x_local_token is not None:
            raise HTTPException(status_code=401, detail="invalid local token")
        raise HTTPException(status_code=401, detail="缺少 Gateway 访问凭据")
    store = FederationCredentialStore(
        storage_path=get_gateway_root() / "credentials" / "federation.json"
    )
    try:
        credential = store.verify(x_backyard_federation_token)
    except PermissionError as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    return GatewayAuthContext(
        kind="federation",
        peer_gateway_id=credential.peer_gateway_id,
        issued_via_ssh_pairing=credential.issued_via_ssh_pairing,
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
    if x_backyard_federation_token is None:
        raise HTTPException(status_code=401, detail="缺少 Gateway 联邦凭据")
    return verify_gateway_access(
        x_local_token=None,
        x_backyard_federation_token=x_backyard_federation_token,
    )


def federation_capability_allowed(
    request: HTTPConnection, auth: GatewayAuthContext, capability: Capability,
) -> bool:
    """只用本跳已认证主体和当前策略判权；本机访问沿原认证契约。"""
    if auth.kind == "local":
        return True
    if auth.kind != "federation" or not auth.peer_gateway_id:
        raise RuntimeError("federation 请求缺少认证 peer 身份")
    policy_store = getattr(request.app.state, "federation_policy_store", None)
    if not isinstance(policy_store, FederationPolicyStore):
        raise TypeError("Gateway federation policy 尚未初始化")
    return policy_store.snapshot.evaluate(
        capability=capability,
        origin_gateway_id=auth.peer_gateway_id,
        principal_ref=principal_ref_for_gateway(auth.peer_gateway_id),
        issued_via_ssh_pairing=auth.issued_via_ssh_pairing,
    )


def require_federation_capability(
    request: HTTPConnection, auth: GatewayAuthContext, capability: Capability,
) -> None:
    if not federation_capability_allowed(request, auth, capability):
        raise HTTPException(status_code=403, detail=f"{FEDERATION_DENIED_PREFIX}{capability}")
