from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Annotated

from boxteam_plugin_sdk.http import get_request_id
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.api.deps import get_node_debug_service, verify_local_token
from app.api.errors import forbidden_http_error, state_conflict_http_error
from app.core.async_channel import run_channel
from app.core.exceptions import ForbiddenError
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.trace_middleware import require_current_gateway_id
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.schemas.canonical_params import (
    CanonicalSessionId,
    CanonicalThreadId,
    CanonicalWorkspaceId,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.node_debug import (
    NodeDebugActionRequest,
    NodeDebugBreakpointPatchRequest,
    NodeDebugCapabilitiesDTO,
    NodeDebugConfigurationActivateRequest,
    NodeDebugConfigurationCopyRequest,
    NodeDebugConfigurationCreateRequest,
    NodeDebugConfigurationDraftRequest,
    NodeDebugConfigurationDTO,
    NodeDebugConfigurationImportRequest,
    NodeDebugConfigurationUpdateRequest,
    NodeDebugDebuggerContributionsDTO,
    NodeDebugRunReferenceDTO,
    NodeDebugStartRequest,
    NodeDebugStateDTO,
    NodeDebugThreadSummaryDTO,
)
from app.schemas.internal_v2.sse import SseErrorDTO, event_responses
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.dap_protocol import (
    NodeDebugDAPSession,
    NodeDebugDAPUnavailable,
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
    return _debug_state_events(service.stream_state(session_id, thread_id))


@router.get("/summary-events", response_class=StreamingResponse, responses=event_responses(
    "Thread 调试摘要", {"state": NodeDebugThreadSummaryDTO}, models={"NodeDebugThreadSummaryDTO": NodeDebugThreadSummaryDTO},
))
async def node_debug_summary_events(
    session_id: CanonicalSessionId, thread_id: CanonicalThreadId,
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    return _debug_state_events(service.stream_thread_summary(session_id, thread_id))


def _debug_state_events(states: AsyncIterator[NodeDebugStateDTO | NodeDebugThreadSummaryDTO]) -> StreamingResponse:
    async def events():
        async with aclosing(stream_events_with_heartbeat(
            states, heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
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
    configuration_id = query.get("configuration_id")
    expected_gateway = websocket.headers.get("x-boxteam-gateway-id")
    expected_workspace = websocket.headers.get("x-boxteam-workspace-id")
    if (not gateway_id or gateway_id != expected_gateway or not workspace_id
            or workspace_id != expected_workspace):
        await websocket.close(code=1008, reason="debug owner identity mismatch")
        return
    try:
        dap = await service.open_dap(gateway_id=gateway_id, workspace_id=workspace_id,
                                     session_id=session_id, thread_id=thread_id, run_id=run_id,
                                     configuration_id=configuration_id)
    except (NodeDebugDAPUnavailable, LookupError, ValueError, RuntimeError) as error:
        await websocket.close(code=1008, reason=str(error))
        return
    # 握手交接点由 owner 投影当前快照，而不是在新连接重放历史控制帧。
    with dap:
        await websocket.accept()
        await _pump_dap(websocket, dap)


async def _pump_dap(websocket: WebSocket, dap: NodeDebugDAPSession) -> None:
    sending = asyncio.Lock()
    configured = asyncio.Event()

    async def send(message: dict[str, object]) -> None:
        async with asyncio.timeout(10):
            async with sending:
                await websocket.send_json(message)

    async def receive_requests() -> None:
        while True:
            message = json.loads(await websocket.receive_text())
            response = await dap.dispatch(message)
            await send(response)
            if not response["success"]:
                continue
            if response["command"] == "attach":
                await send(dap.event("initialized", {}))
            elif response["command"] == "configurationDone":
                configured.set()

    async def send_events() -> None:
        await configured.wait()
        async with aclosing(dap.events()) as source:
            async for event in source:
                await send(event)

    try:
        await run_channel(receive_requests(), send_events(), dap.wait_overloaded())
        if dap.overloaded:
            async with asyncio.timeout(2):
                await websocket.close(code=1013, reason="dap_observer_overloaded")
    except WebSocketDisconnect:
        return
    except TimeoutError:
        async with asyncio.timeout(2):
            await websocket.close(code=1013, reason="dap_observer_stalled")
    except (json.JSONDecodeError, TypeError, ValueError, RuntimeError) as error:
        if websocket.client_state.name == "CONNECTED":
            await websocket.send_json(dap.event("output", {"category": "stderr", "output": f"DAP 请求失败：{error}\n"}))
            await websocket.close(code=1008, reason="invalid DAP request")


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
    "/workspace/configurations",
    response_model=APIResponse[list[NodeDebugConfigurationDTO]],
    summary="列出当前工作区直属的源码调试方案",
)
async def list_workspace_debug_configurations(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    return APIResponse(data=service.list_workspace_configurations(), request_id=request_id)


@router.post("/workspace/configurations", response_model=APIResponse[NodeDebugConfigurationDTO])
async def create_workspace_debug_configuration(
    payload: NodeDebugConfigurationDraftRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        configuration = service.create_workspace_configuration(payload)
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=configuration, request_id=request_id)


@router.get("/workspace/configurations/{configuration_id}", response_model=APIResponse[NodeDebugConfigurationDTO])
async def get_workspace_debug_configuration(
    configuration_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        configuration = service.get_workspace_configuration(configuration_id)
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=configuration, request_id=request_id)


@router.put("/workspace/configurations/{configuration_id}", response_model=APIResponse[NodeDebugConfigurationDTO])
async def update_workspace_debug_configuration(
    configuration_id: str,
    payload: NodeDebugConfigurationDraftRequest,
    expected_revision: Annotated[int, Query(ge=1)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        configuration = await service.update_workspace_configuration(configuration_id, payload, expected_revision)
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=configuration, request_id=request_id)


@router.post("/workspace/configurations/{configuration_id}/copy", response_model=APIResponse[NodeDebugConfigurationDTO])
async def copy_workspace_debug_configuration(
    configuration_id: str,
    name: Annotated[str, Query(min_length=1, max_length=80)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        configuration = service.copy_workspace_configuration(configuration_id, name)
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=configuration, request_id=request_id)


@router.delete("/workspace/configurations/{configuration_id}", response_model=APIResponse[NodeDebugConfigurationDTO])
async def delete_workspace_debug_configuration(
    configuration_id: str,
    expected_revision: Annotated[int, Query(ge=1)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    try:
        configuration = await service.delete_workspace_configuration(configuration_id, expected_revision)
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=configuration, request_id=request_id)


@router.get("/configuration-events", response_class=StreamingResponse, responses=event_responses(
    "Node 调试配置快照和删除通知", {"configuration": NodeDebugConfigurationDTO, "removed": SseErrorDTO},
))
async def node_debug_configuration_events(
    configuration_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
    session_id: CanonicalSessionId | None = None,
    thread_id: CanonicalThreadId | None = None,
):
    if (session_id is None) != (thread_id is None):
        raise HTTPException(422, "Thread 方案必须提供精确 Session／Thread")
    if session_id is not None and thread_id is not None:
        try:
            service.get_configuration(session_id, configuration_id, thread_id)
        except (*_CONFIGURATION_ERRORS, KeyError) as error:
            raise _configuration_error(error) from error

    async def events():
        async with aclosing(stream_events_with_heartbeat(
            service.observe_configuration(session_id, thread_id, configuration_id),
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as source:
            async for configuration in source:
                if isinstance(configuration, str):
                    yield configuration
                elif configuration is None:
                    yield encode_event("removed", SseErrorDTO(message="调试方案已删除"))
                else:
                    yield encode_event("configuration", configuration)

    return StreamingResponse(events(), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


@router.patch("/configurations/{configuration_id}/breakpoints",
              response_model=APIResponse[NodeDebugConfigurationDTO])
async def patch_debug_configuration_breakpoints(
    configuration_id: str,
    payload: NodeDebugBreakpointPatchRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
    session_id: CanonicalSessionId | None = None,
    thread_id: CanonicalThreadId | None = None,
):
    if (session_id is None) != (thread_id is None):
        raise HTTPException(422, "Thread 方案必须提供精确 Session／Thread")
    owner = (session_id, thread_id) if session_id is not None and thread_id is not None else (None, configuration_id)
    try:
        configuration = await service.patch_configuration_breakpoints(owner, configuration_id, payload)
    except (*_CONFIGURATION_ERRORS, KeyError) as error:
        raise _configuration_error(error) from error
    return APIResponse(data=configuration, request_id=request_id)


@router.post("/configurations/{configuration_id}/start",
             response_model=APIResponse[NodeDebugRunReferenceDTO])
async def start_configured_debug_run(
    configuration_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
    expected_revision: Annotated[int, Query(ge=1)],
    session_id: CanonicalSessionId | None = None,
    thread_id: CanonicalThreadId | None = None,
    replace_run_id: str | None = None,
    debugger_registration_id: str | None = None,
):
    if (session_id is None) != (thread_id is None):
        raise HTTPException(422, "Thread 方案必须提供精确 Session／Thread")
    owner = (session_id, thread_id) if session_id is not None and thread_id is not None else (None, configuration_id)
    try:
        result = await service.start_configuration_run(
            owner, configuration_id, gateway_id=require_current_gateway_id("启动调试方案"),
            request_id=request_id, expected_revision=expected_revision, replace_run_id=replace_run_id,
            debugger_registration_id=debugger_registration_id,
        )
    except _CONFIGURATION_ERRORS as error:
        raise _configuration_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/runs", response_model=APIResponse[list[NodeDebugRunReferenceDTO]])
async def list_workspace_debug_runs(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
):
    """只列当前 Gateway 授权的 Workspace 直属运行；Thread 查询有单独精确入口。"""
    result = service.list_attachable_runs(require_current_gateway_id("列出工作区调试运行"))
    return APIResponse(data=result, request_id=request_id)


@router.get("/runs/current", response_model=APIResponse[NodeDebugRunReferenceDTO | None])
async def get_current_debug_run(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[NodeDebugService, Depends(get_node_debug_service)],
    session_id: CanonicalSessionId | None = None,
    thread_id: CanonicalThreadId | None = None,
    configuration_id: str | None = None,
):
    if session_id is not None and thread_id is not None and configuration_id is None:
        owner = (session_id, thread_id)
    elif session_id is None and thread_id is None and configuration_id is not None:
        owner = (None, configuration_id)
    else:
        raise HTTPException(422, "需要精确 Thread 或 Workspace 调试方案")
    try:
        result = await service.find_run(
            owner=owner, gateway_id=require_current_gateway_id("定位调试运行"),
        )
    except _CONFIGURATION_ERRORS as error:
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
    expected_revision: Annotated[int | None, Query(ge=1)] = None,
):
    try:
        result = await node_debug_service.update_configuration(
            configuration_id,
            payload,
            expected_revision=expected_revision,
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
    expected_revision: Annotated[int | None, Query(ge=1)] = None,
):
    try:
        result = await node_debug_service.delete_configuration(
            session_id,
            configuration_id,
            thread_id=thread_id,
            expected_revision=expected_revision,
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
