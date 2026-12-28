"""Gateway 直接拥有个人记忆。项目库只由所属 Workspace 的代理接收。"""

from typing import Annotated

import httpx
from backyard_plugin_sdk.http import get_request_id, verify_local_control_request
from fastapi import Depends, Header, HTTPException, Request, Response

from app.agent_memory_http import MemoryEndpoint, memory_router
from app.core.workspace_identity import validate_workspace_id
from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_access,
    verify_gateway_token,
)
from app.gateway.registry.remote import RemoteGatewayUnavailable
from app.gateway.routes._shared import get_registry
from app.gateway.server.management_routes import (
    check_management_route,
    management_gateway_route,
    wait_for_remote_read,
)
from app.gateway.user_data import UserDataDisabled, UserDataUnavailable
from app.protocol.gateway_http import (
    DISPATCH_STAGE_HEADER,
    MEMORY_WORKSPACE_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from app.schemas.canonical_params import CanonicalGatewayId
from app.schemas.internal_v2.agent_memory import (
    DefaultMemoryRoute,
    MemoryRoute,
    MemoryTarget,
)
from app.schemas.internal_v2.common import APIResponse


def memory_actor(request: Request, auth: GatewayAuthContext) -> str:
    """本机只接受容器从管理通道交付的范围。联邦身份由入站凭据绑定。"""
    registry = get_registry(request)
    gateway = auth.peer_gateway_id or registry.gateway_id
    origin = request.headers.get(MEMORY_WORKSPACE_HEADER)
    if origin is None:
        return gateway
    try:
        workspace = validate_workspace_id(origin)
    except RuntimeError as error:
        raise HTTPException(400, "发起工作区身份无效") from error
    if auth.kind == "local":
        verify_local_control_request(request)
        try:
            target = registry.resolve((gateway, workspace))
            if target.connection_kind != "local":
                raise PermissionError("发起工作区不属于当前 Gateway")
            if target.managed:
                registry.require_backend_writer(workspace, request.headers.get("X-Backyard-Backend-Generation", ""))
        except (PermissionError, LookupError) as error:
            raise HTTPException(403, "未获授权的记忆操作发起工作区") from error
    return f"{gateway}/{workspace}"


async def _personal_memory(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    gateway_id: Annotated[CanonicalGatewayId, Header(alias=TARGET_GATEWAY_ID_HEADER)],
) -> MemoryEndpoint:
    if "X-Backyard-Workspace-Id" in request.headers:
        raise HTTPException(400, "个人记忆目标不能携带工作区")
    actor = memory_actor(request, auth)
    connection_id = request.headers.get("X-Backyard-Gateway-Connection-Id")
    handed_off = False
    try:
        if (auth.kind == "local" and gateway_id != get_registry(request).gateway_id
                and (request.method == "GET" or request.url.path == "/api/gateway/agent-memory/read")):
            await wait_for_remote_read(request, gateway_id=gateway_id, connection_id=connection_id)
            actor = memory_actor(request, auth)
        with management_gateway_route(
            request, gateway_id=gateway_id, gateway_connection_id=connection_id,
            auth=auth,
        ) as route:
            if route is None:
                return request.app.state.personal_memory, actor
            headers = dict(route.headers)
            if "/" in actor:
                headers[MEMORY_WORKSPACE_HEADER] = actor.split("/", 1)[1]
            if request.method == "POST":
                headers["Content-Type"] = "application/json"
            handed_off = True
            response = await request.app.state.http_client.request(
                request.method, route.base_url + request.url.path, headers=headers, content=await request.body(),
            )
            check_management_route(request, route)
            if response.headers.get("X-Request-ID") != get_request_id(request):
                raise HTTPException(502, "个人记忆响应身份不符")
            return Response(response.content, status_code=response.status_code, media_type="application/json")
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except LookupError as error:
        if not handed_off:
            status = 503 if isinstance(error, RemoteGatewayUnavailable) else 404
            raise HTTPException(status, detail={
                "owner": "gateway_registry", "code": "route_not_acquired", "message": str(error),
            }, headers={DISPATCH_STAGE_HEADER: "before_send"}) from error
        raise HTTPException(502, "记忆已交接但原连接发生变化，须核验回执") from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except httpx.HTTPError as error:
        raise HTTPException(502, "无法核验个人记忆请求，请检查原连接") from error


router = memory_router(_personal_memory, prefix="/api/gateway/agent-memory")


@router.get("/default", include_in_schema=False)
async def default_agent_memory_route(
    request: Request, _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[DefaultMemoryRoute]:
    registry = get_registry(request)
    try:
        binding = request.app.state.user_data.resolve("memory")
    except UserDataDisabled:
        route = None
    except UserDataUnavailable as error:
        raise HTTPException(503, str(error)) from error
    else:
        route = MemoryRoute(
            target=MemoryTarget(gateway_id=binding.gateway_id, connection_id=binding.connection_id),
            entry_gateway_id=registry.gateway_id,
            registration_id=registry.connection_registration_id(binding.connection_id) if binding.connection_id else None,
        )
    return APIResponse(data=DefaultMemoryRoute(route=route), request_id=request_id)
