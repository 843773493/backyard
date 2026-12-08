"""原 Gateway 日志管理的具名正文查询与原行定位入口。"""

from contextlib import ExitStack, aclosing
from typing import Annotated
from urllib.parse import urlencode

import httpx
from boxteam_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.core.failures import failure_detail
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
from app.gateway.federation.policy import (
    federation_capability_allowed,
    require_federation_capability,
)
from app.gateway.proxy_upstream import (
    ProxyStreamingResponse,
    UpstreamResponseBody,
    budgeted_realtime_response,
    forward_realtime_body,
    parse_target_gateway_id,
    send_upstream_request,
)
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes._shared import get_registry
from app.gateway.runtime.log_query import RuntimeLogQueryError
from app.gateway.server.management_routes import management_gateway_route
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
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
async def list_logs(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    request_id: Annotated[str, Depends(get_request_id)],
    target_gateway_id: Annotated[str | None, Header(alias=TARGET_GATEWAY_ID_HEADER)] = None,
    gateway_connection_id: str | None = None, workspace_id: str | None = None, log_id: str | None = None,
):
    require_federation_capability(request, auth, "read")
    try:
        with management_gateway_route(request, gateway_id=parse_target_gateway_id(target_gateway_id) or registry.gateway_id,
                                      gateway_connection_id=gateway_connection_id, auth=auth) as route:
            if route is not None:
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
async def stream_log(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    log_id: str,
    target_gateway_id: Annotated[str | None, Header(alias=TARGET_GATEWAY_ID_HEADER)] = None,
    gateway_connection_id: str | None = None, workspace_id: str | None = None,
):
    gateway_id = parse_target_gateway_id(target_gateway_id) or registry.gateway_id
    require_federation_capability(request, auth, "read")

    with ExitStack() as references:
        route = references.enter_context(management_gateway_route(request, gateway_id=gateway_id,
            gateway_connection_id=gateway_connection_id, auth=auth))
        if route is not None:
            params = urlencode({key: value for key, value in request.query_params.items() if key != "gateway_connection_id"})
            client = request.app.state.streaming_http_client
            response = await send_upstream_request(client,
                client.build_request("GET", route.base_url + request.url.path + "?" + params,
                                     headers={**route.headers, "Accept-Encoding": "identity"}))
            body = UpstreamResponseBody(response, on_close=references.pop_all().close)
            try:
                response = await budgeted_realtime_response(response)
                if not response.is_success:
                    raise HTTPException(response.status_code, "目标 Gateway 拒绝或无法提供运行日志流")
                if response.headers.get("content-type", "").partition(";")[0] != "application/x-ndjson":
                    raise HTTPException(422, "运行日志上游必须返回 NDJSON")
                return ProxyStreamingResponse(forward_realtime_body(body), media_type="application/x-ndjson",
                    headers=EVENT_NO_CACHE_HEADERS, stopped=route.stopped, close=body.aclose)
            except BaseException:
                await body.aclose()
                raise

    async def events():
        candidates, descriptors = await collect_gateway_log_catalog(registry, workspace_id=workspace_id, log_id=log_id)
        candidate = next(item for item in candidates if item.log_id == log_id)
        descriptor = next(item for item in descriptors if item.log_id == log_id)
        if candidate.log_path is None:
            raise LookupError(descriptor.error or "所选日志不属于当前 Gateway")
        async with aclosing(stream_events_with_heartbeat(
            request.app.state.runtime_log_streams.stream(candidate.log_path),
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as source:
            async for chunk in source:
                if not federation_capability_allowed(request, auth, "read"):
                    # 正常结束流。原实时入口重订阅时会收到明确的 403。
                    return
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
    return HTTPException(status, detail={"owner": "runtime_log", "code": error.code, "reason": error.reason, "message": str(error)})


@router.post("/api/gateway/diagnostics/query", response_model=APIResponse[GatewayDiagnosticLogQueryResultDTO])
async def query_logs(
    payload: GatewayDiagnosticLogQueryRequest, request: Request,
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    target_gateway_id: Annotated[str | None, Header(alias=TARGET_GATEWAY_ID_HEADER)] = None,
    gateway_connection_id: Annotated[str | None, Query()] = None,
):
    try:
        result = await read_diagnostic_log_target(registry, payload, gateway_id=parse_target_gateway_id(target_gateway_id) or request.app.state.gateway_id,
                                                request_id=request_id, gateway_connection_id=gateway_connection_id)
    except RuntimeLogQueryError as error:
        raise diagnostic_log_http_error(error) from error
    except LookupError as error:
        raise HTTPException(404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error
    except (httpx.HTTPStatusError, httpx.RequestError) as error:
        raise HTTPException(502, detail=failure_detail(error, stage="diagnostics_request", label="目标 Gateway 日志查询失败")) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/api/gateway/diagnostics/locate", response_model=APIResponse[GatewayDiagnosticLogLocationDTO])
async def locate_log(
    payload: GatewayDiagnosticLogLocateRequest,
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    gateway_connection_id: Annotated[str | None, Query()] = None,
):
    try:
        result = await read_diagnostic_log_target(registry, payload, gateway_id=payload.reference.gateway_id,
                                                 request_id=request_id, gateway_connection_id=gateway_connection_id,
                                                 **({"max_bytes": HISTORY_RESPONSE_BYTES} if payload.include_context else {}))
    except RuntimeLogQueryError as error:
        raise diagnostic_log_http_error(error) from error
    except LookupError as error:
        raise HTTPException(404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error
    except (httpx.HTTPStatusError, httpx.RequestError) as error:
        raise HTTPException(502, detail=failure_detail(error, stage="diagnostics_request", label="目标 Gateway 日志定位失败")) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/api/gateway/diagnostics/logs/history", response_model=APIResponse[GatewayDiagnosticLogWindowDTO])
async def history_log(
    payload: GatewayDiagnosticLogHistoryRequest, request: Request,
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    target_gateway_id: Annotated[str | None, Header(alias=TARGET_GATEWAY_ID_HEADER)] = None,
    gateway_connection_id: Annotated[str | None, Query()] = None,
):
    try:
        gateway_id = parse_target_gateway_id(target_gateway_id) or request.app.state.gateway_id
        result = await read_diagnostic_log_target(
            registry, payload, gateway_id=gateway_id, request_id=request_id,
            gateway_connection_id=gateway_connection_id, max_bytes=HISTORY_RESPONSE_BYTES,
        )
    except RuntimeLogQueryError as error:
        raise diagnostic_log_http_error(error) from error
    except LookupError as error:
        raise HTTPException(404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error
    except (httpx.HTTPStatusError, httpx.RequestError) as error:
        raise HTTPException(502, detail=failure_detail(error, stage="diagnostics_request", label="目标 Gateway 日志翻页失败")) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/api/gateway/federation/diagnostics/query", response_model=APIResponse[GatewayDiagnosticLogQueryResultDTO])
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
async def federation_history_log(
    payload: GatewayDiagnosticLogHistoryRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_federation_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
):
    require_federation_capability(request, auth, "read")
    try:
        result = await read_diagnostic_log_history(registry, payload, gateway_id=request.app.state.gateway_id)
    except RuntimeLogQueryError as error:
        raise diagnostic_log_http_error(error) from error
    except LookupError as error:
        raise HTTPException(404, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)
