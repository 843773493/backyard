"""Gateway 通道完整快照、有限写操作及统一实时订阅。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import ExitStack
from typing import Annotated, TypeVar

import httpx
from backyard_plugin_sdk.http import get_request_id, verify_local_control_request
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_access,
    verify_gateway_token,
)
from app.gateway.channels.service import ChannelService
from app.gateway.proxy_upstream import (
    UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
    UpstreamResponseBody,
    budgeted_realtime_response,
    forward_realtime_body,
    send_upstream_request,
)
from app.gateway.server.management_routes import (
    check_management_route,
    management_gateway_route,
)
from app.gateway.server.service_plugin_proxy import plugin_events_response
from app.gateway.server.service_plugins import relay_http_error
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_MEDIA_TYPE,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.gateway.channels import (
    ChannelAccountMutationRequest,
    ChannelBindingMutationRequest,
    ChannelGatewayTarget,
    ChannelMessageSendRequest,
    ChannelRegistrationFlowRequest,
    ChannelRegistrationReceiptDTO,
    ChannelSnapshotDTO,
    ChannelSnapshotRequest,
    ChannelThreadContextRequest,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import event_responses
from app.services.infrastructure.config.state import ConfigConflictError

router = APIRouter()


def channel_service(request: Request) -> ChannelService:
    value = getattr(request.app.state, "channel_service", None)
    if not isinstance(value, ChannelService):
        raise TypeError("Gateway 通道 owner 尚未初始化")
    return value


async def _relay(
    request: Request,
    target: ChannelGatewayTarget,
    auth: GatewayAuthContext,
) -> httpx.Response | None:
    try:
        with ExitStack() as references:
            route = await management_gateway_route(
                references,
                request,
                gateway_id=target.gateway_id,
                gateway_connection_id=target.gateway_connection_id,
                auth=auth,
            )
            if route is None:
                return None
            body = await request.json()
            nested = body.get("target") if isinstance(body, dict) else None
            if not isinstance(nested, dict):
                raise HTTPException(422, "通道请求缺少目标 Gateway")
            nested.pop("gateway_connection_id", None)
            async with route.response_budget():
                response = await request.app.state.http_client.post(
                    route.base_url + request.url.path,
                    json=body,
                    headers=route.headers,
                )
            check_management_route(request, route)
            return response
    except LookupError as error:
        raise _channel_error(error) from error


_ChannelResponse = TypeVar("_ChannelResponse", ChannelSnapshotDTO, ChannelRegistrationReceiptDTO)


def _remote_result(
    response: httpx.Response,
    *,
    target: ChannelGatewayTarget,
    request_id: str,
    response_type: type[_ChannelResponse],
) -> APIResponse[_ChannelResponse]:
    if response.is_error:
        raise relay_http_error(response, gateway_id=target.gateway_id, request_id=request_id)
    try:
        result = APIResponse[response_type].model_validate_json(response.content)
    except ValueError as error:
        raise HTTPException(502, "远端通道响应不符合当前协议版本") from error
    data = result.data
    snapshot = data.snapshot if isinstance(data, ChannelRegistrationReceiptDTO) else data
    if (
        snapshot is None
        or result.request_id != request_id
        or snapshot.gateway_id != target.gateway_id
    ):
        raise HTTPException(502, "远端通道快照的 request_id 或 Gateway 归属不匹配")
    return result


def _channel_error(error: Exception) -> HTTPException:
    if isinstance(error, (ConfigConflictError, LookupError, RuntimeError, httpx.HTTPError)):
        return HTTPException(409, str(error))
    return HTTPException(422, str(error))


@router.post(
    "/api/gateway/channels/snapshot",
    response_model=APIResponse[ChannelSnapshotDTO],
)
@http_operation("gateway", "read")
async def snapshot(
    payload: ChannelSnapshotRequest,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    service: Annotated[ChannelService, Depends(channel_service)],
) -> APIResponse[ChannelSnapshotDTO]:
    remote = await _relay(request, payload.target, auth)
    if remote is not None:
        return _remote_result(
            remote,
            target=payload.target,
            request_id=get_request_id(request),
            response_type=ChannelSnapshotDTO,
        )
    return APIResponse(data=await service.snapshot(), request_id=get_request_id(request))


@router.post(
    "/api/gateway/channels/registration-flows",
    response_model=APIResponse[ChannelRegistrationReceiptDTO],
)
@http_operation("gateway", "write")
async def registration_flows(
    payload: ChannelRegistrationFlowRequest,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    service: Annotated[ChannelService, Depends(channel_service)],
) -> APIResponse[ChannelRegistrationReceiptDTO]:
    remote = await _relay(request, payload.target, auth)
    if remote is not None:
        receipt = _remote_result(
            remote,
            target=payload.target,
            request_id=get_request_id(request),
            response_type=ChannelRegistrationReceiptDTO,
        )
        if payload.flow_id is not None and (
            receipt.data is None or receipt.data.flow_id != payload.flow_id
        ):
            raise HTTPException(502, "远端通道注册回执不属于本次流程")
        return receipt
    try:
        result = await service.registration(payload)
    except (ConfigConflictError, LookupError, RuntimeError, ValueError, httpx.HTTPError) as error:
        raise _channel_error(error) from error
    return APIResponse(data=result, request_id=get_request_id(request))


@router.post(
    "/api/gateway/channels/accounts",
    response_model=APIResponse[ChannelSnapshotDTO],
)
@http_operation("gateway", "write")
async def accounts(
    payload: ChannelAccountMutationRequest,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    service: Annotated[ChannelService, Depends(channel_service)],
) -> APIResponse[ChannelSnapshotDTO]:
    remote = await _relay(request, payload.target, auth)
    if remote is not None:
        return _remote_result(
            remote,
            target=payload.target,
            request_id=get_request_id(request),
            response_type=ChannelSnapshotDTO,
        )
    try:
        result = await service.mutate_account(payload)
    except (ConfigConflictError, LookupError, RuntimeError, ValueError, httpx.HTTPError) as error:
        raise _channel_error(error) from error
    return APIResponse(data=result, request_id=get_request_id(request))


@router.post(
    "/api/gateway/channels/bindings",
    response_model=APIResponse[ChannelSnapshotDTO],
)
@http_operation("gateway", "write")
async def bindings(
    payload: ChannelBindingMutationRequest,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    service: Annotated[ChannelService, Depends(channel_service)],
) -> APIResponse[ChannelSnapshotDTO]:
    remote = await _relay(request, payload.target, auth)
    if remote is not None:
        return _remote_result(
            remote,
            target=payload.target,
            request_id=get_request_id(request),
            response_type=ChannelSnapshotDTO,
        )
    try:
        result = await service.mutate_binding(payload, request_id=get_request_id(request))
    except (ConfigConflictError, LookupError, RuntimeError, ValueError, httpx.HTTPError) as error:
        raise _channel_error(error) from error
    return APIResponse(data=result, request_id=get_request_id(request))


@router.post(
    "/api/gateway/channels/events",
    response_class=StreamingResponse,
    responses=event_responses("目标 Gateway 的完整通道快照", {"snapshot": ChannelSnapshotDTO}),
)
@http_operation("gateway", "subscribe")
async def events(
    payload: ChannelSnapshotRequest,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    service: Annotated[ChannelService, Depends(channel_service)],
) -> StreamingResponse:
    references = ExitStack()
    body: UpstreamResponseBody | None = None
    handed_off = False
    try:
        route = await management_gateway_route(
            references,
            request,
            gateway_id=payload.target.gateway_id,
            gateway_connection_id=payload.target.gateway_connection_id,
            auth=auth,
        )
        if route is None:
            stopped = asyncio.Event()

            async def frames() -> AsyncIterator[str]:
                while not stopped.is_set():
                    changed = service.changed
                    yield encode_event("snapshot", await service.snapshot())
                    await changed.wait()

            source = stream_events_with_heartbeat(
                frames(),
                heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
                close_source_on_exit=True,
            )
        else:
            client = request.app.state.streaming_http_client
            content = payload.model_dump(mode="json")
            content["target"].pop("gateway_connection_id", None)
            upstream = client.build_request(
                "POST",
                route.base_url + request.url.path,
                headers={**route.headers, "Accept-Encoding": "identity"},
                json=content,
                timeout=None,
            )
            response = await send_upstream_request(
                client,
                upstream,
                response_headers_timeout_seconds=UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
            )
            body = UpstreamResponseBody(response)
            response = await budgeted_realtime_response(response)
            if not response.is_success:
                raise relay_http_error(
                    response,
                    gateway_id=payload.target.gateway_id,
                    request_id=get_request_id(request),
                )
            if (
                response.headers.get("X-Request-ID") != get_request_id(request)
                or response.headers.get("content-type", "").split(";", 1)[0]
                != "application/x-ndjson"
            ):
                raise ValueError("远端通道事件流的请求身份或协议不符")
            source, stopped = forward_realtime_body(body), route.stopped
        result = plugin_events_response(
            source,
            stopped=stopped,
            close=references.close,
            body=body,
        )
        handed_off = True
        return result
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    finally:
        if not handed_off:
            try:
                if body is not None:
                    await body.aclose()
            finally:
                references.close()


__all__ = ["router"]


@router.post("/api/gateway/internal/channels/context", include_in_schema=False,
             dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "read")
async def thread_context(payload: ChannelThreadContextRequest, request: Request,
                         service: Annotated[ChannelService, Depends(channel_service)]):
    try:
        result = service.thread_context(payload)
    except (ValueError, ConfigConflictError) as error:
        raise _channel_error(error) from error
    if request.headers.get("accept") != EVENT_MEDIA_TYPE:
        return APIResponse(data=result, request_id=get_request_id(request))

    # 首次读取与取得通知句柄之间没有 await，首帧发出前发生的变化也不会丢失。
    initial_change = service.changed

    async def bindings() -> AsyncIterator[str]:
        previous, changed = result, initial_change
        yield encode_event("bindings", previous)
        while True:
            await changed.wait()
            changed = service.changed
            current = service.thread_context(payload)
            if current != previous:
                yield encode_event("bindings", current)
                previous = current

    return StreamingResponse(stream_events_with_heartbeat(
        bindings(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
    ), media_type=EVENT_MEDIA_TYPE, headers=EVENT_NO_CACHE_HEADERS)


@router.post("/api/gateway/internal/channels/send", include_in_schema=False,
             dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "write")
async def send_message(payload: ChannelMessageSendRequest, request: Request,
                       service: Annotated[ChannelService, Depends(channel_service)]):
    operation = asyncio.create_task(service.send_message(payload))
    async def cancel_on_disconnect():
        while (await request.receive())["type"] != "http.disconnect":
            pass
        operation.cancel()
    disconnected = asyncio.create_task(cancel_on_disconnect())
    try:
        result = await operation
    except (ValueError, ConfigConflictError) as error:
        raise HTTPException(409, detail={"message": str(error),
            "context": service.thread_context(payload).model_dump(mode="json")}) from error
    finally:
        disconnected.cancel()
        await asyncio.gather(disconnected, return_exceptions=True)
    return APIResponse(data=result, request_id=get_request_id(request))


@router.post("/api/gateway/internal/channels/release-source", include_in_schema=False,
             dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "write")
async def release_source(payload: ChannelThreadContextRequest, request: Request,
                         service: Annotated[ChannelService, Depends(channel_service)]):
    result = service.thread_context(payload)
    service.state.release_source(payload)
    return APIResponse(data=result, request_id=get_request_id(request))
