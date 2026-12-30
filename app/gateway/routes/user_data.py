"""本机消费选择后的用户资源。已认证的联邦消费者只读此端原始资源。"""

from contextlib import contextmanager
from typing import Annotated

import httpx
from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from app.gateway.auth import GatewayAuthContext, verify_gateway_access
from app.gateway.control.user_data import OWN_FILES, UserDataRequest
from app.gateway.proxy_upstream import ProxyStreamingResponse
from app.gateway.routes._shared import get_registry
from app.gateway.routes.health_config import (
    _gateway_config_target,
    _GatewayConfigTarget,
    _relay_gateway_config,
)
from app.gateway.runtime.user_files import UserFileConflict
from app.gateway.user_data import UserDataDisabled
from app.protocol.event_stream import EVENT_MEDIA_TYPE, EVENT_NO_CACHE_HEADERS
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalGatewayId
from app.schemas.gateway.user_data import (
    GatewayUserDataFileSaveRequest,
    GatewayUserDataFilesDTO,
    GatewayUserDataImportConfirmRequest,
    GatewayUserDataImportPreviewDTO,
    GatewayUserDataImportResultDTO,
    OperationId,
    Resource,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.agent_memory.observation import MemoryEvent
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    InstructionEvent,
)

router = APIRouter()


@router.get(InstructionEvent.path, include_in_schema=False)
@router.get(MemoryEvent.path, include_in_schema=False)
@http_operation("gateway", "read")
async def personal_data_events(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    gateway_id: Annotated[CanonicalGatewayId, Header(alias=TARGET_GATEWAY_ID_HEADER)],
) -> ProxyStreamingResponse:
    if gateway_id != get_registry(request).gateway_id:
        raise HTTPException(403, "用户资源观察只接受本跳 Gateway 身份")
    if "X-Backyard-Workspace-Id" in request.headers or "X-Backyard-Gateway-Connection-Id" in request.headers:
        raise HTTPException(400, "用户资源观察不能指定工作区或覆盖来源选路")
    owner = request.app.state.personal_observations[request.url.path]
    return ProxyStreamingResponse(
        owner.events(request, auth), media_type=EVENT_MEDIA_TYPE,
        headers=EVENT_NO_CACHE_HEADERS, stopped=owner.stopped,
    )


def _owned_access(
    request: Request, auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    gateway_id: Annotated[CanonicalGatewayId, Header(alias=TARGET_GATEWAY_ID_HEADER)],
) -> str:
    if gateway_id != get_registry(request).gateway_id or "X-Backyard-Workspace-Id" in request.headers:
        raise HTTPException(403, "只接受本跳 Gateway 自有文件请求")
    return "in/" + (auth.peer_gateway_id or gateway_id)


@router.get(OWN_FILES, include_in_schema=False)
@http_operation("gateway", "read")
async def owned_files(
    request: Request, kind: Resource, _: Annotated[str, Depends(_owned_access)],
    request_id: Annotated[str, Depends(get_request_id)], name: str | None = None,
) -> APIResponse[GatewayUserDataFilesDTO]:
    with _errors():
        data = await request.app.state.user_data_management.owned_files(kind, name)
    return APIResponse(data=data, request_id=request_id)


@router.post(OWN_FILES, include_in_schema=False)
@http_operation("gateway", "write")
async def save_owned_file(
    request: Request, payload: GatewayUserDataFileSaveRequest, actor: Annotated[str, Depends(_owned_access)],
    request_id: Annotated[str, Depends(get_request_id)],
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> APIResponse[GatewayUserDataImportResultDTO]:
    with _errors():
        access = UserDataRequest(request, auth)
        data = await access.owner.publish(request, actor, payload, access.authorize)
    return APIResponse(data=data, request_id=request_id)


@router.get(OWN_FILES + "/{operation_id}", include_in_schema=False)
@http_operation("gateway", "receipt")
async def owned_file_receipt(
    request: Request, operation_id: OperationId, actor: Annotated[str, Depends(_owned_access)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[GatewayUserDataImportResultDTO]:
    prior = request.app.state.user_data_management.writes.lookup(actor, operation_id)
    data = prior.result if prior and prior.result else GatewayUserDataImportResultDTO(operation_id=operation_id, state="unknown")
    return APIResponse(data=data, request_id=request_id)


@contextmanager
def _errors():
    try:
        yield
    except (UserDataDisabled, UserFileConflict) as error:
        raise HTTPException(409, "来源未启用或文件已变化，请核实路径并重新预览") from error
    except PermissionError as error:
        raise HTTPException(403, "请核对用户文件或连接授权") from error
    except (OSError, LookupError, httpx.HTTPError) as error:
        raise HTTPException(503, "无法访问原用户数据来源，请检查连接和文件状态") from error
    except ValueError as error:
        raise HTTPException(400, "用户数据身份或文件内容无效，请核对后重新预览") from error


async def _management(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> UserDataRequest | Response:
    if "X-Backyard-Workspace-Id" in request.headers or "X-Backyard-Gateway-Connection-Id" in request.headers:
        raise HTTPException(400, "用户数据管理不接受工作区或来源路由覆盖")
    if target is not None:
        endpoint = request.url.path.removeprefix("/api/gateway/config/")
        model = (GatewayUserDataImportPreviewDTO if endpoint.endswith("/preview") else
                 GatewayUserDataFilesDTO if endpoint.endswith("/files") and request.method == "GET" else
                 GatewayUserDataImportResultDTO)
        result = await _relay_gateway_config(
            request, auth=auth, target=target, method="GET" if request.method == "GET" else "POST",
            endpoint=endpoint, request_id=request_id, response_model=model,
        )
        assert result is not None
        return result
    return UserDataRequest(request, auth)


_Management = Annotated[UserDataRequest | Response, Depends(_management)]
_RequestId = Annotated[str, Depends(get_request_id)]
_PREFIX = "/api/gateway/config/user-data"


@router.get(_PREFIX + "/files", response_model=APIResponse[GatewayUserDataFilesDTO])
@http_operation("gateway", "read")
async def user_files(kind: Resource, owner: _Management, request_id: _RequestId):
    if isinstance(owner, Response):
        return owner
    with _errors():
        return APIResponse(data=await owner.files(kind), request_id=request_id)


@router.post(_PREFIX + "/files", response_model=APIResponse[GatewayUserDataImportResultDTO])
@http_operation("gateway", "write")
async def save_user_file(payload: GatewayUserDataFileSaveRequest, owner: _Management, request_id: _RequestId):
    if isinstance(owner, Response):
        return owner
    with _errors():
        return APIResponse(data=await owner.save(payload), request_id=request_id)


@router.get(_PREFIX + "/import/preview", response_model=APIResponse[GatewayUserDataImportPreviewDTO])
@http_operation("gateway", "read")
async def preview_user_import(owner: _Management, request_id: _RequestId):
    if isinstance(owner, Response):
        return owner
    with _errors():
        return APIResponse(data=await owner.preview(), request_id=request_id)


@router.post(_PREFIX + "/import/confirm", response_model=APIResponse[GatewayUserDataImportResultDTO])
@http_operation("gateway", "write")
async def confirm_user_import(payload: GatewayUserDataImportConfirmRequest, owner: _Management, request_id: _RequestId):
    if isinstance(owner, Response):
        return owner
    with _errors():
        return APIResponse(data=await owner.confirm(payload), request_id=request_id)


@router.get(_PREFIX + "/import/receipts/{operation_id}", response_model=APIResponse[GatewayUserDataImportResultDTO])
@http_operation("gateway", "receipt")
async def user_import_receipt(operation_id: OperationId, owner: _Management, request_id: _RequestId):
    if isinstance(owner, Response):
        return owner
    with _errors():
        return APIResponse(data=await owner.receipt(operation_id), request_id=request_id)
