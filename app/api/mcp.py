from __future__ import annotations

from contextlib import aclosing, contextmanager
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.api.deps import (
    get_mcp_catalog_owner,
    get_mcp_connection_service,
    verify_local_token,
)
from app.core.execution_identity import get_current_gateway_id
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.mcp import (
    McpAuthorizationCallbackDTO,
    McpAuthorizationResponseDTO,
    McpConnectionOperationDTO,
    McpConnectionOperationListResponseDTO,
    McpConnectionOperationResponseDTO,
    McpConnectionRequestDTO,
    McpPrivateHeaderWriteRequestDTO,
    McpPrivateHeaderWriteResponseDTO,
    McpRegistrationRequestDTO,
    McpRegistrationResponseDTO,
    McpServerDTO,
    McpServerListResponseDTO,
    McpToolDTO,
    McpWorkspaceTargetDTO,
)
from app.schemas.internal_v2.sse import event_responses
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.mcp import McpCatalogOwner, McpCatalogRelistError
from app.services.infrastructure.mcp.catalog_owner import McpManagementSnapshot
from app.services.infrastructure.mcp.connection_service import McpConnectionService

router = APIRouter(prefix="/mcp", tags=["mcp"])


def _target(service: McpConnectionService) -> McpWorkspaceTargetDTO:
    return McpWorkspaceTargetDTO(gateway_id=get_current_gateway_id(), workspace_id=service.workspace_id)


@router.post("/private-headers", response_model=McpPrivateHeaderWriteResponseDTO, summary="向精确工作区写入单个私有 HTTP header，返回不可变引用")
@http_operation("workspace", "write")
async def write_mcp_private_header(
    payload: McpPrivateHeaderWriteRequestDTO,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    owner: Annotated[McpCatalogOwner, Depends(get_mcp_catalog_owner)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    target = _target(service)
    try:
        data = await owner.write_private_header(payload, actual_target=target)
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValidationError:
        raise
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return McpPrivateHeaderWriteResponseDTO(data=data, request_id=request_id, target=target)


@router.get(
    "/servers",
    response_model=McpServerListResponseDTO,
    summary="获取 MCP Server 与工具目录",
)
@http_operation("workspace", "read")
async def list_mcp_servers(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    owner: Annotated[McpCatalogOwner, Depends(get_mcp_catalog_owner)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
    refresh: Annotated[bool, Query(description="默认主动刷新无变更通知的 MCP 服务；false 仅读取已发布目录快照")] = True,
):
    if refresh:
        try:
            await owner.relist_servers_without_notifications()
        except McpCatalogRelistError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
    return _catalog_response(owner.management_snapshot(), service, request_id, check_errors=not refresh)


def _catalog_response(snapshot: McpManagementSnapshot, service: McpConnectionService, request_id: str, *, check_errors: bool = False) -> McpServerListResponseDTO:
    if check_errors:
        errors = [server.last_relist_error for server in snapshot.servers if server.last_relist_error]
        if errors:
            raise HTTPException(status_code=503, detail="; ".join(errors))
    servers = [
        McpServerDTO(
            server_id=server.server_id,
            display_name=server.display_name,
            registration_id=server.registration_id,
            persistent=server.persistent,
            created_by=server.created_by,
            available_actions=list(server.available_actions),
            definition=server.definition,
            transport="streamable_http",
            enabled=server.enabled,
            status=server.status,
            connection_ref=server.connection_ref,
            service=server.service,
            unavailable_reason=server.unavailable_reason,
            tools=[
                McpToolDTO(
                    tool_id=tool.tool_id,
                    server_id=tool.server_id,
                    remote_name=tool.remote_name,
                    description=tool.description,
                )
                for tool in server.tools
            ],
        )
        for server in snapshot.servers
    ]
    return McpServerListResponseDTO(
        data=servers, request_id=request_id, target=_target(service),
        catalog_revision=snapshot.catalog_revision, catalog_generation=snapshot.catalog_generation,
    )


@router.get("/events", response_class=StreamingResponse, responses=event_responses(
    "MCP 目录、连接操作基线与单连接变更",
    {"servers": McpServerListResponseDTO, "operations": McpConnectionOperationListResponseDTO,
     "operation": McpConnectionOperationResponseDTO},
))
@http_operation("workspace", "subscribe")
async def mcp_events(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
):
    return StreamingResponse(_stream_mcp_events(service, request_id), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


async def _stream_mcp_events(service: McpConnectionService, request_id: str):
    target = _target(service)
    async with aclosing(stream_events_with_heartbeat(
        service.changes(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
    )) as changes:
        async for change in changes:
            if isinstance(change, str):
                yield change
            elif isinstance(change, McpManagementSnapshot):
                yield encode_event("servers", _catalog_response(change, service, request_id))
            elif isinstance(change, McpConnectionOperationDTO):
                yield encode_event("operation", McpConnectionOperationResponseDTO(data=change, request_id=request_id, target=target))
            else:
                yield encode_event("operations", McpConnectionOperationListResponseDTO(data=change, request_id=request_id, target=target))


@contextmanager
def _connection_errors():
    try:
        yield
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (ConfigConflictError, PermissionError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValidationError:
        raise
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except TimeoutError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@router.post("/registrations/preview", response_model=McpRegistrationResponseDTO)
@http_operation("workspace", "write")
async def preview_registration(
    body: McpRegistrationRequestDTO,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
):
    target = _target(service)
    with _connection_errors():
        data = await service.registrations.preview(body, target)
        return McpRegistrationResponseDTO(data=data, request_id=request_id, target=target)


@router.post("/registrations", response_model=McpRegistrationResponseDTO)
@http_operation("workspace", "write")
async def submit_registration(
    body: McpRegistrationRequestDTO,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
):
    target = _target(service)
    with _connection_errors():
        data = await service.registrations.submit(body, target)
        return McpRegistrationResponseDTO(data=data, request_id=request_id, target=target)


@router.get("/registrations/{operation_id}", response_model=McpRegistrationResponseDTO)
@http_operation("workspace", "receipt")
async def registration_receipt(
    operation_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
):
    target = _target(service)
    with _connection_errors():
        data = service.registrations.receipt(operation_id, target)
        return McpRegistrationResponseDTO(data=data, request_id=request_id, target=target)


@router.get("/connection-operations", response_model=McpConnectionOperationListResponseDTO)
@http_operation("workspace", "read")
async def list_connection_operations(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
):
    return McpConnectionOperationListResponseDTO(data=service.list_operations(), request_id=request_id, target=_target(service))


@router.post("/connection-operations", response_model=McpConnectionOperationResponseDTO)
@http_operation("workspace", "write")
async def create_connection_operation(
    body: McpConnectionRequestDTO,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
):
    with _connection_errors():
        return McpConnectionOperationResponseDTO(data=await service.submit(body), request_id=request_id, target=_target(service))


@router.get("/connection-operations/{operation_id}", response_model=McpConnectionOperationResponseDTO)
@http_operation("workspace", "read")
async def get_connection_operation(
    operation_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
    wait_timeout_ms: Annotated[int, Query(ge=0, le=5000)] = 0,
):
    with _connection_errors():
        return McpConnectionOperationResponseDTO(
            data=await service.status(operation_id, wait_timeout_ms=wait_timeout_ms), request_id=request_id, target=_target(service),
        )


@router.post("/connection-operations/{operation_id}/cancel", response_model=McpConnectionOperationResponseDTO)
@http_operation("workspace", "write")
async def cancel_connection_operation(
    operation_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
):
    with _connection_errors():
        return McpConnectionOperationResponseDTO(data=await service.cancel(operation_id), request_id=request_id, target=_target(service))


@router.get("/connection-operations/{operation_id}/authorization", response_model=McpAuthorizationResponseDTO)
@http_operation("workspace", "read")
async def get_connection_authorization(
    operation_id: str,
    response: Response,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
):
    response.headers["Cache-Control"] = "no-store"
    with _connection_errors():
        return McpAuthorizationResponseDTO(data=service.authorization(operation_id), request_id=request_id, target=_target(service))


@router.post("/connection-operations/{operation_id}/callback", response_model=McpConnectionOperationResponseDTO)
@http_operation("workspace", "write")
async def complete_connection_authorization(
    operation_id: str,
    body: McpAuthorizationCallbackDTO,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[McpConnectionService, Depends(get_mcp_connection_service)],
):
    with _connection_errors():
        return McpConnectionOperationResponseDTO(
            data=service.complete_authorization(operation_id, code=body.code, state=body.state), request_id=request_id, target=_target(service),
        )
