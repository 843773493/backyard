"""本入口工作台订阅、回执和本机受管工作区的定向请求。"""

from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.gateway.auth import verify_gateway_token
from app.gateway.routes._shared import get_registry
from app.gateway.server.client_actions import ClientActions
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_MEDIA_TYPE,
    EVENT_NO_CACHE_HEADERS,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.gateway.client_actions import (
    ClientActionDispatchDTO,
    ClientActionReadyDTO,
    ClientActionReplyDTO,
    ClientActionRequestDTO,
    ClientWindowDTO,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import event_responses

router = APIRouter(prefix="/api/gateway/client-actions", dependencies=[Depends(verify_gateway_token)])


def _actions(request: Request) -> ClientActions:
    return request.app.state.client_actions


@router.post("/events", response_class=StreamingResponse,
             responses=event_responses("工作台定向操作", {"ready": ClientActionReadyDTO, "action": ClientActionRequestDTO}))
@http_operation("local", "subscribe")
async def subscribe(window: ClientWindowDTO, actions: Annotated[ClientActions, Depends(_actions)]):
    return StreamingResponse(stream_events_with_heartbeat(
        actions.subscribe(window), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
    ), media_type=EVENT_MEDIA_TYPE, headers=EVENT_NO_CACHE_HEADERS)


@router.post("/reply", response_model=APIResponse[None])
@http_operation("local", "write")
async def reply(payload: ClientActionReplyDTO, actions: Annotated[ClientActions, Depends(_actions)],
                request_id: Annotated[str, Depends(get_request_id)]):
    try:
        actions.reply(payload)
    except PermissionError as error:
        raise HTTPException(403, detail=str(error)) from error
    return APIResponse(data=None, request_id=request_id)


@router.post("/dispatch", response_model=APIResponse[dict])
@http_operation("local", "write")
async def dispatch(request: Request, command: ClientActionDispatchDTO, actions: Annotated[ClientActions, Depends(_actions)],
                   request_id: Annotated[str, Depends(get_request_id)]):
    registry = get_registry(request)
    if (request.headers.get("origin") or request.headers.get("sec-fetch-site")
            or command.gateway_id != registry.gateway_id or not registry.has_target((command.gateway_id, command.workspace_id))):
        raise HTTPException(403, detail="只允许本机工作区后端访问所属入口的客户端")
    return APIResponse(data=await actions.dispatch(command), request_id=request_id)
