"""原 Gateway 日志管理的具名正文查询与原行定位入口。"""

import asyncio
from contextlib import ExitStack, aclosing
from time import time
from typing import Annotated

import httpx
from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.core.failures import failure_detail
from app.core.search_deadline import bounded_seconds
from app.gateway.auth import (
    GatewayAuthContext,
    verify_federation_token,
    verify_gateway_access,
    verify_gateway_token,
)
from app.gateway.control.diagnostic_log_transport import read_diagnostic_log_target
from app.gateway.control.diagnostic_logs import (
    diagnostic_log_position,
    locate_diagnostic_log,
    query_diagnostic_logs,
    read_diagnostic_log_history,
)
from app.gateway.diagnostics import collect_gateway_log_catalog
from app.gateway.proxy_upstream import parse_target_gateway_id
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.registry.remote import GatewayRouteConflict, RemoteGatewayUnavailable
from app.gateway.routes._shared import get_registry
from app.gateway.runtime.log_query import RuntimeLogQueryError
from app.gateway.server.management_routes import (
    management_gateway_route,
    remote_management_stream,
    wait_for_remote_read,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.protocol.http_operations import http_operation
from app.schemas.gateway.diagnostics import (
    GatewayDiagnosticLogDTO,
    GatewayDiagnosticLogHistoryRequest,
    GatewayDiagnosticLogLocateRequest,
    GatewayDiagnosticLogLocationDTO,
    GatewayDiagnosticLogQueryRequest,
    GatewayDiagnosticLogQueryResultDTO,
    GatewayDiagnosticLogWindowDTO,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import SseErrorDTO, event_responses

router = APIRouter(tags=["gateway-diagnostics"])
HISTORY_RESPONSE_BYTES = 512 * 1024


@router.get("/api/gateway/diagnostics/logs", response_model=APIResponse[list[GatewayDiagnosticLogDTO]])
@http_operation("gateway", "read")
async def list_logs(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    request_id: Annotated[str, Depends(get_request_id)],
    target_gateway_id: Annotated[str | None, Header(alias=TARGET_GATEWAY_ID_HEADER)] = None,
    gateway_connection_id: str | None = None, workspace_id: str | None = None, log_id: str | None = None,
):
    try:
        with ExitStack() as references:
            route = await management_gateway_route(
                references,
                request,
                gateway_id=parse_target_gateway_id(target_gateway_id) or registry.gateway_id,
                gateway_connection_id=gateway_connection_id,
                auth=auth,
            )
            if route is not None:
                async with route.response_budget():
                    response = await request.app.state.http_client.get(route.base_url + request.url.path,
                        params={key: value for key, value in request.query_params.items() if key != "gateway_connection_id"}, headers=route.headers)
                if response.status_code in (401, 403):
                    raise HTTPException(response.status_code, "目标 Gateway 拒绝读取运行日志")
                response.raise_for_status()
                return APIResponse[list[GatewayDiagnosticLogDTO]].model_validate(response.json())
            _, logs = await collect_gateway_log_catalog(registry, workspace_id=workspace_id, log_id=log_id)
            return APIResponse(data=logs, request_id=request_id)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/api/gateway/diagnostics/logs/stream", response_class=StreamingResponse, responses=event_responses(
    "选中日志的有界快照与追加内容", {"snapshot": GatewayDiagnosticLogDTO, "append": GatewayDiagnosticLogDTO, "error": SseErrorDTO},
    models={model.__name__: model for model in (GatewayDiagnosticLogDTO, SseErrorDTO)},
))
@http_operation("gateway", "subscribe")
async def stream_log(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    log_id: str,
    target_gateway_id: Annotated[str | None, Header(alias=TARGET_GATEWAY_ID_HEADER)] = None,
    gateway_connection_id: str | None = None, workspace_id: str | None = None,
):
    gateway_id = parse_target_gateway_id(target_gateway_id) or registry.gateway_id

    try:
        remote = await remote_management_stream(
            request, gateway_id=gateway_id, gateway_connection_id=gateway_connection_id, auth=auth,
        )
        if remote is not None:
            return remote
        candidates, descriptors = await collect_gateway_log_catalog(registry, workspace_id=workspace_id, log_id=log_id)
        candidate = next(item for item in candidates if item.log_id == log_id)
        descriptor = next(item for item in descriptors if item.log_id == log_id)
        if candidate.log_path is None:
            raise LookupError(descriptor.error or "所选日志不属于当前 Gateway")
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error

    async def events():
        async with aclosing(stream_events_with_heartbeat(
            request.app.state.runtime_log_streams.stream(candidate.log_path),
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as source:
            async for chunk in source:
                if isinstance(chunk, str):
                    yield chunk
                else:
                    position = diagnostic_log_position(
                        chunk.window, chunk.observation_id, gateway_id=gateway_id,
                        log_id=log_id, workspace_id=descriptor.workspace_id,
                    ) if chunk.window is not None else None
                    data = descriptor.model_copy(update={"tail": chunk.text, "size_bytes": chunk.size,
                        "updated_at": chunk.updated_at, "truncated": chunk.truncated,
                        "line_count": len(chunk.text.splitlines()), "status": "available" if chunk.size else "empty",
                        "error": None, "position": position})
                    yield encode_event(chunk.mode, data)

    return StreamingResponse(events(), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


def diagnostic_log_http_error(error: RuntimeLogQueryError) -> HTTPException:
    status = 400 if error.code.startswith("invalid_runtime_log") else 409
    if error.code == "delivery_limit":
        status = 413
    elif error.code == "invalid_response":
        status = 502
    if error.http_status is not None:
        status = error.http_status
    detail: dict[str, object] = {"owner": "runtime_log", "code": error.code, "reason": error.reason, "message": str(error)}
    if error.retryable:
        detail["retryable"] = True
    if error.requery:
        detail["requery"] = True
    return HTTPException(status, detail=detail)


async def _read_log(
    request: Request, registry: GatewayWorkspaceRegistry, request_id: str,
    payload: GatewayDiagnosticLogQueryRequest | GatewayDiagnosticLogLocateRequest | GatewayDiagnosticLogHistoryRequest,
    gateway_id: str, connection_id: str | None,
):
    # 联邦搜索已由范围调度器逐分支准入。只有具名管理请求在这里等候，不占用搜索名额。
    try:
        deadline = None
        if gateway_id != registry.gateway_id:
            limit = bounded_seconds(15, payload.deadline_at if isinstance(payload, GatewayDiagnosticLogQueryRequest) else None, utc_now=time())
            deadline = await wait_for_remote_read(request, gateway_id=gateway_id, connection_id=connection_id, limit=limit)
        bounded = isinstance(payload, GatewayDiagnosticLogHistoryRequest) or (
            isinstance(payload, GatewayDiagnosticLogLocateRequest) and payload.include_context
        )
        async with asyncio.timeout_at(deadline):
            result = await read_diagnostic_log_target(
                registry, payload, gateway_id=gateway_id, request_id=request_id, gateway_connection_id=connection_id,
                **({"max_bytes": HISTORY_RESPONSE_BYTES} if bounded else {}),
            )
        return APIResponse(data=result, request_id=request_id)
    except RuntimeLogQueryError as error:
        raise diagnostic_log_http_error(error) from error
    except GatewayRouteConflict as error:
        raise HTTPException(409, str(error)) from error
    except RemoteGatewayUnavailable as error:
        raise HTTPException(503, str(error)) from error
    except (TimeoutError, httpx.TimeoutException) as error:
        raise HTTPException(504, "目标 Gateway 日志读取超时") from error
    except LookupError as error:
        raise HTTPException(404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error
    except (httpx.HTTPStatusError, httpx.RequestError) as error:
        raise HTTPException(502, detail=failure_detail(error, stage="diagnostics_request", label="目标 Gateway 日志读取失败")) from error


@router.post("/api/gateway/diagnostics/query", response_model=APIResponse[GatewayDiagnosticLogQueryResultDTO])
@http_operation("gateway", "read")
async def query_logs(
    payload: GatewayDiagnosticLogQueryRequest, request: Request,
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    target_gateway_id: Annotated[str | None, Header(alias=TARGET_GATEWAY_ID_HEADER)] = None,
    gateway_connection_id: Annotated[str | None, Query()] = None,
):
    return await _read_log(request, registry, request_id, payload,
                           parse_target_gateway_id(target_gateway_id) or registry.gateway_id, gateway_connection_id)


@router.post("/api/gateway/diagnostics/locate", response_model=APIResponse[GatewayDiagnosticLogLocationDTO])
@http_operation("gateway", "read")
async def locate_log(
    payload: GatewayDiagnosticLogLocateRequest, request: Request,
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    gateway_connection_id: Annotated[str | None, Query()] = None,
):
    return await _read_log(request, registry, request_id, payload,
                           payload.reference.gateway_id, gateway_connection_id)


@router.post("/api/gateway/diagnostics/logs/history", response_model=APIResponse[GatewayDiagnosticLogWindowDTO])
@http_operation("gateway", "read")
async def history_log(
    payload: GatewayDiagnosticLogHistoryRequest, request: Request,
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    target_gateway_id: Annotated[str | None, Header(alias=TARGET_GATEWAY_ID_HEADER)] = None,
    gateway_connection_id: Annotated[str | None, Query()] = None,
):
    return await _read_log(request, registry, request_id, payload,
                           parse_target_gateway_id(target_gateway_id) or registry.gateway_id, gateway_connection_id)


@router.post("/api/gateway/federation/diagnostics/query", response_model=APIResponse[GatewayDiagnosticLogQueryResultDTO])
@http_operation("local", "read")
async def federation_query_logs(
    payload: GatewayDiagnosticLogQueryRequest, request: Request,
    _: Annotated[object, Depends(verify_federation_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
):
    try:
        result = await query_diagnostic_logs(registry, payload, gateway_id=request.app.state.gateway_id)
    except RuntimeLogQueryError as error:
        raise diagnostic_log_http_error(error) from error
    except LookupError as error:
        raise HTTPException(404, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/api/gateway/federation/diagnostics/locate", response_model=APIResponse[GatewayDiagnosticLogLocationDTO])
@http_operation("local", "read")
async def federation_locate_log(
    payload: GatewayDiagnosticLogLocateRequest, request: Request,
    _: Annotated[object, Depends(verify_federation_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
):
    try:
        result = await locate_diagnostic_log(registry, payload, gateway_id=request.app.state.gateway_id)
    except RuntimeLogQueryError as error:
        raise diagnostic_log_http_error(error) from error
    except LookupError as error:
        raise HTTPException(404, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/api/gateway/federation/diagnostics/logs/history", response_model=APIResponse[GatewayDiagnosticLogWindowDTO])
@http_operation("local", "read")
async def federation_history_log(
    payload: GatewayDiagnosticLogHistoryRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_federation_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
):
    try:
        result = await read_diagnostic_log_history(registry, payload, gateway_id=request.app.state.gateway_id)
    except RuntimeLogQueryError as error:
        raise diagnostic_log_http_error(error) from error
    except LookupError as error:
        raise HTTPException(404, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)
