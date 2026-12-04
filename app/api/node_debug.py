from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from typing import Annotated

from boxteam_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.api.deps import get_node_debug_service, verify_local_token
from app.api.errors import forbidden_http_error, state_conflict_http_error
from app.api.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.core.async_channel import run_channel
from app.core.exceptions import ForbiddenError
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.trace_middleware import require_current_gateway_id
from app.schemas.canonical_params import (
    CanonicalSessionId,
    CanonicalThreadId,
    CanonicalWorkspaceId,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.node_debug import (
    NodeDebugActionRequest,
    NodeDebugCapabilitiesDTO,
    NodeDebugConfigurationActivateRequest,
    NodeDebugConfigurationCopyRequest,
    NodeDebugConfigurationCreateRequest,
    NodeDebugConfigurationDTO,
    NodeDebugConfigurationImportRequest,
    NodeDebugConfigurationUpdateRequest,
    NodeDebugDebuggerContributionsDTO,
    NodeDebugStartRequest,
    NodeDebugStateDTO,
)
from app.schemas.internal_v2.sse import event_responses
from app.services.infrastructure.node_debug.runtime_state import DebugDelivery
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.dap_protocol import (
    NodeDebugDAPSession,
)

# NodeDebug API 接收 Session-only 或显式 canonical SessionThread 身份；
# Session-only owner 由 NodeDebugService 从权威 catalog 解析 main thread。
# mutation 的 Session 生命周期准入（Session 存在且未删除）由统一 admission
# 执行，准入失败在此映射为 404，不从 API 层重复读取 Session。
router = APIRouter(prefix="/debug/node", tags=["node-debug"])

# 各入口共用同一异常闭集，与 _configuration_error 的判定分支一一对应。
_CONFIGURATION_ERRORS = (FileNotFoundError, ForbiddenError, TypeError, ValueError, RuntimeError)


@router.get("/events", response_class=StreamingResponse, responses=event_responses(
    "Node 调试状态快照", {"state": NodeDebugStateDTO}, models={"NodeDebugStateDTO": NodeDebugStateDTO},
))
async def node_debug_events(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId,
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    async def events():
        async with aclosing(stream_events_with_heartbeat(
            service.stream_state(session_id, thread_id),
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as source:
            async for state in source:
                if isinstance(state, str):
                    yield state
                else:
                    yield encode_event('state', state)
    return StreamingResponse(events(), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


@router.websocket("/runs/{run_id}/dap")
async def node_debug_dap(
    websocket: WebSocket,
    run_id: str,
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
) -> None:
    """将原 Debug UI 的 DAP 请求映射到同一 NodeDebugService run。"""

    query = websocket.query_params
    try:
        verify_local_token(websocket.headers.get("x-local-token"))
    except HTTPException:
        await websocket.close(code=1008, reason="invalid local token")
        return
    gateway_id = query.get("gateway_id")
    workspace_id = query.get("workspace_id")
    session_id = query.get("session_id")
    thread_id = query.get("thread_id")
    expected_gateway = websocket.headers.get("x-boxteam-gateway-id")
    expected_workspace = websocket.headers.get("x-boxteam-workspace-id")
    if (not gateway_id or gateway_id != expected_gateway or not workspace_id
            or workspace_id != expected_workspace or not session_id or not thread_id):
        await websocket.close(code=1008, reason="debug owner identity mismatch")
        return
    if service._workspace_id != workspace_id:
        await websocket.close(code=1008, reason="debug workspace owner unavailable")
        return
    runtime = service._runtimes.get((session_id, thread_id))
    if (runtime is None or runtime.run_id != run_id or runtime.debugger_binding is None
            or runtime.debugger_binding.gateway_id != gateway_id
            or runtime.debugger_binding.workspace_id != workspace_id):
        await websocket.close(code=1008, reason="debug run owner mismatch")
        return
    await websocket.accept()
    dap = NodeDebugDAPSession(service, runtime)
    queue = DebugDelivery()
    runtime.dap_subscribers.add(queue)
    sending = asyncio.Lock()

    async def send(message: dict[str, object]) -> None:
        async with asyncio.timeout(10):
            async with sending:
                await websocket.send_json(message)

    async def receive_requests() -> None:
        while True:
            message = json.loads(await websocket.receive_text())
            response = await dap.dispatch(message)
            await send(response)
            if isinstance(message, dict) and message.get("command") == "launch":
                await send(dap.event("initialized", {}))

    async def send_events() -> None:
        while True:
            dropped, event = await queue.read()
            if dropped:
                await send(dap.event("output", {"category": "console", "output": f"[调试输出缺口：省略 {dropped} 条]\n"}))
            if event is None:
                if queue.closed.is_set():
                    return
                continue
            name = event.get("event")
            body = event.get("body")
            if isinstance(name, str) and isinstance(body, dict):
                await send(dap.event(name, body))

    try:
        await run_channel(receive_requests(), send_events(), queue.closed.wait())
        if queue.closed.is_set():
            async with asyncio.timeout(2):
                await websocket.close(code=1013, reason="dap_observer_overloaded")
    except WebSocketDisconnect:
        return
    except TimeoutError:
        async with asyncio.timeout(2):
            await websocket.close(code=1013, reason="dap_observer_stalled")
    except (json.JSONDecodeError, TypeError, ValueError, RuntimeError) as error:
        if websocket.client_state.name == "CONNECTED":
            await websocket.send_json({"seq": dap._next_seq(), "type": "event", "event": "output",
                "body": {"category": "stderr", "output": f"DAP 请求失败：{error}\n"}})
            await websocket.close(code=1008, reason="invalid DAP request")
    finally:
        runtime.dap_subscribers.discard(queue)
        queue.close(discard=True)


@router.get(
    "/debugger-contributions",
    response_model=APIResponse[NodeDebugDebuggerContributionsDTO],
    summary="获取当前工作区已就绪的 Debug 插件声明",
)
async def get_node_debugger_contributions(
    workspace_id: CanonicalWorkspaceId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        result = await node_debug_service.get_debugger_contributions(
            workspace_id=workspace_id,
            gateway_id=require_current_gateway_id("Node Debug 调试器声明查询"),
            request_id=request_id,
        )
    except (TypeError, ValueError, RuntimeError, ConnectionError) as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


def _configuration_error(error: Exception) -> HTTPException:
    if isinstance(error, ValidationError):
        # 请求 DTO 已完成解析；内部结构损坏交统一诊断出口，不公开 input_value。
        raise error
    if isinstance(error, FileNotFoundError):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(error, KeyError):
        return HTTPException(
            status_code=404,
            detail=(
                f"调试目标不存在: {error.args[0]}"
                if error.args
                else "调试目标不存在"
            ),
        )
    if isinstance(error, (TypeError, ValueError)):
        return HTTPException(status_code=400, detail=str(error))
    if isinstance(error, ForbiddenError):
        return forbidden_http_error(error)
    return state_conflict_http_error(error)


@router.get(
    "/capabilities",
    response_model=APIResponse[NodeDebugCapabilitiesDTO],
    summary="获取源码调试能力和启动配置",
)
async def get_node_debug_capabilities(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    result = node_debug_service.get_capabilities()
    return APIResponse(data=result, request_id=request_id)


@router.get("", response_model=APIResponse[NodeDebugStateDTO], summary="获取 Node 源码调试状态")
async def get_node_debug_state(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
    thread_id: CanonicalThreadId | None = None,
):
    try:
        result = await node_debug_service.get_state(session_id, thread_id)
    except (FileNotFoundError, KeyError, SessionDeletionPendingError) as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/configurations",
    response_model=APIResponse[list[NodeDebugConfigurationDTO]],
    summary="列出当前会话的源码调试方案",
)
async def list_node_debug_configurations(
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
    thread_id: CanonicalThreadId | None = None,
):
    try:
        result = node_debug_service.list_configurations(session_id, thread_id)
    except KeyError as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/configurations/{configuration_id}",
    response_model=APIResponse[NodeDebugConfigurationDTO],
    summary="导出单个可移植源码调试方案",
)
async def get_node_debug_configuration(
    configuration_id: str,
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
    thread_id: CanonicalThreadId | None = None,
):
    try:
        result = node_debug_service.get_configuration(
            session_id, configuration_id, thread_id
        )
    except (*_CONFIGURATION_ERRORS, KeyError) as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/configurations",
    response_model=APIResponse[NodeDebugStateDTO],
    summary="创建源码调试方案",
)
async def create_node_debug_configuration(
    payload: NodeDebugConfigurationCreateRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        result = await node_debug_service.create_configuration(payload)
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.put(
    "/configurations/{configuration_id}",
    response_model=APIResponse[NodeDebugStateDTO],
    summary="更新源码调试方案",
)
async def update_node_debug_configuration(
    configuration_id: str,
    payload: NodeDebugConfigurationUpdateRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        result = await node_debug_service.update_configuration(
            configuration_id,
            payload,
        )
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/configurations/{configuration_id}/activate",
    response_model=APIResponse[NodeDebugStateDTO],
    summary="激活源码调试方案",
)
async def activate_node_debug_configuration(
    configuration_id: str,
    payload: NodeDebugConfigurationActivateRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        result = await node_debug_service.activate_configuration(
            payload.session_id,
            configuration_id,
            thread_id=payload.thread_id,
        )
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.delete(
    "/configurations/{configuration_id}",
    response_model=APIResponse[NodeDebugStateDTO],
    summary="删除源码调试方案",
)
async def delete_node_debug_configuration(
    configuration_id: str,
    session_id: CanonicalSessionId,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
    thread_id: CanonicalThreadId | None = None,
):
    try:
        result = await node_debug_service.delete_configuration(
            session_id,
            configuration_id,
            thread_id=thread_id,
        )
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/configurations/import",
    response_model=APIResponse[NodeDebugStateDTO],
    summary="导入可移植源码调试方案",
)
async def import_node_debug_configuration(
    payload: NodeDebugConfigurationImportRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        result = await node_debug_service.import_configuration(
            payload.session_id,
            payload.configuration,
            thread_id=payload.thread_id,
            activate=payload.activate,
        )
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/configurations/{configuration_id}/copy",
    response_model=APIResponse[NodeDebugConfigurationDTO],
    summary="把源码调试方案复制到另一会话",
)
async def copy_node_debug_configuration(
    configuration_id: str,
    payload: NodeDebugConfigurationCopyRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        result = await node_debug_service.copy_configuration(
            source_session_id=payload.source_session_id,
            source_thread_id=payload.source_thread_id,
            target_session_id=payload.target_session_id,
            target_thread_id=payload.target_thread_id,
            configuration_id=configuration_id,
            name=payload.name,
            activate=payload.activate,
        )
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/start", response_model=APIResponse[NodeDebugStateDTO], summary="启动 Node 源码调试")
async def start_node_debug(
    payload: NodeDebugStartRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        result = await node_debug_service.start(
            session_id=payload.session_id,
            thread_id=payload.thread_id,
            configuration_id=payload.configuration_id,
            path=payload.path,
            args=payload.args,
            breakpoints=payload.breakpoints,
            launch_profile_name=payload.launch_profile_name,
            working_directory=payload.working_directory,
            debugger_registration_id=payload.debugger_registration_id,
            defer_configuration_done=payload.defer_configuration_done,
            gateway_id=require_current_gateway_id("Node Debug 启动"),
            request_id=request_id,
        )
    except _CONFIGURATION_ERRORS as error:
        # 与配置类入口共用同一映射：404/403/400/409 分支逐字一致。
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/action", response_model=APIResponse[NodeDebugStateDTO], summary="控制 Node 源码调试")
async def apply_node_debug_action(
    payload: NodeDebugActionRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    node_debug_service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        result = await node_debug_service.apply_action(
            command=payload,
        )
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except (TypeError, ValueError, RuntimeError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)
