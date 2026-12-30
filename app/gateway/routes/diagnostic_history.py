"""读取显式目标的运行历史。实时连接只订阅当前页，翻页固定原时间窗。"""

from contextlib import ExitStack, aclosing
from time import time_ns
from typing import Annotated

import httpx
from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.core.failures import failure_detail
from app.gateway.auth import GatewayAuthContext, verify_gateway_access
from app.gateway.server.management_routes import (
    check_management_route,
    management_gateway_route,
    remote_management_stream,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_MEDIA_TYPE,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalGatewayId
from app.schemas.gateway.diagnostics import (
    GatewayDiagnosticHistoryDTO,
    GatewayDiagnosticHistoryQuery,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import event_responses

router = APIRouter(prefix="/api/gateway/diagnostics", tags=["gateway-diagnostics"])


async def _page(request: Request, query: GatewayDiagnosticHistoryQuery) -> GatewayDiagnosticHistoryDTO:
    end_ms = query.end_ms or time_ns() // 1_000_000
    start_ms = max(0, end_ms - query.window_ms)
    result = await request.app.state.diagnostic_history.query(
        kind=query.kind, start_ms=start_ms, end_ms=end_ms, instance_id=query.instance_id,
        offset=query.offset, limit=query.limit,
    )
    page = {"resources": [], "http": [], "events": [], **result}
    page[query.kind] = page.pop("items")
    return GatewayDiagnosticHistoryDTO(
        gateway_id=request.app.state.registry.gateway_id, start_ms=start_ms, end_ms=end_ms, **page,
    )


@router.get("/history", response_model=APIResponse[GatewayDiagnosticHistoryDTO])
@http_operation("gateway", "read")
async def diagnostic_history(
    request: Request,
    query: Annotated[GatewayDiagnosticHistoryQuery, Query()],
    gateway_id: Annotated[CanonicalGatewayId, Header(alias=TARGET_GATEWAY_ID_HEADER)],
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    try:
        with ExitStack() as references:
            route = await management_gateway_route(
                references,
                request,
                gateway_id=gateway_id,
                gateway_connection_id=query.gateway_connection_id,
                auth=auth,
            )
            if route is None:
                return APIResponse(data=await _page(request, query), request_id=request_id)
            async with route.response_budget():
                response = await request.app.state.http_client.get(
                    route.base_url + request.url.path, headers=route.headers,
                    params=query.model_dump(exclude_none=True, exclude={"gateway_connection_id"}),
                )
            check_management_route(request, route)
            if response.status_code in (401, 403):
                raise HTTPException(response.status_code, "目标 Gateway 拒绝读取运行历史")
            response.raise_for_status()
            try:
                page = APIResponse[GatewayDiagnosticHistoryDTO].model_validate_json(response.content)
            except ValidationError as error:
                raise HTTPException(502, "目标 Gateway 返回的运行历史格式无效") from error
            if page.data is None or page.data.gateway_id != gateway_id or page.request_id != request_id:
                raise HTTPException(502, "运行历史的目标或请求身份不匹配")
            return page
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValidationError:
        raise
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except httpx.HTTPError as error:
        raise HTTPException(502, failure_detail(error, stage="diagnostics_request", label="运行历史读取失败")) from error


@router.get("/history/stream", response_class=StreamingResponse, responses=event_responses(
    "目标 Gateway 运行历史当前页", {"snapshot": GatewayDiagnosticHistoryDTO},
    models={"GatewayDiagnosticHistoryDTO": GatewayDiagnosticHistoryDTO},
))
@http_operation("gateway", "subscribe")
async def stream_diagnostic_history(
    request: Request,
    query: Annotated[GatewayDiagnosticHistoryQuery, Query()],
    gateway_id: Annotated[CanonicalGatewayId, Header(alias=TARGET_GATEWAY_ID_HEADER)],
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
):
    try:
        remote = await remote_management_stream(
            request, gateway_id=gateway_id, gateway_connection_id=query.gateway_connection_id, auth=auth,
        )
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    if remote is not None:
        return remote

    async def events():
        async with aclosing(stream_events_with_heartbeat(
            request.app.state.diagnostic_history.updates(query.kind),
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as source:
            async for update in source:
                yield update if isinstance(update, str) else encode_event("snapshot", await _page(request, query))

    return StreamingResponse(events(), media_type=EVENT_MEDIA_TYPE, headers=EVENT_NO_CACHE_HEADERS)
