"""固定 URI 的只读导航路由；正文与文件系统访问留给目标 owner。"""

from __future__ import annotations

import asyncio
import time
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ValidationError

from app.core.resource_uri import (
    ResourceUriGrammarError,
    parse_resource_uri,
    resource_display_uri,
)
from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_access,
    verify_gateway_token,
)
from app.gateway.federation.messages import FEDERATION_DEADLINE_SECONDS
from app.gateway.proxy_upstream import parse_target_gateway_id
from app.gateway.registry.routes import WorkspaceQueryRouteInvalidated
from app.gateway.routes._shared import get_registry
from app.gateway.server.workspace_proxy import (
    _proxy_workspace_request,
    _require_workspace_startup_settled,
)
from app.protocol.federation import (
    FEDERATION_AUTHORIZATION_REVOKED,
    FEDERATION_CAPABILITY_DENIED,
    FEDERATION_HARDENING_ACTIVE,
    FEDERATION_MALFORMED_FRAME,
    FEDERATION_TARGET_AMBIGUOUS,
    FEDERATION_TARGET_NOT_RESOLVABLE,
    FEDERATION_TARGET_OWNER_REJECTED,
    FederationError,
)
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.schemas.gateway.federation_targets import ResourceNavigationGrantTarget
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.communication import ResourceNavigationRelayRequest
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
)
from app.services.infrastructure.resource_platform.navigation_contract import (
    NAVIGATION_DEADLINE_HEADER,
    ResourceFileOperationError,
    check_navigation_deadline,
    navigation_deadline,
    navigation_deadline_at,
    qualify_navigation_result,
    reserve_navigation_envelope,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)

router = APIRouter()


async def _navigate_native_directory(
    payload: ResourceNavigationRequest, request: Request, *, auth: GatewayAuthContext | None,
    workspace_id: str | None, deadline: float,
) -> Response:
    registry = get_registry(request)
    try:
        with registry.native_directory_query_route(workspace_id, request_id=get_request_id(request)) as route:
            return await route.read(lambda: _proxy_workspace_request(
                "resources/navigation", request, auth=auth, include_credentials=True,
                target_workspace_id=(route.lease.gateway_id, route.lease.workspace_id), navigation_route=route,
                request_body=payload.model_dump_json(exclude_unset=True).encode("utf-8"),
                navigation_deadline_at=navigation_deadline_at(deadline),
            ))
    except WorkspaceQueryRouteInvalidated as error:
        raise HTTPException(503, detail=str(error)) from error
    except LookupError as error:
        if workspace_id is not None:
            raise HTTPException(503, detail=str(error)) from error
        raise ResourceUriResolveError("unknown_resource", str(error)) from error


async def _navigate(
    payload: ResourceNavigationRequest, request: Request, *, auth: GatewayAuthContext | None,
    workspace_id: str | None = None,
) -> Response:
    try:
        deadline = navigation_deadline(payload, deadline_at=request.headers.get(NAVIGATION_DEADLINE_HEADER))
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            response = await _navigate_target(payload, request, auth=auth, workspace_id=workspace_id, deadline=deadline)
            check_navigation_deadline(deadline)
            return response
    except TimeoutError as error:
        raise HTTPException(400, detail=ResourceFileOperationError(
            "output_limit_exceeded", "文件导航超过本次总期限", reason="deadline",
        ).detail()) from error
    except ResourceFileOperationError as error:
        raise HTTPException(400, detail=error.detail()) from error


async def _navigate_target(
    payload: ResourceNavigationRequest, request: Request, *, auth: GatewayAuthContext | None,
    workspace_id: str | None, deadline: float,
) -> Response:
    gateway_id = request.app.state.gateway_id
    requested_gateway_id = parse_target_gateway_id(request.headers.get(TARGET_GATEWAY_ID_HEADER))
    connection_id = request.headers.get("X-Backyard-Gateway-Connection-Id")
    try:
        if auth is not None and auth.kind == "federation":
            raise HTTPException(400, detail="联邦资源导航必须通过原 read grant relay")
        if connection_id is not None and (not connection_id or auth is None):
            raise HTTPException(400, detail="明确 Gateway 连接只允许当前页面选择已关联的远端目标")
        resource = parse_resource_uri(payload.uri, local_gateway_id=gateway_id)
        uri_gateway_id = parse_target_gateway_id(resource.gateway_authority)
        payload = payload.model_copy(update={"uri": resource.display_uri})
        native_directory = resource.scope == "gateway" and resource.kind == "files"
        skill_workspace_id = None
        if resource.scope == "gateway" and resource.kind == "skills":
            skill_workspace_id = workspace_id or request.headers.get("X-Backyard-Workspace-Id")
            workspace_id = skill_workspace_id
        if workspace_id is not None:
            registry = get_registry(request)
            header_workspace_id = request.headers.get("X-Backyard-Workspace-Id")
            if header_workspace_id is not None and header_workspace_id != workspace_id:
                raise HTTPException(400, detail="路径与请求头的工作区 UUID 不一致")
            owner_gateway_id = uri_gateway_id or requested_gateway_id or gateway_id
            if resource.scope == "gateway" and resource.scope_id != owner_gateway_id:
                raise ResourceUriResolveError("scope_mismatch", "导航 URI 与目标 Gateway 不一致")
            try:
                workspace_target = registry.resolve_request_target(workspace_id, owner_gateway_id)
            except LookupError as error:
                raise HTTPException(404, detail="workspace 未注册或不存在") from error
            if resource.gateway_authority not in {None, owner_gateway_id} or (resource.scope == "workspace" and resource.scope_id != workspace_id):
                raise ResourceUriResolveError("scope_mismatch", "导航 URI 与固定 Workspace 路由不一致")
            if workspace_target.connection_kind != "remote_gateway":
                if native_directory:
                    _require_workspace_startup_settled(registry, workspace_target)
                    return await _navigate_native_directory(
                        payload, request, auth=auth, workspace_id=workspace_id, deadline=deadline,
                    )
                return await _proxy_workspace_request(
                    f"workspaces/{workspace_id}/resources/navigation", request,
                    auth=auth, include_credentials=True,
                    target_workspace_id=workspace_target.key,
                    request_body=payload.model_dump_json(exclude_unset=True).encode("utf-8"),
                    navigation_deadline_at=navigation_deadline_at(deadline),
                )
            # 固定远端 Workspace 入口同样走签名 read grant，不再转发联邦 HTTP 凭据。
            uri = resource_display_uri(scope=resource.scope, scope_id=resource.scope_id, kind=resource.kind,
                                       tail_segments=resource.tail_segments, gateway_authority=owner_gateway_id)
            resource = parse_resource_uri(uri, local_gateway_id=gateway_id)
            payload = payload.model_copy(update={"uri": uri})
        if requested_gateway_id is not None and requested_gateway_id != (resource.gateway_authority or gateway_id):
            raise HTTPException(400, detail="目标 Gateway 与导航 URI 归属不一致")
        if resource.gateway_authority is None and resource.scope == "workspace":
            targets = [target for target in get_registry(request).targets() if target.connection_kind == "local" and target.workspace_id == resource.scope_id]
            if not targets:
                raise ResourceUriResolveError("unknown_resource", "workspace 未注册或不存在")
            if len(targets) != 1:
                raise FederationError(FEDERATION_TARGET_AMBIGUOUS, "多个本地 Gateway route 指向同一导航 workspace")
            return await _proxy_workspace_request(
                "resources/navigation", request, auth=auth, include_credentials=True, target_workspace_id=targets[0].key,
                request_body=payload.model_dump_json(exclude_unset=True).encode("utf-8"),
                navigation_deadline_at=navigation_deadline_at(deadline),
            )
        if resource.gateway_authority is None:
            if resource.scope != "gateway" or resource.scope_id != gateway_id:
                raise ResourceUriResolveError("scope_mismatch", "此导航 scope 需要显式 Workspace 路由")
            if native_directory:
                return await _navigate_native_directory(
                    payload, request, auth=auth, workspace_id=None, deadline=deadline,
                )
            result = await request.app.state.skill_source_owner.navigate(
                reserve_navigation_envelope(payload, get_request_id(request)), deadline=deadline, workspace_id=skill_workspace_id)
        else:
            if resource.scope not in {"workspace", "gateway"}:
                raise ResourceUriResolveError("scope_mismatch", "远端导航 scope 需要明确的目标 owner")
            payload = payload.model_copy(update={"response_uri_prefix_bytes": len(resource.gateway_authority) + 1})
            target = ResourceNavigationGrantTarget(gateway_id=resource.gateway_authority, uri=resource.display_uri)
            relay_workspace_id = workspace_id if native_directory else skill_workspace_id
            if connection_id is not None and (resource.scope == "workspace" or relay_workspace_id is not None):
                registry = get_registry(request)
                try:
                    workspace = registry.resolve_request_target(relay_workspace_id or resource.scope_id, target.gateway_id)
                    registry.remote_connection_for_target(workspace, connection_id=connection_id)
                except LookupError as error:
                    raise HTTPException(404, detail=str(error)) from error
            envelope = ResourceNavigationRelayRequest(source_gateway_id=gateway_id, navigation_target=target,
                                                     navigation=payload, workspace_id=relay_workspace_id)
            data = await request.app.state.federation_rpc_service.relay_operation(
                target=target, operation="read", body=envelope.model_dump(mode="json"),
                deadline_at=min(time.time() + FEDERATION_DEADLINE_SECONDS, navigation_deadline_at(deadline)),
                connection_id=connection_id,
            )
            while isinstance(data.get("result"), dict) and "relayed_by" in data:
                data = data["result"]
            try:
                result = ResourceNavigationResultDTO.model_validate(data)
            except ValidationError as error:
                raise FederationError(FEDERATION_MALFORMED_FRAME, "导航响应不符合目标 owner 合同") from error
            result = qualify_navigation_result(result, uri=payload.uri, gateway_id=target.gateway_id)
            if len(result.model_dump_json().encode("utf-8")) > payload.max_response_bytes:
                raise ResourceFileOperationError("output_limit_exceeded", "限定 Gateway 后的导航响应超过总字节上限", reason="response_byte_limit")
    except FederationError as error:
        if (error.code == FEDERATION_TARGET_OWNER_REJECTED
                and error.detail.get("owner") == "resource_file_operations"
                and error.detail.get("code") == "file_not_found"
                and error.detail.get("reason") == "not_found"):
            raise HTTPException(404, detail=error.detail) from error
        if error.code in {FEDERATION_CAPABILITY_DENIED, FEDERATION_HARDENING_ACTIVE, FEDERATION_TARGET_NOT_RESOLVABLE} or (error.code == FEDERATION_AUTHORIZATION_REVOKED and error.detail.get("capability") == "read"):
            error = FederationError(FEDERATION_TARGET_NOT_RESOLVABLE, "导航资源未共享或不存在")
        raise HTTPException(409, detail=error.to_wire()) from error
    except ResourceUriGrammarError as error:
        raise HTTPException(400, detail={"owner": "resource_uri_grammar", "code": error.reason_code, "message": str(error)}) from error
    except ResourceUriResolveError as error:
        raise HTTPException(404 if error.reason_code == "unknown_resource" else 403, detail={"owner": "resource_uri_resolver", "code": error.reason_code, "message": str(error)}) from error
    except ResourceFileOperationError as error:
        raise HTTPException(404 if error.code == "file_not_found" else 400, detail=error.detail()) from error
    except (OSError, UnicodeError) as error:
        raise HTTPException(400, detail={"owner": "resource_navigation", "type": type(error).__name__, "errno": getattr(error, "errno", None)}) from error
    request_id = get_request_id(request)
    content = APIResponse(data=result, request_id=request_id).model_dump_json()
    if len(content.encode("utf-8")) > payload.max_response_bytes:
        raise HTTPException(400, detail=ResourceFileOperationError(
            "output_limit_exceeded", "导航响应及请求回执超过总字节上限", reason="response_byte_limit",
        ).detail())
    return Response(content=content, media_type="application/json", headers={"X-Request-ID": request_id})


@router.post("/api/v1/resources/navigation", response_model=APIResponse[ResourceNavigationResultDTO])
async def navigate_resource(
    payload: ResourceNavigationRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> Response:
    return await _navigate(payload, request, auth=auth, )


@router.post("/api/v1/workspaces/{workspace_id}/resources/navigation", response_model=APIResponse[ResourceNavigationResultDTO])
async def navigate_workspace_resource(
    workspace_id: str, payload: ResourceNavigationRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> Response:
    return await _navigate(payload, request, auth=auth, workspace_id=workspace_id)


@router.post("/api/gateway/resource-navigation/workspaces/{source_workspace_id}",
             response_model=APIResponse[ResourceNavigationResultDTO], dependencies=[Depends(verify_gateway_token)])
async def navigate_from_workspace(
    source_workspace_id: str, payload: ResourceNavigationRequest, request: Request,
) -> Response:
    """已注册本机 Workspace 的服务调用；不伪造浏览器登录态。"""
    if not any(target.connection_kind == "local" and target.workspace_id == source_workspace_id
               for target in get_registry(request).targets()):
        raise HTTPException(403, detail="文件导航来源不是当前 Gateway 的本机 Workspace")
    return await _navigate(payload, request, auth=None, )
