"""``/api/gateway/federation/channel`` 的 FastAPI 路由。

路由只做依赖装配：从 ``app.state`` 取得已构造好的联邦服务与凭据存储，再把连接
交给 :func:`serve_federation_channel`。鉴权、握手与失败语义全部由 federation
包实现，路由层不重复一份 token 校验。
"""

from __future__ import annotations

import time
from contextlib import ExitStack
from dataclasses import asdict
from typing import Annotated

from backyard_plugin_sdk.http import verify_local_control_request
from backyard_plugin_sdk.request_context import require_current_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Request, WebSocket
from pydantic import FiniteFloat

from app.core.resource_uri import parse_resource_uri
from app.gateway.auth import verify_gateway_token
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation.endpoint import (
    FederationChannelServer,
    serve_federation_channel,
)
from app.gateway.federation.messages import FEDERATION_DEADLINE_SECONDS
from app.gateway.federation.rpc import FederationRpcService
from app.gateway.routes._shared import get_registry
from app.gateway.routes.workspace_migration import get_transport
from app.protocol.federation import (
    FEDERATION_CHANNEL_CLOSED,
    FEDERATION_DEADLINE_EXCEEDED,
    WAIT_RELAY_DEADLINE_HEADER,
    FederationError,
)
from app.protocol.gateway_http import (
    GATEWAY_READ_DEADLINE_HEADER,
    WORKSPACE_COPY_ROUTES_HEADER,
)
from app.protocol.http_operations import http_operation
from app.schemas.gateway.federation_targets import GrantTarget
from app.schemas.gateway.workspaces import WorkspaceCopyRoutes
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.communication import (
    CommunicationDiscoveryRequest,
    CommunicationGatewayRequest,
)
from app.schemas.internal_v2.session_fork_transfer import (
    FORK_OWNER_RESPONSE_TIMEOUT_SECONDS,
    SessionForkTransferRequest,
)

router = APIRouter(prefix="/api/gateway/federation", tags=["gateway-federation"])


def _federation_service(websocket: WebSocket) -> FederationRpcService:
    value = getattr(websocket.app.state, "federation_rpc_service", None)
    if not isinstance(value, FederationRpcService):
        raise RuntimeError(  # noqa: TRY004 —— 运行时装配错误，非参数类型错误
            "Gateway 联邦 RPC 服务尚未初始化"
        )
    return value


def _credential_store(websocket: WebSocket) -> FederationCredentialStore:
    value = getattr(websocket.app.state, "federation_credential_store", None)
    if not isinstance(value, FederationCredentialStore):
        raise RuntimeError(  # noqa: TRY004 —— 运行时装配错误，非参数类型错误
            "Gateway 联邦凭据存储尚未初始化"
        )
    return value


@router.websocket("/channel")
async def federation_channel(websocket: WebSocket) -> None:
    service = _federation_service(websocket)
    await serve_federation_channel(
        websocket=websocket,
        server=FederationChannelServer(
            local_gateway_id=service.gateway_id,
            gateway_root=websocket.app.state.federation_gateway_root,
            credential_store=_credential_store(websocket),
            handler=service.request_handler(),
            # 接受入口拨号时，本连接是目标侧；本进程也管理其它远端不改变该方向。
            local_role="spoke",
            on_channel_ready=service.register_channel,
            on_channel_closed=service.unregister_channel,
        ),
    )


__all__ = ["router"]


def _rpc_error(error: FederationError) -> HTTPException:
    status = {FEDERATION_CHANNEL_CLOSED: 503, FEDERATION_DEADLINE_EXCEEDED: 504}.get(
        error.code, 403 if "authorization" in error.code else 409,
    )
    return HTTPException(status, detail=error.to_wire())


@router.post("/discovery")
@http_operation("rpc", "read")
async def discover_communication_target(
    payload: CommunicationDiscoveryRequest, request: Request, _: Annotated[str, Depends(verify_gateway_token)],
    deadline: Annotated[FiniteFloat | None, Header(alias=GATEWAY_READ_DEADLINE_HEADER)] = None,
):
    service = request.app.state.federation_rpc_service
    try:
        service.session_main.require_local_source(service.gateway_id, asdict(payload.source))
        result = await service.resolve_session_target(
            session_id=payload.session_id, workspace_id=payload.workspace_id, gateway_id=payload.gateway_id,
            deadline_at=min(time.time() + FEDERATION_DEADLINE_SECONDS, deadline) if deadline is not None else None,
        )
    except FederationError as error:
        raise _rpc_error(error) from error
    return APIResponse(data={"target": {key: result[key] for key in ("gateway_id", "workspace_id", "session_id", "thread_id")}, "main_thread_id": result["main_thread_id"]}, request_id=require_current_request_id("discovery response"))


@router.post("/relay")
@http_operation("rpc", "dispatch")
async def relay_communication(
    payload: CommunicationGatewayRequest, request: Request, _: Annotated[str, Depends(verify_gateway_token)],
    deadline: Annotated[FiniteFloat | None, Header(alias=GATEWAY_READ_DEADLINE_HEADER)] = None,
    wait_deadline_at: Annotated[FiniteFloat | None, Header(alias=WAIT_RELAY_DEADLINE_HEADER)] = None,
    connection_id: Annotated[str | None, Header(alias="X-Backyard-Gateway-Connection-Id")] = None,
):
    service = request.app.state.federation_rpc_service
    try:
        timeout = FEDERATION_DEADLINE_SECONDS
        if payload.fork_target is not None:
            transfer = SessionForkTransferRequest.model_validate(payload.body)
            if transfer.source_gateway_id != service.gateway_id:
                raise ValueError("fork relay origin 不是当前 Gateway")
            target = payload.fork_target
            if transfer.waits_for_owner:
                # capture/create 等待冻结或目标发布，分块及其他 RPC 沿用普通联邦期限。
                timeout = FORK_OWNER_RESPONSE_TIMEOUT_SECONDS
        elif payload.mutation_target is not None:
            from app.schemas.internal_v2.communication import TextMutationRelayRequest

            mutation = TextMutationRelayRequest.model_validate(payload.body)
            service.session_main.require_local_source(service.gateway_id, {
                "gateway_id": mutation.source_gateway_id, "workspace_id": mutation.source_workspace_id,
            })
            target = payload.mutation_target
            timeout = min(timeout, mutation.mutation.timeout_ms / 1000)
        elif payload.navigation_target is not None:
            if payload.body.get("source_gateway_id") != service.gateway_id:
                raise ValueError("资源导航 origin 不是当前 Gateway")
            target = payload.navigation_target
        elif payload.resource_target is not None:
            if payload.body.get("source_gateway_id") != service.gateway_id:
                raise ValueError("上下文查询 origin 不是当前 Gateway")
            target = payload.resource_target
        else:
            source = payload.body.get("source")
            if not isinstance(source, dict):
                raise TypeError("通信 relay 缺少 source")
            service.session_main.require_local_source(service.gateway_id, source)
            target = GrantTarget(**asdict(payload.target))
        if (payload.operation == "wait") != (wait_deadline_at is not None):
            raise ValueError("只有 wait relay 必须提供来源 Workspace 的传输期限")
        with ExitStack() as stack:
            if (copy_routes := request.headers.get(WORKSPACE_COPY_ROUTES_HEADER)) is not None:
                verify_local_control_request(request)
                binding = WorkspaceCopyRoutes.model_validate_json(copy_routes)
                if payload.operation != "fork_source" or payload.fork_target is None:
                    raise ValueError("会话复制路由仅用于读取来源 Fork artifact")
                resource = parse_resource_uri(payload.fork_target.uri, local_gateway_id=service.gateway_id)
                if payload.fork_target.gateway_id != service.gateway_id or resource.scope_id != binding.source.workspace_id:
                    raise ValueError("Fork artifact 不属于本批冻结的来源工作区")
                transport = get_transport(request, get_registry(request), require_current_request_id("会话复制传输"))
                stack.enter_context(transport.bound_routes(binding))
            end = wait_deadline_at if wait_deadline_at is not None else time.time() + timeout
            result = await service.relay_operation(
                target=target, operation=payload.operation, body=payload.body,
                deadline_at=min(deadline, end) if deadline is not None else end,
                connection_id=connection_id,
            )
        while isinstance(result.get("result"), dict) and "relayed_by" in result:
            result = result["result"]
    except FederationError as error:
        raise _rpc_error(error) from error
    except (ValueError, TypeError, KeyError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=require_current_request_id("relay response"))
